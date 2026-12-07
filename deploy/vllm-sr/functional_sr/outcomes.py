"""Closed-loop execution & verified outcome ledger for Functional SR (O14 feedback).

Applies Kerdoios PR #53 1-day half-life recency decay (`effective_n`) and empirical-Bayes shrinkage
while enforcing the Tokenomics / Science-Claims epistemic invariant:
  - Ambient HTTP 200 OK (`kind="execution"`) measures latency (`ttft_s`, `tps`) and can penalize
    unreliable endpoints downward, but NEVER mints `verified_success` or inflates `p_accept` above prior.
  - Explicit verified receipts (`kind="verified"`) with a non-placeholder `verification_source`
    update `p_accept` toward `verified_rate` (`p_accept_source="verified"`).
  - Strictly content-free: no prompts, completions, messages, headers, or secrets are ever stored.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = "functional_sr.outcome.v1"
HALF_LIFE_S = 86400.0        # 1-day half-life (Kerdoios PR #53)
MIN_EFFECTIVE_N = 5.0        # Shrinkage prior weight (Kerdoios MIN_OBSERVATIONS)
MAX_BLEND_WEIGHT = 0.80      # Maximum empirical weight (Kerdoios MAX_BLEND_WEIGHT)
MIN_DECAY_WEIGHT = 1e-6
MIN_P_ACCEPT = 0.05

# Ambient or placeholder strings cannot mint verified outcomes (SCIENCE_CLAIMS / tokenomics contract).
REJECTED_VERIFIERS = frozenset({
    "",
    "ambient",
    "turn_end",
    "agent_end",
    "http_200",
    "200",
    "200_ok",
    "ok",
    "none",
    "null",
    "n/a",
    "placeholder",
    "todo",
    "tbd",
    "unknown",
    "llm_judge",
    "self_report",
})


def decay_weight(age_s: float, half_life_s: float = HALF_LIFE_S) -> float:
    if age_s <= 0.0:
        return 1.0
    if half_life_s <= 0.0:
        return 0.0
    return math.pow(0.5, age_s / half_life_s)


def validate_verification_source(source: Any) -> str:
    if not isinstance(source, str):
        raise ValueError("verification_source must be a non-empty string")
    cleaned = source.strip()
    norm = cleaned.lower().replace("-", "_").replace(" ", "_")
    if not cleaned or norm in REJECTED_VERIFIERS:
        raise ValueError(
            f"verification_source {source!r} is ambient or placeholder; "
            "an independent verifier (e.g. pytest, lean_kernel, verified_done_rate) is required"
        )
    return cleaned


@dataclass
class EndpointStats:
    endpoint: str
    raw_exec: int = 0
    raw_verified: int = 0
    eff_n_exec: float = 0.0
    exec_ok_w: float = 0.0
    eff_n_ver: float = 0.0
    ver_ok_w: float = 0.0
    ttft_sum_w: float = 0.0
    ttft_w: float = 0.0
    tps_sum_w: float = 0.0
    tps_w: float = 0.0
    last_ts: float = 0.0

    @property
    def exec_rate(self) -> float | None:
        return (self.exec_ok_w / self.eff_n_exec) if self.eff_n_exec > 0.0 else None

    @property
    def verified_rate(self) -> float | None:
        return (self.ver_ok_w / self.eff_n_ver) if self.eff_n_ver > 0.0 else None

    @property
    def obs_ttft_s(self) -> float | None:
        return (self.ttft_sum_w / self.ttft_w) if self.ttft_w > 0.0 else None

    @property
    def obs_tps(self) -> float | None:
        return (self.tps_sum_w / self.tps_w) if self.tps_w > 0.0 else None

    @property
    def measured(self) -> bool:
        return self.obs_ttft_s is not None and self.obs_tps is not None

    def public(self) -> dict[str, Any]:
        return {
            "endpoint": self.endpoint,
            "raw_exec": self.raw_exec,
            "raw_verified": self.raw_verified,
            "effective_n_exec": round(self.eff_n_exec, 3),
            "effective_n_verified": round(self.eff_n_ver, 3),
            "exec_rate": None if self.exec_rate is None else round(self.exec_rate, 4),
            "verified_rate": None if self.verified_rate is None else round(self.verified_rate, 4),
            "obs_ttft_s": None if self.obs_ttft_s is None else round(self.obs_ttft_s, 4),
            "obs_tps": None if self.obs_tps is None else round(self.obs_tps, 2),
            "measured": self.measured,
            "last_ts": round(self.last_ts, 3) if self.last_ts else None,
        }


def blend_p_accept(
    prior: float,
    stats: EndpointStats,
    *,
    min_effective_n: float = MIN_EFFECTIVE_N,
    max_blend_weight: float = MAX_BLEND_WEIGHT,
) -> tuple[float, str, float]:
    """Return (blended_p_accept, source, effective_n).

    Verified receipts pull p_accept toward observed verified_rate.
    Execution-only data can penalize p_accept downward when failures occur,
    but never inflates p_accept above prior (200 OK != verified success).
    """
    prior_clamped = max(MIN_P_ACCEPT, min(1.0, float(prior)))
    if stats.eff_n_ver > 0.0 and stats.verified_rate is not None:
        alpha = min(max_blend_weight, stats.eff_n_ver / (stats.eff_n_ver + min_effective_n))
        blended = (1.0 - alpha) * prior_clamped + alpha * stats.verified_rate
        return round(max(MIN_P_ACCEPT, min(1.0, blended)), 4), "verified", stats.eff_n_ver
    if stats.eff_n_exec > 0.0 and stats.exec_rate is not None and stats.exec_rate < prior_clamped:
        alpha = min(max_blend_weight, stats.eff_n_exec / (stats.eff_n_exec + min_effective_n))
        blended = (1.0 - alpha) * prior_clamped + alpha * stats.exec_rate
        return round(max(MIN_P_ACCEPT, min(1.0, blended)), 4), "execution_penalized", stats.eff_n_exec
    return round(prior_clamped, 4), "prior", stats.eff_n_exec


def apply_to_endpoint(ep: Any, stats: EndpointStats) -> None:
    """Overlay recency-decayed observed latency, TPS, and p_accept onto an Endpoint."""
    p_acc, source, eff_n = blend_p_accept(ep.p_accept, stats)
    ep.p_accept = p_acc
    ep.p_accept_source = source
    ep.effective_n = round(eff_n, 3)
    ep.verified_rate = None if stats.verified_rate is None else round(stats.verified_rate, 4)
    ep.exec_rate = None if stats.exec_rate is None else round(stats.exec_rate, 4)
    if stats.obs_ttft_s is not None:
        ep.ttft_s = round(stats.obs_ttft_s, 4)
    if stats.obs_tps is not None:
        ep.tps = round(stats.obs_tps, 2)


def _pos_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f <= 0.0:
        return None
    return f


def estimate_completion_tokens(body: dict | None, text: str = "") -> int | None:
    if isinstance(body, dict):
        usage = body.get("usage")
        if isinstance(usage, dict):
            for key in ("completion_tokens", "output_tokens"):
                val = usage.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                    return int(val)
    if text:
        return max(1, (len(text) + 3) // 4)
    return None


class OutcomeStore:
    """Thread-safe append-only content-free outcome ledger."""

    def __init__(self, path: Path | str | None, half_life_s: float = HALF_LIFE_S):
        self.path = Path(path).expanduser() if path is not None else None
        self.half_life_s = float(half_life_s)
        self._lock = threading.Lock()

    def _append(self, row: dict[str, Any]) -> dict[str, Any]:
        if self.path is None:
            return row
        line = json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        return row

    def record_execution(
        self,
        *,
        endpoint: str,
        model: str = "",
        endpoint_kind: str = "",
        ok: bool,
        status: int = 0,
        ttft_s: float | None = None,
        total_s: float | None = None,
        completion_tokens: int | None = None,
        tps: float | None = None,
        error_code: str | None = None,
        ts: float | None = None,
    ) -> dict[str, Any]:
        ep = str(endpoint or "").strip()
        if not ep:
            raise ValueError("endpoint is required")
        t_ttft = _pos_float(ttft_s)
        t_total = _pos_float(total_s)
        t_tps = _pos_float(tps)
        toks = int(completion_tokens) if isinstance(completion_tokens, (int, float)) and not isinstance(completion_tokens, bool) and completion_tokens > 0 else None
        if t_tps is None and ok and toks is not None and t_total is not None:
            t_tps = round(toks / max(t_total, 0.005), 2)
        row: dict[str, Any] = {
            "schema": SCHEMA,
            "kind": "execution",
            "ts": round(float(time.time() if ts is None else ts), 3),
            "endpoint": ep,
            "model": str(model or ""),
            "endpoint_kind": str(endpoint_kind or ""),
            "ok": bool(ok),
            "status": int(status),
            "ttft_s": None if t_ttft is None else round(t_ttft, 4),
            "total_s": None if t_total is None else round(t_total, 4),
            "completion_tokens": toks,
            "tps": None if t_tps is None else round(t_tps, 2),
        }
        if error_code:
            row["error_code"] = str(error_code)[:64]
        return self._append(row)

    def record_verified(
        self,
        *,
        endpoint: str,
        verified_success: bool,
        verification_source: str,
        task_type: str = "default",
        ttft_s: float | None = None,
        tps: float | None = None,
        receipt_ref: str | None = None,
        ts: float | None = None,
    ) -> dict[str, Any]:
        ep = str(endpoint or "").strip()
        if not ep:
            raise ValueError("endpoint is required")
        if not isinstance(verified_success, bool):
            raise ValueError("verified_success must be a boolean")
        source = validate_verification_source(verification_source)
        t_ttft = _pos_float(ttft_s)
        t_tps = _pos_float(tps)
        row: dict[str, Any] = {
            "schema": SCHEMA,
            "kind": "verified",
            "ts": round(float(time.time() if ts is None else ts), 3),
            "endpoint": ep,
            "verified_success": verified_success,
            "verification_source": source,
            "task_type": str(task_type or "default")[:64],
            "ttft_s": None if t_ttft is None else round(t_ttft, 4),
            "tps": None if t_tps is None else round(t_tps, 2),
        }
        if receipt_ref:
            row["receipt_ref"] = str(receipt_ref)[:128]
        return self._append(row)

    def read_records(self) -> list[dict[str, Any]]:
        if self.path is None or not self.path.exists():
            return []
        rows: list[dict[str, Any]] = []
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("endpoint"):
                        rows.append(obj)
        except OSError:
            return []
        return rows

    def aggregate(self, now: float | None = None) -> tuple[dict[str, EndpointStats], int]:
        now_ts = time.time() if now is None else float(now)
        rows = self.read_records()
        out: dict[str, EndpointStats] = {}
        for r in rows:
            ep = str(r.get("endpoint") or "").strip()
            if not ep:
                continue
            try:
                ts = float(r.get("ts", 0.0))
            except (TypeError, ValueError):
                continue
            w = decay_weight(max(0.0, now_ts - ts), self.half_life_s)
            if w < MIN_DECAY_WEIGHT:
                continue
            st = out.get(ep)
            if st is None:
                st = EndpointStats(endpoint=ep)
                out[ep] = st
            if ts > st.last_ts:
                st.last_ts = ts
            kind = r.get("kind")
            if kind == "verified" and isinstance(r.get("verified_success"), bool):
                try:
                    validate_verification_source(r.get("verification_source"))
                except ValueError:
                    continue
                st.raw_verified += 1
                st.eff_n_ver += w
                if r["verified_success"]:
                    st.ver_ok_w += w
            elif kind == "execution":
                st.raw_exec += 1
                st.eff_n_exec += w
                if r.get("ok") is True:
                    st.exec_ok_w += w
            ttft = _pos_float(r.get("ttft_s"))
            if ttft is not None and (kind == "verified" or r.get("ok") is True):
                st.ttft_sum_w += w * ttft
                st.ttft_w += w
            tps = _pos_float(r.get("tps"))
            if tps is not None and (kind == "verified" or r.get("ok") is True):
                st.tps_sum_w += w * tps
                st.tps_w += w
        return out, len(rows)

    def summary(self, now: float | None = None) -> dict[str, Any]:
        agg, count = self.aggregate(now)
        return {
            "schema": SCHEMA,
            "path": str(self.path) if self.path else None,
            "records": count,
            "endpoints_tracked": len(agg),
            "endpoints_measured": sum(1 for s in agg.values() if s.measured),
            "endpoints_verified": sum(1 for s in agg.values() if s.eff_n_ver > 0.0),
            "half_life_s": self.half_life_s,
            "endpoints": {k: agg[k].public() for k in sorted(agg)},
        }
