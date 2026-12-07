"""Groq-first TPM-aware free-pool saturation tracker and cascade ordering.

Drives Groq and the highest-quality free backends (NVIDIA NIM, Kilo, OpenRouter, Boat)
toward 100% daily quota utilization without 429 thrashing:
  - Estimates request token size before dispatch so prompts >80% of a model's 1-minute TPM
    ceiling (e.g. >6,400 tokens vs Groq's 8,000 TPM cap) skip Groq cleanly with zero 429s
    and land directly on zero-TPM-cap 550B/120B NIM/Kilo backends.
  - Parses live upstream `x-ratelimit-*` and `retry-after` headers (including Groq's
    `X-Ratelimit-Remaining-Requests`, `X-Ratelimit-Remaining-Tokens`, and reset durations)
    plus rolling 60s RPM/TPM and UTC-day RPD/TPD counters.
  - Persists content-free counters atomically with mode 0600 (optional; disabled in tests).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .registry import Endpoint, bucket

DEFAULT_GROQ_TPM_CAP = 8000
DEFAULT_GROQ_RPM_CAP = 30
DEFAULT_GROQ_RPD_CAP = 1000
DEFAULT_GROQ_TPD_CAP = 200000

TPM_SINGLE_REQ_FRACTION = 0.80
TPM_WINDOW_CAP_FRACTION = 0.95
DAILY_SATURATION_FRACTION = 0.99

DEFAULT_GROQ_429_COOLDOWN_S = 12.0
DEFAULT_GENERIC_429_COOLDOWN_S = 60.0
MAX_429_COOLDOWN_S = 300.0
MAX_DAILY_429_COOLDOWN_S = 3600.0
AUTH_BLOCK_S = 3600.0

_DUR_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)", re.I)
_DAILY_429_RE = re.compile(r"tokens per day|requests per day|\bTPD\b|\bRPD\b|daily", re.I)
_TRY_AGAIN_RE = re.compile(r"try again in\s+([0-9a-zA-Z.\s]+?)(?:\.|,|\)|$)", re.I)

# Tiered free quality priorities (lower index = higher priority within its tier).
GROQ_QUALITY_ORDER = (
    "groq-gpt-oss-120b",
    "groq-qwen3.8-27b",
    "groq-gpt-oss-20b",
    "groq-gpt-oss-safeguard-20b",
)
GROQ_FAST_ORDER = (
    "groq-gpt-oss-20b",
    "groq-qwen3.8-27b",
    "groq-gpt-oss-120b",
    "groq-gpt-oss-safeguard-20b",
)
HIGH_IQ_FREE_ORDER = (
    "nim-nemotron-3-ultra",
    "nim-nemotron-3.5-super-vl-120b-a12b",
    "kilo-beam-contributor",
    "nim-step-5-preview",
    "kilo-nemotron-3-ultra",
    "nim-minimax-m3.1-flash",
    "kilo-nemotron-3.5-super-vl",
    "nim-nemotron-3.5-lightning",
    "kilo-nemotron-3.5-lightning",
    "nim-inkling-2-small",
    "kilo-tinsel-alpha",
    "or-nemotron-3-ultra",
    "or-nemotron-3.5-super-vl",
)


def parse_duration_s(raw: Any) -> float | None:
    """Parse Groq/HTTP reset durations ('4.98s', '630ms', '48m57.6s', '1h2m3s', '15') -> seconds."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        v = float(s)
        return max(0.0, v) if v == v else None
    except ValueError:
        pass
    total = 0.0
    matched = False
    units = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    for num, unit in _DUR_TOKEN_RE.findall(s):
        matched = True
        total += float(num) * units[unit.lower()]
    return max(0.0, total) if matched else None


def estimate_request_tokens(body: Mapping[str, Any] | None) -> int:
    """Fast deterministic token estimate for TPM gating (prompt text + tool schemas + expected output)."""
    if not isinstance(body, Mapping):
        return 256
    chars = 0

    def walk(x: Any) -> None:
        nonlocal chars
        if isinstance(x, str):
            chars += len(x)
        elif isinstance(x, Mapping):
            for k, v in x.items():
                if k in ("model", "stream", "temperature", "top_p", "n", "tier", "privacy_tier", "sanitized", "allow_paid"):
                    continue
                chars += len(str(k)) + 2
                walk(v)
        elif isinstance(x, (list, tuple)):
            for item in x:
                walk(item)

    walk(body)
    prompt_est = max(16, (chars + 3) // 4)
    raw_max = body.get("max_completion_tokens") or body.get("max_tokens")
    try:
        out_est = min(int(raw_max), 1024) if raw_max is not None else 256
    except (TypeError, ValueError):
        out_est = 256
    return prompt_est + max(0, out_est)


def _utc_day(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d")


def _hdr_ci(headers: Mapping[str, Any] | None, name: str) -> str | None:
    if not isinstance(headers, Mapping):
        return None
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v)
    return None


def _int_or_none(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        v = int(float(str(raw).strip()))
        return v if v >= 0 else None
    except (TypeError, ValueError):
        return None


def is_groq_endpoint(ep: Endpoint) -> bool:
    name = (ep.router_name or ep.id or "").lower()
    return "groq-" in name or ep.provider.lower().startswith("groq")


def limit_for_endpoint(ep: Endpoint, limit_rows: Mapping[str, Mapping[str, Any]]) -> dict[str, int | None]:
    """Resolve {rpm, rpd, tpm, tpd} for an endpoint from limits.json plus Groq defaults."""
    candidates = []
    if ep.router_name:
        candidates.append(ep.router_name)
        candidates.append(bucket(ep.router_name))
        if "-" in ep.router_name:
            prov, rest = ep.router_name.split("-", 1)
            candidates.append(f"{prov}-{rest}")
    if ep.provider:
        candidates.append(ep.provider)
    row: Mapping[str, Any] = {}
    for key in candidates:
        if key in limit_rows and isinstance(limit_rows[key], Mapping):
            row = limit_rows[key]
            break
    rpm = _int_or_none(row.get("rpm"))
    rpd = _int_or_none(row.get("rpd"))
    tpm = _int_or_none(row.get("tpm"))
    tpd = _int_or_none(row.get("tpd"))
    if is_groq_endpoint(ep):
        rpm = rpm if rpm is not None else DEFAULT_GROQ_RPM_CAP
        rpd = rpd if rpd is not None else DEFAULT_GROQ_RPD_CAP
        tpm = tpm if tpm is not None else DEFAULT_GROQ_TPM_CAP
        tpd = tpd if tpd is not None else DEFAULT_GROQ_TPD_CAP
    return {"rpm": rpm, "rpd": rpd, "tpm": tpm, "tpd": tpd}


class SaturationTracker:
    """Thread-safe rolling RPM/TPM/RPD/TPD & live rate-limit header tracker for free endpoints."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}
        self._minute_events: dict[str, list[tuple[float, int]]] = {}
        if self.path is not None:
            self._load()

    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("endpoints"), dict):
                self._state = {str(k): dict(v) for k, v in data["endpoints"].items() if isinstance(v, dict)}
        except (OSError, ValueError, TypeError):
            self._state = {}

    def _save_locked(self, now: float) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": 1, "updated_at": round(now, 3), "endpoints": self._state}
            tmp = self.path.with_suffix(".json.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def _prune_minute_locked(self, ep_id: str, now: float) -> tuple[int, int]:
        cutoff = now - 60.0
        evs = [e for e in self._minute_events.get(ep_id, []) if e[0] > cutoff]
        self._minute_events[ep_id] = evs
        return len(evs), sum(e[1] for e in evs)

    def _ensure_day_locked(self, st: dict[str, Any], now: float) -> None:
        today = _utc_day(now)
        if st.get("day") != today:
            st["day"] = today
            st["rpd_used"] = 0
            st["tpd_used"] = 0
            st["ok_today"] = 0
            st["err_429_today"] = 0

    def record(
        self,
        ep_id: str,
        *,
        status: int,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        headers: Mapping[str, Any] | None = None,
        now: float | None = None,
        is_groq: bool = False,
        error_text: str = "",
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        tot_tok = max(0, int(prompt_tokens or 0)) + max(0, int(completion_tokens or 0))
        with self._lock:
            st = self._state.setdefault(ep_id, {"day": _utc_day(ts), "rpd_used": 0, "tpd_used": 0, "ok_today": 0, "err_429_today": 0})
            self._ensure_day_locked(st, ts)
            st["last_ts"] = round(ts, 3)
            st["last_status"] = int(status)

            # Parse live upstream rate-limit headers (Groq passes these through vllm-sr verbatim).
            lim_r = _int_or_none(_hdr_ci(headers, "x-ratelimit-limit-requests"))
            rem_r = _int_or_none(_hdr_ci(headers, "x-ratelimit-remaining-requests"))
            rst_r = parse_duration_s(_hdr_ci(headers, "x-ratelimit-reset-requests"))
            lim_t = _int_or_none(_hdr_ci(headers, "x-ratelimit-limit-tokens"))
            rem_t = _int_or_none(_hdr_ci(headers, "x-ratelimit-remaining-tokens"))
            rst_t = parse_duration_s(_hdr_ci(headers, "x-ratelimit-reset-tokens"))
            retry_after = parse_duration_s(_hdr_ci(headers, "retry-after"))

            if lim_r is not None:
                st["hdr_limit_requests"] = lim_r
            if rem_r is not None:
                st["hdr_remaining_requests"] = rem_r
                st["hdr_requests_ts"] = round(ts, 3)
            if rst_r is not None:
                st["hdr_reset_requests_at"] = round(ts + rst_r, 3)
            if lim_t is not None:
                st["hdr_limit_tokens"] = lim_t
            if rem_t is not None:
                st["hdr_remaining_tokens"] = rem_t
                st["hdr_tokens_ts"] = round(ts, 3)
            if rst_t is not None:
                st["hdr_reset_tokens_at"] = round(ts + rst_t, 3)

            if 200 <= status < 300:
                st["rpd_used"] = int(st.get("rpd_used", 0)) + 1
                st["tpd_used"] = int(st.get("tpd_used", 0)) + tot_tok
                st["ok_today"] = int(st.get("ok_today", 0)) + 1
                st["cooldown_until"] = 0.0
                st["auth_blocked_until"] = 0.0
                self._minute_events.setdefault(ep_id, []).append((ts, tot_tok))
                self._prune_minute_locked(ep_id, ts)
            elif status == 429:
                st["err_429_today"] = int(st.get("err_429_today", 0)) + 1
                is_daily = bool(error_text and _DAILY_429_RE.search(error_text))
                body_wait = None
                if error_text:
                    m_wait = _TRY_AGAIN_RE.search(error_text)
                    if m_wait:
                        body_wait = parse_duration_s(m_wait.group(1))
                wait_s = retry_after if retry_after is not None else (
                    body_wait if body_wait is not None else (rst_t if (is_groq and rst_t is not None) else None)
                )
                if wait_s is None:
                    wait_s = 600.0 if is_daily else (DEFAULT_GROQ_429_COOLDOWN_S if is_groq else DEFAULT_GENERIC_429_COOLDOWN_S)
                cap_s = MAX_DAILY_429_COOLDOWN_S if is_daily else MAX_429_COOLDOWN_S
                wait_s = max(2.0, min(cap_s, float(wait_s)))
                st["cooldown_until"] = round(ts + wait_s, 3)
            elif status in (401, 402):
                st["auth_blocked_until"] = round(ts + AUTH_BLOCK_S, 3)
            elif status in (0, 502, 503, 504):
                st["cooldown_until"] = round(max(float(st.get("cooldown_until", 0.0)), ts + 15.0), 3)

            self._save_locked(ts)
            return dict(st)

    def state_for(self, ep: Endpoint, limit_row: Mapping[str, int | None], now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            raw = dict(self._state.get(ep.id) or {})
            rpm_used, tpm_used = self._prune_minute_locked(ep.id, ts)

        today = _utc_day(ts)
        same_day = raw.get("day") == today
        rpd_used = int(raw.get("rpd_used", 0)) if same_day else 0
        tpd_used = int(raw.get("tpd_used", 0)) if same_day else 0

        lim_r = raw.get("hdr_limit_requests") or limit_row.get("rpd")
        rem_r = raw.get("hdr_remaining_requests")
        rst_r_at = float(raw.get("hdr_reset_requests_at") or 0.0)
        if rem_r is not None and rst_r_at > 0.0 and ts >= rst_r_at:
            rem_r = lim_r

        lim_t = raw.get("hdr_limit_tokens") or limit_row.get("tpm")
        rem_t = raw.get("hdr_remaining_tokens")
        rst_t_at = float(raw.get("hdr_reset_tokens_at") or 0.0)
        if rem_t is not None and rst_t_at > 0.0 and ts >= rst_t_at:
            rem_t = lim_t

        rpd_pct = 0.0
        if lim_r and lim_r > 0:
            if rem_r is not None:
                rpd_pct = max(0.0, min(100.0, (1.0 - float(rem_r) / float(lim_r)) * 100.0))
            elif rpd_used > 0:
                rpd_pct = max(0.0, min(100.0, (float(rpd_used) / float(lim_r)) * 100.0))

        tpd_cap = limit_row.get("tpd")
        tpd_pct = max(0.0, min(100.0, (float(tpd_used) / float(tpd_cap)) * 100.0)) if (tpd_cap and tpd_cap > 0) else 0.0

        tpm_cap = lim_t
        tpm_pct = 0.0
        if tpm_cap and tpm_cap > 0:
            hdr_tpm_pct = (1.0 - float(rem_t) / float(tpm_cap)) * 100.0 if rem_t is not None else 0.0
            local_tpm_pct = (float(tpm_used) / float(tpm_cap)) * 100.0
            tpm_pct = max(0.0, min(100.0, max(hdr_tpm_pct, local_tpm_pct)))

        rpm_cap = limit_row.get("rpm")
        rpm_pct = max(0.0, min(100.0, (float(rpm_used) / float(rpm_cap)) * 100.0)) if (rpm_cap and rpm_cap > 0) else 0.0

        cooldown_until = float(raw.get("cooldown_until") or 0.0)
        auth_until = float(raw.get("auth_blocked_until") or 0.0)
        cooling = cooldown_until > ts
        auth_blocked = auth_until > ts

        used_pct = max(rpd_pct, tpd_pct)
        if auth_blocked or cooling:
            used_pct = 100.0

        return {
            "endpoint": ep.id,
            "is_groq": is_groq_endpoint(ep),
            "rpd_used": rpd_used,
            "tpd_used": tpd_used,
            "rpm_used": rpm_used,
            "tpm_used": tpm_used,
            "limit_rpd": lim_r,
            "remaining_requests": rem_r,
            "limit_tpm": tpm_cap,
            "remaining_tokens": rem_t,
            "limit_rpm": rpm_cap,
            "limit_tpd": tpd_cap,
            "rpd_pct": round(rpd_pct, 1),
            "tpd_pct": round(tpd_pct, 1),
            "rpm_pct": round(rpm_pct, 1),
            "tpm_pct": round(tpm_pct, 1),
            "used_pct": round(used_pct, 1),
            "cooling": cooling,
            "cooldown_until": cooldown_until if cooling else None,
            "auth_blocked": auth_blocked,
            "auth_blocked_until": auth_until if auth_blocked else None,
            "ok_today": int(raw.get("ok_today", 0)) if same_day else 0,
            "err_429_today": int(raw.get("err_429_today", 0)) if same_day else 0,
        }

    def can_accept(
        self,
        ep: Endpoint,
        est_tokens: int,
        limit_row: Mapping[str, int | None],
        now: float | None = None,
    ) -> tuple[bool, str, dict[str, Any]]:
        st = self.state_for(ep, limit_row, now=now)
        if st["auth_blocked"]:
            return False, "auth_error", st
        if st["cooling"]:
            return False, "cooling_429", st
        if st["remaining_requests"] is not None and st["remaining_requests"] <= 0:
            return False, "rpd_exhausted", st
        if st["limit_rpd"] and st["rpd_used"] >= int(st["limit_rpd"] * DAILY_SATURATION_FRACTION):
            return False, "rpd_saturated", st
        if st["limit_tpd"] and st["tpd_used"] + est_tokens > int(st["limit_tpd"] * DAILY_SATURATION_FRACTION):
            return False, "tpd_saturated", st
        tpm_cap = st["limit_tpm"]
        if tpm_cap and tpm_cap > 0:
            if est_tokens > int(tpm_cap * TPM_SINGLE_REQ_FRACTION):
                return False, f"prompt_exceeds_tpm({est_tokens}>{int(tpm_cap * TPM_SINGLE_REQ_FRACTION)})", st
            if st["remaining_tokens"] is not None and st["remaining_tokens"] < est_tokens:
                return False, "tpm_header_pacing", st
            if st["tpm_used"] + est_tokens > int(tpm_cap * TPM_WINDOW_CAP_FRACTION):
                return False, "tpm_window_pacing", st
        if st["limit_rpm"] and st["rpm_used"] >= st["limit_rpm"]:
            return False, "rpm_pacing", st
        return True, "ok", st

    def snapshot_for_quota(self, endpoints: list[Endpoint], limit_rows: Mapping[str, Mapping[str, Any]], now: float | None = None) -> dict[str, dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        return {ep.id: self.state_for(ep, limit_for_endpoint(ep, limit_rows), now=ts) for ep in endpoints}

    def summary(self, endpoints: list[Endpoint], limit_rows: Mapping[str, Mapping[str, Any]], now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        rows = []
        groq_rows = []
        for ep in endpoints:
            if not ep.is_free or ep.cascade or not ep.pinned:
                continue
            lim = limit_for_endpoint(ep, limit_rows)
            st = self.state_for(ep, lim, now=ts)
            rows.append(st)
            if st["is_groq"]:
                groq_rows.append(st)
        rows.sort(key=lambda r: (0 if r["is_groq"] else 1, -r["used_pct"], r["endpoint"]))
        groq_avg = round(sum(r["used_pct"] for r in groq_rows) / len(groq_rows), 1) if groq_rows else 0.0
        ready_total = sum(1 for r in rows if not r["cooling"] and not r["auth_blocked"])
        return {
            "ts": round(ts, 3),
            "groq_endpoints": len(groq_rows),
            "groq_ready": sum(1 for r in groq_rows if not r["cooling"] and not r["auth_blocked"]),
            "groq_avg_utilization_pct": groq_avg,
            "free_endpoints_total": len(rows),
            "free_endpoints_ready": ready_total,
            "endpoints": rows,
        }


def _rank_in_list(name: str, order: tuple[str, ...]) -> int:
    try:
        return order.index(name)
    except ValueError:
        return len(order)


def order_free_cascade(
    endpoints: list[Endpoint],
    *,
    route_name: str,
    est_tokens: int,
    tracker: SaturationTracker | None,
    limit_rows: Mapping[str, Mapping[str, Any]],
    cascade_fallback: Endpoint | None = None,
    now: float | None = None,
) -> list[Endpoint]:
    """Order pinned free backends: Groq first (when request fits 8k TPM), then NIM/Kilo high-IQ, then Boat/fallback."""
    ts = time.time() if now is None else float(now)
    fast_mode = route_name in ("turbo", "free-classify", "free-extract", "free-format")
    groq_only = route_name == "groq"
    groq_order = GROQ_FAST_ORDER if fast_mode else GROQ_QUALITY_ORDER

    groq_ready: list[tuple[tuple, Endpoint]] = []
    high_iq_ready: list[tuple[tuple, Endpoint]] = []
    other_sr_ready: list[tuple[tuple, Endpoint]] = []
    boat_ready: list[tuple[tuple, Endpoint]] = []
    cooling_tail: list[tuple[float, Endpoint]] = []

    for ep in endpoints:
        if not ep.is_free or ep.cascade or not ep.pinned or ep.blocked:
            continue
        lim = limit_for_endpoint(ep, limit_rows)
        if tracker is not None:
            ok, why, st = tracker.can_accept(ep, est_tokens, lim, now=ts)
            if not ok:
                if why == "auth_error" or why.startswith("prompt_exceeds_tpm"):
                    continue
                if why in ("cooling_429", "tpm_header_pacing", "tpm_window_pacing", "rpm_pacing"):
                    cooling_tail.append((float(st.get("cooldown_until") or ts + 15.0), ep))
                continue
            tpm_load = float(st["tpm_pct"])
            daily_used = float(st["used_pct"])
        else:
            tpm_cap = lim.get("tpm")
            if tpm_cap and est_tokens > int(tpm_cap * TPM_SINGLE_REQ_FRACTION):
                continue
            tpm_load = 0.0
            daily_used = 0.0

        rname = ep.router_name or ""
        if is_groq_endpoint(ep):
            # Spread across Groq models when one is hot in the 60s TPM window so all 3 drain to 100% smoothly.
            hot_bucket = 1 if tpm_load >= 55.0 else 0
            key = (hot_bucket, _rank_in_list(rname, groq_order), round(tpm_load, 1), round(daily_used, 1), ep.eff_ttft(), ep.id)
            groq_ready.append((key, ep))
        elif ep.kind == "sr_free":
            idx = _rank_in_list(rname, HIGH_IQ_FREE_ORDER)
            if idx < len(HIGH_IQ_FREE_ORDER):
                key = (idx, round(daily_used, 1), ep.eff_ttft(), ep.id)
                high_iq_ready.append((key, ep))
            else:
                key = (round(daily_used, 1), ep.eff_ttft(), ep.id)
                other_sr_ready.append((key, ep))
        elif ep.kind == "boat":
            key = (-(ep.quality or 0.0), ep.eff_ttft(), ep.id)
            boat_ready.append((key, ep))

    groq_ready.sort(key=lambda x: x[0])
    high_iq_ready.sort(key=lambda x: x[0])
    other_sr_ready.sort(key=lambda x: x[0])
    boat_ready.sort(key=lambda x: x[0])
    cooling_tail.sort(key=lambda x: x[0])

    ordered: list[Endpoint] = [e for _, e in groq_ready]
    ordered += [e for _, e in high_iq_ready]
    if not groq_only:
        ordered += [e for _, e in other_sr_ready]
    ordered += [e for _, e in boat_ready]

    if cascade_fallback is not None and cascade_fallback not in ordered:
        ordered.append(cascade_fallback)
    if not ordered and cooling_tail:
        ordered.append(cooling_tail[0][1])
    return ordered
