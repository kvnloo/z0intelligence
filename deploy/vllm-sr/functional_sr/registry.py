"""Endpoint inventory: every place a request could go, with its privacy ceiling and its measured/unknown speed.

Sources (all read-only, all optional): deploy/vllm-sr/pool.json (free backends on mbp's router), Boat's
srfree/best.json (verified free models behind the Boat shim), limits.json + free-pace.json (rpm headroom),
configured local llama-server models, configured paid seats. A missing file means fewer endpoints, never a crash.
"""
from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import direct, outcomes
from .config import Config

TIERS = ("T0", "T1", "T2", "T3", "T4")

# Same ban as no_google_guard.py (router deploy) plus the Gemma family, which free_pool.CLOSED also treats as Google.
GOOGLE_RE = re.compile(
    r"gemini|google|generativelanguage|aiplatform|vertex|palm|bard|gemma|GOOGLE_API_KEY|GEMINI_API_KEY", re.I)

# kind -> highest tier it may ever see. T4 is never allowed anywhere.
KIND_CEILING = {"sr_free": "T0", "boat": "T0", "local": "T3", "paid": "T1"}
FREE_KINDS = ("sr_free", "boat")
DEFAULT_CONCURRENCY = {"sr_free": 8, "boat": 4, "local": 1, "paid": 2}
SHARED_BUCKETS = {"or-": "openrouter", "kilo-": "kilo", "nim-": "nim", "cohere-": "cohere", "zai-": "zai", "llm7-": "llm7"}
# Unmeasured defaults so O14 can still rank; `measured: false` is reported so nobody mistakes them for data.
DEFAULT_TTFT = {"sr_free": 2.0, "boat": 4.0, "local": 1.5, "paid": 1.5}
DEFAULT_TPS = {"sr_free": 80.0, "boat": 50.0, "local": 30.0, "paid": 60.0}


def tier_rank(t: str) -> int:
    return TIERS.index(t)


def join(*tiers: str) -> str:
    return max(tiers, key=tier_rank)


@dataclass
class Endpoint:
    id: str
    kind: str                       # sr_free | boat | local | paid
    base_url: str                   # OpenAI-compatible base (".../v1")
    model: str                      # model name sent upstream
    provider: str = ""              # concurrency / quota bucket
    family: str = ""                # model key (for vllm-sr/m/<model> grouping)
    router_name: str | None = None  # name in the vllm-sr router config (compiler eligibility), None = not in router
    seat_kind: str | None = None    # paid: direct_sdk | hermes_seat | chatgpt
    lane: str | None = None         # paid: live.json lane
    ttft_s: float | None = None
    tps: float | None = None
    p_accept: float = 0.9
    p_accept_source: str = "prior"
    effective_n: float = 0.0
    verified_rate: float | None = None
    exec_rate: float | None = None
    quality: float | None = None
    verified: bool = False
    headroom_rpm: float | None = None
    blocked: str | None = None
    pinned: bool = False            # a single host (vllm-sr/b/...) rather than a cascade
    cascade: bool = False
    tools: bool | None = None
    max_concurrency: int = 0
    api_key_env: str | None = None
    env_file: str | None = None
    headers: dict = field(default_factory=dict)
    configured: bool = True

    def __post_init__(self):
        self.max_concurrency = self.max_concurrency or DEFAULT_CONCURRENCY.get(self.kind, 2)
        self.provider = self.provider or self.kind

    @property
    def ceiling(self) -> str:
        return KIND_CEILING[self.kind]

    @property
    def is_free(self) -> bool:
        return self.kind in FREE_KINDS

    @property
    def measured(self) -> bool:
        return self.ttft_s is not None and self.tps is not None

    def eff_ttft(self) -> float:
        return self.ttft_s if self.ttft_s is not None else DEFAULT_TTFT[self.kind]

    def eff_tps(self) -> float:
        return self.tps if self.tps is not None else DEFAULT_TPS[self.kind]

    def public(self) -> dict:
        return {"id": self.id, "object": "model", "owned_by": self.provider, "tier": self.ceiling,
                "tiers": list(TIERS[: tier_rank(self.ceiling) + 1]), "endpoint_kind": self.kind, "model": self.model,
                "ttft_s": self.ttft_s, "tps": self.tps, "measured": self.measured, "verified": self.verified,
                "p_accept": self.p_accept, "p_accept_source": self.p_accept_source, "effective_n": self.effective_n,
                "verified_rate": self.verified_rate, "exec_rate": self.exec_rate,
                "quality": self.quality, "headroom_rpm": self.headroom_rpm,
                "blocked": self.blocked, "pinned": self.pinned, "configured": self.configured,
                "seat_kind": self.seat_kind, "lane": self.lane}


def _json(path) -> dict:
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def bucket(backend: str) -> str:
    for prefix, b in SHARED_BUCKETS.items():
        if backend.startswith(prefix):
            return b
    return backend


def _limit_rows(limits: dict, *, offers_json: Path | None = None, now: float | None = None) -> dict:
    rows = {f"{m.get('provider')}-{str(m.get('model', '')).split('/')[-1]}": m for m in limits.get("models", [])}
    merged = rows | (limits.get("accounts") or {})
    if offers_json is not None:
        sr_dir = str(Path(__file__).resolve().parent.parent)
        if sr_dir not in sys.path:
            sys.path.insert(0, sr_dir)
        import offer_rows_consumer as orc
        return orc.merge_limit_rows(merged, offers_path=offers_json, now=now)
    return merged


def _extract_model_ids(payload: dict) -> list[str]:
    """Extract advertised model IDs from OpenAI `/v1/models` or llama.cpp `models` payloads."""
    ids: list[str] = []
    for m in (payload.get("data") or []):
        if isinstance(m, dict):
            mid = str(m.get("id") or "").strip()
            if mid and mid not in ids:
                ids.append(mid)
    if not ids:
        for m in (payload.get("models") or []):
            if isinstance(m, dict):
                mid = str(m.get("model") or m.get("name") or "").strip()
                if mid and mid not in ids:
                    ids.append(mid)
    return ids


class Registry:
    def __init__(self, cfg: Config, now: float | None = None):
        self.cfg = cfg
        self.now = now if now is not None else time.time()
        self.endpoints: dict[str, Endpoint] = {}
        self.notes: list[str] = []
        self._build()

    # -- queries -------------------------------------------------------------------------------------------------
    def get(self, ident: str) -> Endpoint | None:
        return self.endpoints.get(ident)

    def of_kind(self, *kinds, pinned: bool | None = None, include_cascade=False) -> list[Endpoint]:
        out = [e for e in self.endpoints.values() if e.kind in kinds]
        if pinned is not None:
            out = [e for e in out if e.pinned == pinned]
        if not include_cascade:
            out = [e for e in out if not e.cascade]
        return out

    def models_for(self, key: str) -> list[Endpoint]:
        """Endpoints serving model `key` (matches family, model id, or endpoint id), non-cascade."""
        k = key.lower()
        return [e for e in self.endpoints.values() if not e.cascade and k in (e.family.lower(), e.model.lower(), e.id.lower())]

    # -- build ---------------------------------------------------------------------------------------------------
    def _add(self, e: Endpoint):
        if e.is_free and (GOOGLE_RE.search(e.model) or GOOGLE_RE.search(e.id) or GOOGLE_RE.search(e.base_url)):
            self.notes.append(f"dropped {e.id}: Google/Gemini is banned on free lanes")
            return
        self.endpoints[e.id] = e

    def _build(self):
        cfg = self.cfg
        limits = _limit_rows(_json(cfg.limits_json), offers_json=cfg.offers_json, now=self.now)
        blocked = {k: v for k, v in (_json(cfg.pace_json).get("blocked") or {}).items()
                   if isinstance(v, dict) and float(v.get("until", 0)) > self.now}
        pool = _json(cfg.pool_json).get("rows", [])
        per_bucket: dict = {}
        alive = [r for r in pool if r.get("tool_status") == 200 or r.get("boat_verified")]
        for r in alive:
            per_bucket[bucket(r["name"])] = per_bucket.get(bucket(r["name"]), 0) + 1

        def head(name):
            b = bucket(name)
            why = (blocked.get(name) or blocked.get(b) or {}).get("why")
            if name in blocked or b in blocked:
                return 0.0, why or "blocked by free-pace"
            cap = (limits.get(b) or {}).get("rpm")
            return (round(cap / max(per_bucket.get(b, 1), 1), 2) if cap else None), None

        direct_specs = direct.load_direct_specs(cfg.sr_config_yaml) if cfg.direct_free else {}
        env_file_str = str(cfg.env_file) if cfg.env_file else None

        def resolve_direct(name: str) -> tuple[str, str, str | None, dict] | None:
            spec = direct_specs.get(name)
            if spec is None:
                return None
            d_url, d_model, d_key_env = spec
            has_key = bool(direct.resolve_key(d_key_env, cfg.env_file))
            if d_url != direct.KILO_URL and not has_key:
                return None
            return d_url, d_model, (d_key_env if has_key else None), {"User-Agent": "vllm-sr-free/1"}

        by_model: dict = {}
        seen_names: set[str] = set()
        for r in alive:
            name = r["name"]
            seen_names.add(name)
            fam = name.split("-", 1)[1] if "-" in name else name
            hr, why = head(name)
            tool_ok = bool(r.get("tool_call"))
            d = resolve_direct(name)
            if d is not None:
                d_url, d_model, d_key_env, d_hdrs = d
                e = Endpoint(id=f"vllm-sr/b/{name}", kind="sr_free", base_url=d_url, model=d_model,
                             provider=bucket(name), family=fam, router_name=name, pinned=True, tools=tool_ok,
                             ttft_s=float(r["tool_s"]) if tool_ok and r.get("tool_s") is not None else None,
                             tps=None, p_accept=0.9 if tool_ok else 0.6, verified=tool_ok, headroom_rpm=hr, blocked=why,
                             api_key_env=d_key_env, env_file=env_file_str, headers=d_hdrs)
            else:
                e = Endpoint(id=f"vllm-sr/b/{name}", kind="sr_free", base_url=cfg.sr_url, model=f"vllm-sr/b/{name}",
                             provider=bucket(name), family=fam, router_name=name, pinned=True, tools=tool_ok,
                             ttft_s=float(r["tool_s"]) if tool_ok and r.get("tool_s") is not None else None,
                             tps=None, p_accept=0.9 if tool_ok else 0.6, verified=tool_ok, headroom_rpm=hr, blocked=why)
            self._add(e)
            if e.id in self.endpoints:
                by_model.setdefault(fam, []).append(e)
        if cfg.direct_free:
            for name in sorted(direct.BUILTIN_GROQ_DIRECT):
                if name in seen_names:
                    continue
                d = resolve_direct(name)
                if d is None:
                    continue
                d_url, d_model, d_key_env, d_hdrs = d
                fam = name.split("-", 1)[1] if "-" in name else name
                hr, why = head(name)
                e = Endpoint(id=f"vllm-sr/b/{name}", kind="sr_free", base_url=d_url, model=d_model,
                             provider=bucket(name), family=fam, router_name=name, pinned=True, tools=True,
                             ttft_s=0.4, tps=None, p_accept=0.85, verified=True, headroom_rpm=hr, blocked=why,
                             api_key_env=d_key_env, env_file=env_file_str, headers=d_hdrs)
                self._add(e)
                if e.id in self.endpoints:
                    by_model.setdefault(fam, []).append(e)
        for fam, hosts in by_model.items():
            ts = [h.ttft_s for h in hosts if h.ttft_s is not None]
            hs = [h.headroom_rpm for h in hosts if h.headroom_rpm is not None]
            live = [h for h in hosts if not h.blocked]
            self._add(Endpoint(id=f"vllm-sr/m/{fam}", kind="sr_free", base_url=cfg.sr_url, model=f"vllm-sr/m/{fam}",
                               provider="sr", family=fam, router_name=None, ttft_s=min(ts) if ts else None,
                               p_accept=max(h.p_accept for h in hosts), verified=any(h.verified for h in hosts),
                               headroom_rpm=round(sum(hs), 2) if hs else None,
                               blocked=None if live else "every host blocked"))
        # named cascades of the router (virtual models); fastest/ordering is the router's job
        pace_ts = [e.ttft_s for e in self.endpoints.values() if e.ttft_s is not None and e.pinned]
        for name in ("free", "turbo", "auto", "free-quality", "free-classify", "free-extract", "free-format",
                     "free-reason", "free-verify", "free-longctx"):
            self._add(Endpoint(id=f"vllm-sr/{name}", kind="sr_free", base_url=cfg.sr_url, model=f"vllm-sr/{name}",
                               provider="sr", family=name, cascade=True, p_accept=0.97,
                               ttft_s=(min(pace_ts) if name == "turbo" else sorted(pace_ts)[len(pace_ts) // 2]) if pace_ts else None))
        # Boat's verified pool behind the shim
        for mid, row in sorted((_json(cfg.boat_best).get("rows") or {}).items()):
            if not isinstance(row, dict):
                continue
            rel = float(row.get("reliability", 0.9) or 0.9)
            self._add(Endpoint(id=f"boat/{mid}", kind="boat", base_url=cfg.boat_url, model=mid, provider=f"boat-{mid.split('/')[0]}",
                               family=mid.split("/", 1)[-1], pinned=True, verified=True, p_accept=max(min(rel, 1.0), 0.05),
                               quality=row.get("quality_hard"), ttft_s=row.get("total_p50"), tps=None))
        # local llama-server on Studio (auto-discover live /v1/models when enabled; fallback to cfg.local_models)
        local_ids = list(cfg.local_models)
        if cfg.discover_local and cfg.local_url:
            from . import upstream
            probe = upstream.get_json(cfg.local_url + "/models", min(cfg.probe_timeout, 0.5))
            if probe.get("ok") and isinstance(probe.get("data"), dict):
                discovered = _extract_model_ids(probe["data"])
                if discovered:
                    local_ids = discovered
        for m in local_ids:
            self._add(Endpoint(id=f"local/{m}", kind="local", base_url=cfg.local_url, model=m, provider="local", family=m,
                               pinned=True, verified=True, p_accept=0.98))
        # optional local Voltron-1.3 Arm C Q4 MLX server (:11531); silently skipped if not running
        if cfg.voltron_local_url:
            voltron_ids = list(cfg.voltron_local_models)
            if not voltron_ids and cfg.discover_local:
                from . import upstream
                vprobe = upstream.get_json(cfg.voltron_local_url + "/models", min(cfg.probe_timeout, 0.5))
                if vprobe.get("ok") and isinstance(vprobe.get("data"), dict):
                    voltron_ids = _extract_model_ids(vprobe["data"])
            for vm in voltron_ids:
                self._add(Endpoint(id=f"local/{vm}", kind="local", base_url=cfg.voltron_local_url, model=vm,
                                   provider="voltron-local", family=vm, pinned=True, verified=True, p_accept=0.98,
                                   ttft_s=0.04, tps=275.0, max_concurrency=4))
        # paid seats (dispatched to a bridge; never through vllm-sr)
        for s in cfg.seats:
            url = s.get("base_url") or ""
            self._add(Endpoint(id=s["id"], kind="paid", base_url=url, model=s.get("model", ""), provider=f"seat-{s.get('lane', s['id'])}",
                               family=s.get("model", ""), seat_kind=s.get("kind", "direct_sdk"), lane=s.get("lane"),
                               p_accept=float(s.get("p_accept", 0.97)), verified=bool(url), pinned=True,
                               ttft_s=s.get("ttft_s"), tps=s.get("tps"), api_key_env=s.get("api_key_env"),
                               headers=dict(s.get("headers") or {}), configured=bool(url),
                               max_concurrency=int(s.get("max_concurrency", 0))))
        self._apply_outcomes()

    def _apply_outcomes(self):
        if self.cfg.outcomes_jsonl is None:
            return
        agg, _ = outcomes.OutcomeStore(self.cfg.outcomes_jsonl).aggregate(self.now)
        if not agg:
            return
        for ident, st in agg.items():
            ep = self.endpoints.get(ident)
            if ep is not None:
                outcomes.apply_to_endpoint(ep, st)
        # Propagate observed metrics from pinned vllm-sr/b/<host> endpoints up to vllm-sr/m/<family> when unmeasured directly.
        for ep in self.endpoints.values():
            if ep.kind == "sr_free" and not ep.pinned and not ep.cascade and ep.id not in agg:
                kids = [h for h in self.endpoints.values() if h.kind == "sr_free" and h.pinned and h.family == ep.family and h.id in agg]
                if not kids:
                    continue
                k_ttfts = [h.ttft_s for h in kids if h.ttft_s is not None]
                k_tps = [h.tps for h in kids if h.tps is not None]
                if k_ttfts:
                    ep.ttft_s = min(k_ttfts)
                if k_tps:
                    ep.tps = max(k_tps)
                best = max(kids, key=lambda h: (h.p_accept_source == "verified", h.effective_n, h.p_accept))
                ep.p_accept = best.p_accept
                ep.p_accept_source = best.p_accept_source
                ep.effective_n = round(sum(h.effective_n for h in kids), 3)
                ep.verified_rate = best.verified_rate
                ep.exec_rate = best.exec_rate
