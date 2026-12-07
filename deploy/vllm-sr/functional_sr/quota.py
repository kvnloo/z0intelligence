"""HTTP quota snapshot for sr:free (T3 Code / Elements `HttpQuotaResponse` v1).

Exposes live `sr:free` pool availability per provider (and per free model partition) in T3 Code's
generic `kind: "http"` usage-limit schema (`version: 1`, `accounts: [...]`), enriched with optional
fields (`weight`, `subtitle`, `accentColor`, `windows[].partitions[]`) that Elements renders as
proportional partitioned horizontal bar cards — both combined across all providers and per-provider
partitioned by free model count — while staying 100% backwards-compatible with stock T3 Code.

Data sources (all read-only, all optional; graceful degradation if any source is absent):
  - Registry (`pool.json` mbp router backends + `best.json` Boat verified models)
  - `limits.json` + `free-pace.json` (bucket usage counts & per-model/account 429 cooldowns)
  - Boat shim `/health` (live `cooling` list of 429-throttled models)
  - `outcomes.jsonl` (recent 429 / 401 / 402 execution signals unless cleared by a newer 200 OK)

Owner rules enforced (O19): Google/Gemini models are never included; no secrets are read or emitted.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config
from .registry import Endpoint, GOOGLE_RE, Registry, bucket

WINDOW_ID = "sr-free-pool"
WINDOW_LABEL = "Free pool"
OUTCOME_429_COOLDOWN_S = 300.0
OUTCOME_AUTH_WINDOW_S = 3600.0

# Canonical provider id -> (display label, accent hex color)
PROVIDER_META: dict[str, tuple[str, str]] = {
    "kilo": ("Kilo", "#22c55e"),
    "nim": ("NVIDIA NIM", "#84cc16"),
    "openrouter": ("OpenRouter", "#6366f1"),
    "groq": ("Groq", "#f97316"),
    "cohere": ("Cohere", "#a855f7"),
    "samba": ("SambaNova", "#06b6d4"),
    "vercel": ("Vercel AI", "#0ea5e9"),
    "nous": ("Nous Portal", "#ec4899"),
    "mistral": ("Mistral", "#f59e0b"),
    "github": ("GitHub Models", "#3b82f6"),
    "cloudflare": ("Cloudflare AI", "#fb923c"),
    "opencode": ("OpenCode Zen", "#14b8a6"),
    "zai": ("Z.ai", "#8b5cf6"),
    "llm7": ("LLM7", "#64748b"),
    "ovh": ("OVHcloud", "#2563eb"),
    "siliconflow": ("SiliconFlow", "#7c3aed"),
}

_PROVIDER_PREFIX_ALIAS: dict[str, str] = {
    "or": "openrouter",
    "openrouter": "openrouter",
    "kilo": "kilo",
    "nim": "nim",
    "nvidia": "nim",
    "groq": "groq",
    "cohere": "cohere",
    "samba": "samba",
    "sambanova": "samba",
    "vercel": "vercel",
    "nous": "nous",
    "mistral": "mistral",
    "gh": "github",
    "github": "github",
    "cf": "cloudflare",
    "cloudflare": "cloudflare",
    "zen": "opencode",
    "opencode": "opencode",
    "zai": "zai",
    "llm7": "llm7",
    "ovh": "ovh",
    "sf": "siliconflow",
    "siliconflow": "siliconflow",
}

_GENERIC_SLUGS = frozenset({"free", "auto"})
_SIZE_SUFFIX_RE = re.compile(r"(?:-\d+(?:\.\d+)?[bm])+(?:-a\d+(?:\.\d+)?[bm])?(?:-reasoning)?$")
_STATUS_ORDER = {"ready": 0, "throttled": 1, "degraded": 2, "cooling": 3, "blocked": 4, "auth_error": 5}


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_dict(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def canonical_provider(ep: Endpoint) -> str:
    """Map an sr_free/boat endpoint to a canonical provider id (e.g. `boat-nvidia` + `nim` -> `nim`)."""
    raw = str(ep.provider or "").strip().lower()
    if raw.startswith("boat-"):
        raw = raw[5:]
    if raw in _PROVIDER_PREFIX_ALIAS:
        return _PROVIDER_PREFIX_ALIAS[raw]
    # Per-model buckets like `groq-gpt-oss-120b` or `samba-glm-5.3`
    head = raw.split("-", 1)[0]
    if head in _PROVIDER_PREFIX_ALIAS:
        return _PROVIDER_PREFIX_ALIAS[head]
    if ep.router_name and "-" in ep.router_name:
        rhead = ep.router_name.split("-", 1)[0].lower()
        if rhead in _PROVIDER_PREFIX_ALIAS:
            return _PROVIDER_PREFIX_ALIAS[rhead]
    return head or raw or "other"


def _clean_slug(raw: str) -> str:
    parts = [p for p in str(raw or "").removesuffix(":free").split("/") if p]
    if not parts:
        return "unknown"
    leaf = parts[-1]
    if leaf.lower() in _GENERIC_SLUGS and len(parts) > 1:
        leaf = f"{parts[-2]}-{leaf}"
    return re.sub(r"[^a-z0-9.\-]+", "-", leaf.lower()).strip("-") or "unknown"


def _match_key(slug: str) -> str:
    """Fuzzy cross-source key that pairs verbose Boat IDs with shorter mbp router slugs."""
    k = _SIZE_SUFFIX_RE.sub("", slug)
    k = re.sub(r"^nemotron-3-nano-omni$", "nemotron-nano-omni", k)
    return k or slug


def _has_size_suffix(slug: str) -> bool:
    return bool(_SIZE_SUFFIX_RE.search(slug))


def model_slug(ep: Endpoint) -> str:
    """Short human-readable model slug for a pinned free endpoint."""
    if ep.kind == "boat":
        # ep.model is "<provider>/<org>/<model>[:free]" -> strip leading "<provider>/"
        inner = ep.model.split("/", 1)[1] if "/" in ep.model else ep.model
        return _clean_slug(inner)
    if ep.router_name:
        # ep.router_name is "<prefix>-<slug>"
        prefix, _, rest = ep.router_name.partition("-")
        if prefix.lower() in _PROVIDER_PREFIX_ALIAS and rest:
            return _clean_slug(rest)
        return _clean_slug(ep.router_name)
    return _clean_slug(ep.family or ep.model)


def _load_latest_outcomes(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("kind") != "execution":
            continue
        ep_id = str(row.get("endpoint") or "").strip()
        if not ep_id:
            continue
        try:
            ts = float(row.get("ts", 0.0))
        except (TypeError, ValueError):
            continue
        prev = latest.get(ep_id)
        if prev is None or ts >= float(prev.get("ts", 0.0)):
            latest[ep_id] = row
    return latest


def _limits_by_bucket(limits: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = {
        f"{m.get('provider')}-{str(m.get('model', '')).split('/')[-1]}": m
        for m in (limits.get("models") or [])
        if isinstance(m, dict)
    }
    accounts = limits.get("accounts")
    if isinstance(accounts, dict):
        rows.update(accounts)
    return rows


def _pace_usage_percent(bucket_name: str, pace_usage: dict[str, Any], limit_rows: dict[str, dict[str, Any]]) -> float:
    row = pace_usage.get(bucket_name)
    lim = limit_rows.get(bucket_name)
    if not isinstance(row, dict) or not isinstance(lim, dict):
        return 0.0
    best = 0.0
    for key in ("rpm", "rph", "rpd", "tpm", "tpd"):
        cap = lim.get(key)
        used = row.get(key)
        if isinstance(cap, (int, float)) and cap > 0 and isinstance(used, (int, float)) and used >= 0:
            best = max(best, min(100.0, (float(used) / float(cap)) * 100.0))
    return best


def boat_health_url(boat_url: str) -> str | None:
    base = str(boat_url or "").strip().rstrip("/")
    if not base:
        return None
    if base.endswith("/v1"):
        base = base[:-3]
    return base + "/health"


def _evaluate_endpoint(
    ep: Endpoint,
    *,
    now: float,
    blocked: dict[str, Any],
    pace_usage: dict[str, Any],
    limit_rows: dict[str, dict[str, Any]],
    boat_cooling: set[str],
    latest_outcomes: dict[str, dict[str, Any]],
    sat_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    source = "boat" if ep.kind == "boat" else "mbp"
    used = 0.0
    status = "ready"
    resets_at: float | None = None
    reason = ""

    # 1. Explicit free-pace.json block (per-model or per-account)
    if ep.kind == "sr_free" and ep.router_name:
        b = bucket(ep.router_name)
        blk = blocked.get(ep.router_name) or blocked.get(b)
        if isinstance(blk, dict) and float(blk.get("until", 0) or 0) > now:
            used = 100.0
            why = str(blk.get("why") or "blocked")
            status = "cooling" if "429" in why else "blocked"
            resets_at = float(blk["until"])
            reason = why[:80]

    # 2. Live Boat freeshim /health cooling list
    if used < 100.0 and ep.kind == "boat" and ep.model in boat_cooling:
        used = 100.0
        status = "cooling"
        reason = "429 cooling"

    # 3. Recent execution outcomes (429 cooldown or 401/402 auth/credit error, cleared on newer 200)
    if used < 100.0:
        last = latest_outcomes.get(ep.id)
        if isinstance(last, dict) and not last.get("ok"):
            try:
                age = max(0.0, now - float(last.get("ts", 0.0)))
                code = int(last.get("status", 0) or 0)
            except (TypeError, ValueError):
                age, code = 1e9, 0
            if code == 429 and age <= OUTCOME_429_COOLDOWN_S:
                used = 100.0
                status = "cooling"
                resets_at = float(last["ts"]) + OUTCOME_429_COOLDOWN_S
                reason = "recent 429"
            elif code in (401, 402) and age <= OUTCOME_AUTH_WINDOW_S:
                used = 100.0
                status = "auth_error"
                reason = f"HTTP {code}"

    # 4. Active bucket pacing ratio from free-pace.json vs limits.json
    if used < 100.0 and ep.kind == "sr_free" and ep.router_name:
        pct = _pace_usage_percent(bucket(ep.router_name), pace_usage, limit_rows)
        if pct > 0.0:
            used = pct
            status = "throttled" if pct >= 80.0 else "ready"

    # 5. Live saturation tracker (real x-ratelimit-* headers + rolling RPD/TPD counters)
    if isinstance(sat_state, dict):
        if sat_state.get("auth_blocked"):
            used = 100.0
            status = "auth_error"
            reason = "auth error"
            if sat_state.get("auth_blocked_until"):
                resets_at = float(sat_state["auth_blocked_until"])
        elif sat_state.get("cooling"):
            used = 100.0
            status = "cooling"
            reason = "429 cooling"
            if sat_state.get("cooldown_until"):
                resets_at = float(sat_state["cooldown_until"])
        else:
            sat_pct = float(sat_state.get("used_pct") or 0.0)
            if sat_pct > used:
                used = min(100.0, sat_pct)
                if used >= 80.0 and status == "ready":
                    status = "throttled"

    return {
        "source": source,
        "used": max(0.0, min(100.0, used)),
        "status": status,
        "resets_at": resets_at,
        "reason": reason,
        "ttft_s": ep.ttft_s,
        "headroom_rpm": ep.headroom_rpm,
    }


def _format_detail(paths: list[dict[str, Any]], merged_status: str) -> str:
    sources = " + ".join(sorted({p["source"] for p in paths}))
    parts: list[str] = []
    if merged_status == "ready":
        parts.append("ready")
    elif merged_status == "throttled":
        parts.append("throttled")
    elif merged_status == "degraded":
        cool = [p["source"] for p in paths if p["used"] >= 100.0]
        ok = [p["source"] for p in paths if p["used"] < 100.0]
        parts.append(f"{'/'.join(cool)} cooling, {'/'.join(ok)} ready")
    else:
        reasons = [p["reason"] for p in paths if p["reason"]]
        parts.append(reasons[0] if reasons else merged_status.replace("_", " "))
    parts.append(sources)
    ttfts = [p["ttft_s"] for p in paths if isinstance(p.get("ttft_s"), (int, float)) and p["ttft_s"] > 0]
    if ttfts:
        parts.append(f"{min(ttfts):.1f}s")
    hrs = [p["headroom_rpm"] for p in paths if isinstance(p.get("headroom_rpm"), (int, float)) and p["headroom_rpm"] > 0]
    if hrs:
        parts.append(f"{sum(hrs):.1f} rpm")
    return " · ".join(parts)


def _provider_subtitle(partitions: list[dict[str, Any]]) -> str:
    total = len(partitions)
    ready = sum(1 for p in partitions if p["status"] in ("ready", "throttled"))
    degraded = sum(1 for p in partitions if p["status"] == "degraded")
    cooling = sum(1 for p in partitions if p["status"] == "cooling")
    blocked = sum(1 for p in partitions if p["status"] in ("blocked", "auth_error"))
    pieces = [f"{ready}/{total} ready"]
    if degraded:
        pieces.append(f"{degraded} degraded")
    if cooling:
        pieces.append(f"{cooling} cooling")
    if blocked:
        pieces.append(f"{blocked} unavailable")
    return " · ".join(pieces)


def build_quota_snapshot(
    reg: Registry,
    cfg: Config,
    *,
    now: float | None = None,
    boat_health: dict[str, Any] | None = None,
    outcome_rows: list[dict[str, Any]] | None = None,
    saturation_state: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a T3 Code / Elements `HttpQuotaResponse` (version 1) payload for `sr:free`."""
    now_ts = time.time() if now is None else float(now)
    pace_doc = _json_dict(cfg.pace_json)
    blocked = {
        k: v
        for k, v in (pace_doc.get("blocked") or {}).items()
        if isinstance(v, dict) and float(v.get("until", 0) or 0) > now_ts
    }
    pace_usage = pace_doc.get("usage") if isinstance(pace_doc.get("usage"), dict) else {}
    limit_rows = _limits_by_bucket(_json_dict(cfg.limits_json))
    boat_cooling = {
        str(m)
        for m in ((boat_health or {}).get("cooling") or [])
        if isinstance(m, str) and m.strip()
    }
    latest_outcomes = _load_latest_outcomes(outcome_rows or [])

    # Group pinned free endpoints by provider. Never collapse two endpoints from the same source
    # (e.g. groq-gpt-oss-120b vs groq-gpt-oss-20b); fuzzy size-suffix matching only pairs a Boat
    # model with an existing mbp router slug that omits the parameter-size suffix.
    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    free_eps = sorted(
        (
            e
            for e in reg.endpoints.values()
            if e.is_free and e.pinned and not e.cascade and not GOOGLE_RE.search(f"{e.id} {e.model}")
        ),
        # Prefer sr_free first so router's clean short slug becomes the display label when both exist.
        key=lambda e: (0 if e.kind == "sr_free" else 1, e.id),
    )

    for ep in free_eps:
        prov = canonical_provider(ep)
        slug = model_slug(ep)
        source = "boat" if ep.kind == "boat" else "mbp"
        bucket_map = grouped.setdefault(prov, {})
        entry = bucket_map.get(slug)
        if entry is None and source == "boat":
            mkey = _match_key(slug)
            for existing_slug, candidate in bucket_map.items():
                if source in candidate["sources"]:
                    continue
                if existing_slug == mkey or (not _has_size_suffix(existing_slug) and _match_key(existing_slug) == mkey):
                    entry = candidate
                    break
        if entry is None:
            entry = {"slug": slug, "sources": set(), "paths": []}
            bucket_map[slug] = entry
        elif len(slug) < len(entry["slug"]):
            entry["slug"] = slug
        entry["sources"].add(source)
        entry["paths"].append(
            _evaluate_endpoint(
                ep,
                now=now_ts,
                blocked=blocked,
                pace_usage=pace_usage,
                limit_rows=limit_rows,
                boat_cooling=boat_cooling,
                latest_outcomes=latest_outcomes,
                sat_state=(saturation_state or {}).get(ep.id),
            )
        )

    accounts: list[dict[str, Any]] = []
    for prov, models in grouped.items():
        if not models:
            continue
        display_label, accent = PROVIDER_META.get(prov, (prov.title(), "#64748b"))
        partitions: list[dict[str, Any]] = []
        provider_resets: list[float] = []

        for mkey, info in sorted(models.items()):
            paths = info["paths"]
            used_avg = sum(p["used"] for p in paths) / len(paths)
            used_pct = max(0, min(100, int(round(used_avg))))
            all_down = all(p["used"] >= 100.0 for p in paths)
            some_down = any(p["used"] >= 100.0 for p in paths)
            if all_down:
                # Pick highest-severity status across down paths
                merged_status = max((p["status"] for p in paths), key=lambda s: _STATUS_ORDER.get(s, 99))
            elif some_down:
                merged_status = "degraded"
            elif any(p["status"] == "throttled" for p in paths):
                merged_status = "throttled"
            else:
                merged_status = "ready"

            path_resets = [p["resets_at"] for p in paths if p["resets_at"] is not None and p["resets_at"] > now_ts]
            earliest_reset = min(path_resets) if path_resets else None
            if earliest_reset is not None:
                provider_resets.append(earliest_reset)

            partition: dict[str, Any] = {
                "id": f"{prov}:{info['slug']}",
                "label": info["slug"],
                "usedPercent": used_pct,
                "status": merged_status,
                "detail": _format_detail(paths, merged_status),
            }
            if earliest_reset is not None:
                partition["resetsAt"] = _iso_utc(earliest_reset)
            partitions.append(partition)

        partitions.sort(key=lambda p: (_STATUS_ORDER.get(p["status"], 99), p["usedPercent"], p["label"]))
        prov_used = max(0, min(100, int(round(sum(p["usedPercent"] for p in partitions) / len(partitions)))))
        window: dict[str, Any] = {
            "id": WINDOW_ID,
            "kind": "other",
            "label": WINDOW_LABEL,
            "usedPercent": prov_used,
            "partitions": partitions,
        }
        if provider_resets:
            window["resetsAt"] = _iso_utc(min(provider_resets))

        accounts.append({
            "id": prov,
            "label": display_label,
            "weight": len(partitions),
            "subtitle": _provider_subtitle(partitions),
            "accentColor": accent,
            "windows": [window],
        })

    accounts.sort(key=lambda a: (-a["weight"], a["label"].lower()))
    return {"version": 1, "accounts": accounts}
