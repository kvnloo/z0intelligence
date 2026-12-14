"""Live burn-pace and the O14 placement objective.

O14 (Kerdoios, agreed 2026-10-24, lambda = 1 unmeasured):

    score = (ttft_s + expected_out_tokens / max(tps, 1)) * (1 + lam * burn_pace) / max(p_accept, 0.05)      lower = better

Inputs, all read-only and all optional:
  ~/.local/state/routing/live.json    paid-seat meters (band, pace_ratio, weekly_used_pct) - missing/stale => "pace unknown"
  policy/routing.json                 seat guards (claude_seats.balance.weekly_guard_for_fable / live_stale_min)
  registry                            free pool: pool.json, Boat best.json, limits.json + free-pace.json headroom
Paid seats are ranked here but never dispatched through vllm-sr; they carry their own bridge endpoint.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import saturation, security
from .config import Config
from .registry import Endpoint, Registry, _json, _limit_rows

UNKNOWN_PACE = 1.5      # paid seat with no fresh meter: assume ahead of pace (caution), never "free to burn"
WEEKLY_GUARD = 95.0     # % weekly used at/above which a paid seat is not offered (routing.json overrides)
HARD_BANDS = ("hard-stop", "hard-stop-exhausted", "capped", "exhausted")
UNIFIED_BANDS = ("under-burn", "on-pace", "caution", "throttle", "conserve", "hard-stop")
_BAND_ALIASES = {
    "hard-stop-exhausted": "hard-stop",
    "capped": "hard-stop",
    "exhausted": "hard-stop",
    "hard-throttle": "conserve",
    "offload-first": "conserve",
    "elevated": "throttle",
    "over-pace": "throttle",
}
_SOFT_BAND_PENALTY = {
    "under-burn": 0.0,
    "on-pace": 0.0,
    "unknown": 0.0,
    "caution": 0.25,
    "throttle": 0.6,
    "conserve": 1.25,
}
RESET_CONTINUE_MODES = frozenset({"fable-reset-continue", "full-reset-continue", "credit-drain"})
EXHAUSTED_TIERS = frozenset({"exhausted", "hard-stop", "hard_stop", "capped", "none"})
BACKOFF_PACE_SCALE_S = 60.0  # 60s pacing backoff adds +1.0 smooth O14 burn_pace pressure (never binary lockout)


def _num(v) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        f = float(v)
        if math.isfinite(f):
            return f
    return None


def normalize_band(band: str | None) -> str:
    b = str(band or "").strip().lower()
    if not b:
        return "unknown"
    return _BAND_ALIASES.get(b, b)


def o14_score(ttft_s: float, expected_out_tokens: float, tps: float, burn_pace: float, p_accept: float, lam: float = 1.0) -> float:
    return (ttft_s + expected_out_tokens / max(tps, 1.0)) * (1.0 + lam * burn_pace) / max(p_accept, 0.05)


# --- live.json ----------------------------------------------------------------------------------------------------
def _ts(s) -> float | None:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


@dataclass
class Live:
    present: bool
    age_min: float | None
    stale: bool
    lanes: dict
    source: str = ""
    weekly_guard: float = WEEKLY_GUARD

    def public(self) -> dict:
        return {"present": self.present, "age_min": None if self.age_min is None else round(self.age_min, 1),
                "stale": self.stale, "lanes": sorted(self.lanes), "source": self.source}


def load_live(cfg: Config, now: float | None = None) -> Live:
    """Never raises: missing, unreadable, malformed or stale files all yield a Live that says so."""
    now = now if now is not None else __import__("time").time()
    guard, stale_min = WEEKLY_GUARD, cfg.live_stale_min
    if cfg.routing_json:
        try:
            bal = json.loads(Path(cfg.routing_json).read_text()).get("claude_seats", {}).get("balance", {})
            guard = float(bal.get("weekly_guard_for_fable", guard))
            stale_min = float(bal.get("live_stale_min", stale_min))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    try:
        d = json.loads(Path(cfg.live_json).read_text())
        if not isinstance(d, dict) or not isinstance(d.get("lanes"), dict):
            raise ValueError("no lanes")
    except (OSError, ValueError, TypeError):
        return Live(False, None, True, {}, "", guard)
    t = _ts(d.get("lanes_at")) or _ts(d.get("refreshed_at"))
    age = None if t is None else max(0.0, (now - t) / 60.0)
    return Live(True, age, age is None or age > stale_min, d["lanes"], str(d.get("source", "")), guard)


# --- burn pace ----------------------------------------------------------------------------------------------------
def burn_state(ep: Endpoint, live: Live) -> dict:
    """{burn_pace, pace_known, eligible, why, quota_headroom_pct, band, ...} for one endpoint."""
    if ep.kind == "paid":
        lane = live.lanes.get(ep.lane or "")
        if not live.present or live.stale or not isinstance(lane, dict):
            return {"burn_pace": UNKNOWN_PACE, "pace_known": False, "eligible": True, "band": "unknown",
                    "canonical_band": "unknown", "quota_headroom_pct": None, "backoff_s": 0.0,
                    "codex_tier": None, "allowed_models": None, "reset_credit_mode": None,
                    "observed_ewma_pct_per_h": None, "effective_sustainable_pct_per_h": None,
                    "why": "live.json " + ("missing" if not live.present else "stale" if live.stale else f"has no lane {ep.lane!r}") + ": assuming caution pace"}
        used = _num(lane.get("weekly_used_pct"))
        raw_pace = _num(lane.get("pace_ratio"))
        obs_ewma = _num(lane.get("observed_ewma_pct_per_h"))
        eff_sust = _num(lane.get("effective_sustainable_pct_per_h"))
        raw_backoff = _num(lane.get("backoff_s"))
        backoff_s = max(0.0, raw_backoff) if raw_backoff is not None else 0.0
        band = str(lane.get("band") or "unknown").strip() or "unknown"
        canonical = normalize_band(band)
        raw_credit = lane.get("reset_credit_mode") or lane.get("effective_credit_mode")
        credit_mode = str(raw_credit).strip().lower() if isinstance(raw_credit, str) and raw_credit.strip() else None
        reset_continue = (credit_mode.replace("_", "-") in RESET_CONTINUE_MODES) if credit_mode else False
        raw_tier = lane.get("codex_tier")
        codex_tier = str(raw_tier).strip() if isinstance(raw_tier, str) and raw_tier.strip() else None
        codex_tier_norm = codex_tier.lower() if codex_tier else None
        raw_allowed = lane.get("allowed_models")
        allowed_models = [str(m) for m in raw_allowed if m is not None] if isinstance(raw_allowed, list) else None

        ewma_ratio = max(0.0, obs_ewma / eff_sust) if (obs_ewma is not None and eff_sust is not None and eff_sust > 0.0) else None
        if raw_pace is not None:
            base_pace = max(0.0, raw_pace)
            if reset_continue and ewma_ratio is not None:
                base_pace = min(base_pace, ewma_ratio)
            pace_known = True
        elif ewma_ratio is not None:
            base_pace = ewma_ratio
            pace_known = True
        elif reset_continue:
            base_pace = 0.0
            pace_known = True
        else:
            base_pace = UNKNOWN_PACE
            pace_known = False

        if reset_continue:
            # Verified reset credit / credit-drain active: never apply hard exhaustion or throttle penalties.
            burn_pace = round(min(base_pace, 1.0), 4)
        else:
            band_pen = _SOFT_BAND_PENALTY.get(canonical, 0.0)
            backoff_pen = backoff_s / BACKOFF_PACE_SCALE_S if backoff_s > 0.0 else 0.0
            burn_pace = round(max(0.0, base_pace + band_pen + backoff_pen), 4)

        room = None if used is None else round(max(0.0, 100.0 - used), 1)
        why = ""
        ok = True
        if not reset_continue:
            if canonical in HARD_BANDS:
                ok, why = False, f"band {band}: lane is hard-stopped / exhausted"
            elif used is not None and used >= 100.0:
                ok, why = False, f"weekly {used:g}% >= 100% (exhausted)"
            elif codex_tier_norm in EXHAUSTED_TIERS:
                ok, why = False, f"codex_tier {codex_tier}: lane is exhausted"
            elif lane.get("max_workflow_agents") == 0:
                ok, why = False, f"band {band}: lane is throttled to 0 agents"
            elif isinstance(allowed_models, list) and len(allowed_models) == 0:
                ok, why = False, f"band {band}: allowed_models is empty"
            elif used is not None and used >= live.weekly_guard:
                ok, why = False, f"weekly {used:g}% >= guard {live.weekly_guard:g}%"
        return {"burn_pace": burn_pace, "pace_known": pace_known, "eligible": ok, "band": band,
                "canonical_band": canonical, "quota_headroom_pct": room, "why": why, "backoff_s": backoff_s,
                "codex_tier": codex_tier, "allowed_models": allowed_models, "reset_credit_mode": credit_mode,
                "observed_ewma_pct_per_h": obs_ewma, "effective_sustainable_pct_per_h": eff_sust}
    # free and local: pressure falls as rpm headroom grows; unknown headroom = no pressure signal
    if ep.blocked or ep.headroom_rpm == 0:
        return {"burn_pace": 1.0, "pace_known": True, "eligible": False, "band": "blocked", "canonical_band": "blocked",
                "quota_headroom_pct": 0.0, "backoff_s": 0.0, "codex_tier": None, "allowed_models": None,
                "reset_credit_mode": None, "observed_ewma_pct_per_h": None, "effective_sustainable_pct_per_h": None,
                "why": ep.blocked or "no rpm headroom"}
    pace = 0.0 if ep.headroom_rpm is None else round(1.0 / (1.0 + ep.headroom_rpm), 4)
    return {"burn_pace": pace, "pace_known": ep.headroom_rpm is not None, "eligible": True, "band": "free",
            "canonical_band": "free", "quota_headroom_pct": None, "backoff_s": 0.0, "codex_tier": None,
            "allowed_models": None, "reset_credit_mode": None, "observed_ewma_pct_per_h": None,
            "effective_sustainable_pct_per_h": None, "why": ""}


@dataclass
class Scored:
    ep: Endpoint
    score: float
    burn: dict

    def public(self) -> dict:
        out = {"endpoint": self.ep.id, "o14": None if math.isinf(self.score) else round(self.score, 4),
               "burn_pace": self.burn["burn_pace"], "band": self.burn["band"], "eligible": self.burn["eligible"], "why": self.burn["why"]}
        if self.burn.get("backoff_s"):
            out["backoff_s"] = self.burn["backoff_s"]
        if self.burn.get("reset_credit_mode"):
            out["reset_credit_mode"] = self.burn["reset_credit_mode"]
        if self.burn.get("codex_tier"):
            out["codex_tier"] = self.burn["codex_tier"]
        if self.burn.get("allowed_models") is not None:
            out["allowed_models"] = self.burn["allowed_models"]
        return out


def score(ep: Endpoint, live: Live, cfg: Config, out_tokens: float | None = None, lam: float | None = None) -> Scored:
    b = burn_state(ep, live)
    s = o14_score(ep.eff_ttft(), cfg.expected_out_tokens if out_tokens is None else out_tokens, ep.eff_tps(),
                  b["burn_pace"], ep.p_accept, cfg.lam if lam is None else lam)
    return Scored(ep, s if b["eligible"] else float("inf"), b)


def rank(eps, live: Live, cfg: Config, out_tokens=None, lam=None, family: str | None = None) -> list[Scored]:
    """Best first. With `family`, endpoints that carry a quality score for it sort by quality (desc) before O14 breaks ties."""
    sc = [score(e, live, cfg, out_tokens, lam) for e in eps]
    return sorted(sc, key=lambda s: (not s.burn["eligible"], -(s.ep.quality or 0.0) if family else 0.0, s.score, s.ep.id))


# --- candidate selection for a chat request ------------------------------------------------------------------------
def _sr_endpoint(reg: Registry, ident: str, model: str) -> Endpoint:
    """A router backend/model the committed pool.json does not list (the live router has more): free, unmeasured, gated normally."""
    return Endpoint(id=ident, kind="sr_free", base_url=reg.cfg.sr_url, model=ident, provider="sr", family=model,
                    pinned=ident.startswith("vllm-sr/b/"))


def pool_for(route: security.Route, reg: Registry, cls: security.Classification) -> list[Endpoint]:
    k = route.kind
    if k == "local":
        return reg.of_kind("local")
    if k == "voltron":
        return [e for e in reg.of_kind("local") if e.provider == "voltron-local" or "voltron" in e.model.lower()]
    if k == "private":
        return reg.of_kind("paid")
    if k in ("free-private", "free", "turbo"):
        if k == "free" and route.arg:
            head = reg.get(f"vllm-sr/{route.arg}") or _sr_endpoint(reg, f"vllm-sr/{route.arg}", route.arg)
        else:
            head = reg.get(f"vllm-sr/{'free' if k == 'free-private' else k}")
        return ([head] if head else []) + reg.of_kind("boat")
    if k == "auto":
        return list(reg.endpoints.values())
    if k == "m":
        eps = [e for e in reg.models_for(route.arg) if e.kind != "paid" or e.id == route.arg]
        return eps or [_sr_endpoint(reg, f"vllm-sr/m/{route.arg}", route.arg)]
    if k == "b":
        e = reg.get(f"vllm-sr/b/{route.arg}")
        return [e or _sr_endpoint(reg, f"vllm-sr/b/{route.arg}", route.arg)]
    if k == "endpoint":
        e = reg.get(route.arg)
        return [e] if e else []
    return []


def _is_saturation_route(route: security.Route, cfg: Config) -> bool:
    if route.arg in ("groq", "free-saturate", "free-code"):
        return True
    return bool(cfg.saturate_free and route.kind in ("free", "free-private", "turbo"))


def select_candidates(
    route: security.Route,
    cls: security.Classification,
    allow_paid: bool,
    reg: Registry,
    live: Live,
    cfg: Config,
    *,
    est_tokens: int = 256,
    sat_tracker: saturation.SaturationTracker | None = None,
    now: float | None = None,
):
    """-> (ordered authorized endpoints, [(endpoint id, Decision)] refused). Pinned routes get exactly one endpoint, no fallback."""
    sr_urls = (cfg.sr_url, cfg.sr_shadow_url)
    if _is_saturation_route(route, cfg):
        route_name = route.arg or ("free" if route.kind == "free-private" else route.kind)
        fallback_id = "vllm-sr/free" if route_name in ("groq", "free-saturate", "free-code") else f"vllm-sr/{route_name}"
        fallback = reg.get(fallback_id) or _sr_endpoint(reg, fallback_id, route_name)
        limit_rows = _limit_rows(_json(cfg.limits_json), offers_json=cfg.offers_json, now=now)
        ordered_pool = saturation.order_free_cascade(
            list(reg.endpoints.values()),
            route_name=route_name,
            est_tokens=est_tokens,
            tracker=sat_tracker,
            limit_rows=limit_rows,
            cascade_fallback=fallback,
            now=now,
        )
        ok, refused = [], []
        for e in ordered_pool:
            d = security.authorize(e, cls, allow_paid, sr_urls)
            (ok if d.allow else refused).append(e if d.allow else (e.id, d))
        eps = [e for e in ok if burn_state(e, live)["eligible"]]
        for e in ok:
            b = burn_state(e, live)
            if not b["eligible"]:
                refused.append((e.id, security.Decision(False, 429, "no_headroom", b["why"])))
        return eps, refused
    pool, ok, refused = pool_for(route, reg, cls), [], []
    for e in pool:
        d = security.authorize(e, cls, allow_paid, sr_urls)
        (ok if d.allow else refused).append(e if d.allow else (e.id, d))
    ranked = [s for s in rank(ok, live, cfg) if s.burn["eligible"]]
    for s in rank(ok, live, cfg):
        if not s.burn["eligible"]:
            refused.append((s.ep.id, security.Decision(False, 429, "no_headroom", s.burn["why"])))
    eps = [s.ep for s in ranked]
    return (eps[:1] if route.pinned else eps), refused


# --- /v1/lanes planning -------------------------------------------------------------------------------------------
def _alloc(weights, n):
    """Split n into len(weights) integer shares in proportion to weights, each >= 1 (needs n >= len(weights))."""
    total, k = sum(weights), len(weights)
    raw = [1 + (n - k) * w / total for w in weights]
    out = [int(r) for r in raw]
    for i in sorted(range(k), key=lambda i: out[i] - raw[i])[:n - sum(out)]:
        out[i] += 1
    return out


def plan_lanes(reg: Registry, live: Live, cfg: Config, lanes: int, models: int | None = None, family: str | None = None,
               tier: str = "T0", pinned: bool = False, allow_paid: bool = False, sanitized: str | None = None,
               proxy_url: str = "") -> dict:
    """`lanes` parallel workers over the `models` best eligible models: concrete endpoint, headers, est. TTFT and quota headroom."""
    cls = security.classify(tier, "", sanitized)
    warnings: list[str] = []
    if cls.effective == "T4":
        return {"ok": False, "error": security.Decision(False, 403, "secret_refused", "T4 has no lane").error(cls)["error"], "lanes": []}
    sr_urls = (cfg.sr_url, cfg.sr_shadow_url)
    eligible, skipped = [], []
    for e in reg.endpoints.values():
        if e.cascade and pinned:
            continue
        if e.kind == "sr_free" and e.pinned != pinned and not e.cascade:
            continue  # pinned asks for vllm-sr/b/<host>; otherwise vllm-sr/m/<model>
        d = security.authorize(e, cls, allow_paid, sr_urls)
        if not d.allow:
            if e.kind == "paid" or not e.is_free or d.code != "tier_exceeds_lane":
                skipped.append({"endpoint": e.id, "code": d.code, "reason": d.reason})
            continue
        eligible.append(e)
    eligible = [e for e in eligible if not e.cascade]
    scored = [s for s in rank(eligible, live, cfg, family=family) if s.burn["eligible"]]
    for s in rank(eligible, live, cfg):
        if not s.burn["eligible"]:
            skipped.append({"endpoint": s.ep.id, "code": "no_headroom", "reason": s.burn["why"]})
    groups: dict = {}
    for s in scored:
        groups.setdefault((s.ep.kind if s.ep.kind != "sr_free" else "sr", s.ep.family), []).append(s)
    ordered = sorted(groups.values(), key=lambda g: (-(g[0].ep.quality or 0.0) if family else 0.0, g[0].score))
    want = min(models or lanes, lanes, len(ordered))
    if models and want < min(models, lanes):
        warnings.append(f"only {want} eligible models for tier {cls.effective}")
    chosen = ordered[:want]
    if not chosen:
        warnings.append(f"no eligible endpoint for tier {cls.effective} (allow_paid={allow_paid})")
    wt = lambda g: max(g[0].ep.headroom_rpm or 0.0, (g[0].burn["quota_headroom_pct"] or 0.0) / 10.0, 1.0)
    shares = _alloc([wt(g) for g in chosen], lanes) if chosen else []
    out = []
    for g, share in zip(chosen, shares):
        picks = [g[i % len(g)] for i in range(share)] if pinned or len(g) > 1 and g[0].ep.pinned else [g[0]] * share
        for s in picks:
            e = s.ep
            hr = e.headroom_rpm
            out.append({
                "lane": len(out), "endpoint": e.id, "model": e.model, "kind": e.kind, "tier": e.ceiling, "pinned": e.pinned,
                "base_url": proxy_url or e.base_url, "upstream_url": e.base_url, "request_model": e.id,
                "headers": {"X-Privacy-Tier": cls.declared or tier, "X-Allow-Paid": "true" if allow_paid else "false",
                            "X-Functional-SR-Lane": str(len(out)), **({"X-Privacy-Sanitized": sanitized} if cls.sanitized_by else {})},
                "est_ttft_s": e.eff_ttft(), "est_tps": e.eff_tps(), "measured": e.measured,
                "p_accept": e.p_accept, "p_accept_source": e.p_accept_source, "effective_n": e.effective_n,
                "o14": round(s.score, 4), "burn_pace": s.burn["burn_pace"], "band": s.burn["band"],
                "backoff_s": s.burn.get("backoff_s", 0.0),
                **({"reset_credit_mode": s.burn["reset_credit_mode"]} if s.burn.get("reset_credit_mode") else {}),
                **({"codex_tier": s.burn["codex_tier"]} if s.burn.get("codex_tier") else {}),
                **({"allowed_models": s.burn["allowed_models"]} if s.burn.get("allowed_models") is not None else {}),
                "_headroom_rpm": hr, "rpm_budget": None, "quota_headroom_pct": s.burn["quota_headroom_pct"],
                "max_concurrency": e.max_concurrency})
    n_on = {}
    for l in out:
        n_on[l["endpoint"]] = n_on.get(l["endpoint"], 0) + 1
    for l in out:
        hr = l.pop("_headroom_rpm")
        l["rpm_budget"] = None if hr is None else round(hr / n_on[l["endpoint"]], 2)
    if any((l["rpm_budget"] is not None and l["rpm_budget"] < 1) for l in out):
        warnings.append("some lanes get < 1 request/min: fewer lanes or more models, or expect 429 fallovers")
    for l in out:
        if l["kind"] == "local" and sum(1 for x in out if x["endpoint"] == l["endpoint"]) > l["max_concurrency"]:
            warnings.append(f"{l['endpoint']}: more lanes than its concurrency ({l['max_concurrency']}); lanes will queue")
            break
    if live.stale or not live.present:
        warnings.append("live.json " + ("missing" if not live.present else f"stale ({live.age_min:.0f} min)") + ": paid pace assumed caution")
    return {"ok": bool(out), "tier": cls.effective, "family": family, "pinned": pinned, "allow_paid": allow_paid,
            "lanes": out, "total_rpm": round(sum(l["rpm_budget"] or 0.0 for l in out), 2), "skipped": skipped,
            "warnings": warnings, "live": live.public(), "classification": cls.public()}
