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

from . import security
from .config import Config
from .registry import Endpoint, Registry

UNKNOWN_PACE = 1.5      # paid seat with no fresh meter: assume ahead of pace (caution), never "free to burn"
WEEKLY_GUARD = 95.0     # % weekly used at/above which a paid seat is not offered (routing.json overrides)
HARD_BANDS = ("hard-throttle",)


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
    """{burn_pace, pace_known, eligible, why, quota_headroom_pct, band} for one endpoint."""
    if ep.kind == "paid":
        lane = live.lanes.get(ep.lane or "")
        if not live.present or live.stale or not isinstance(lane, dict):
            return {"burn_pace": UNKNOWN_PACE, "pace_known": False, "eligible": True, "band": "unknown",
                    "quota_headroom_pct": None,
                    "why": "live.json " + ("missing" if not live.present else "stale" if live.stale else f"has no lane {ep.lane!r}") + ": assuming caution pace"}
        used = lane.get("weekly_used_pct")
        pace = lane.get("pace_ratio")
        pace = UNKNOWN_PACE if not isinstance(pace, (int, float)) else max(0.0, float(pace))
        band = lane.get("band", "unknown")
        room = None if not isinstance(used, (int, float)) else round(max(0.0, 100.0 - float(used)), 1)
        why = ""
        ok = True
        if band in HARD_BANDS or lane.get("max_workflow_agents") == 0:
            ok, why = False, f"band {band}: lane is throttled to 0 agents"
        elif isinstance(used, (int, float)) and used >= live.weekly_guard:
            ok, why = False, f"weekly {used}% >= guard {live.weekly_guard:g}%"
        return {"burn_pace": pace, "pace_known": isinstance(lane.get("pace_ratio"), (int, float)), "eligible": ok, "band": band,
                "quota_headroom_pct": room, "why": why}
    # free and local: pressure falls as rpm headroom grows; unknown headroom = no pressure signal
    if ep.blocked or ep.headroom_rpm == 0:
        return {"burn_pace": 1.0, "pace_known": True, "eligible": False, "band": "blocked", "quota_headroom_pct": 0.0,
                "why": ep.blocked or "no rpm headroom"}
    pace = 0.0 if ep.headroom_rpm is None else round(1.0 / (1.0 + ep.headroom_rpm), 4)
    return {"burn_pace": pace, "pace_known": ep.headroom_rpm is not None, "eligible": True, "band": "free", "quota_headroom_pct": None, "why": ""}


@dataclass
class Scored:
    ep: Endpoint
    score: float
    burn: dict

    def public(self) -> dict:
        return {"endpoint": self.ep.id, "o14": None if math.isinf(self.score) else round(self.score, 4),
                "burn_pace": self.burn["burn_pace"], "band": self.burn["band"], "eligible": self.burn["eligible"], "why": self.burn["why"]}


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
    if k == "private":
        return reg.of_kind("paid")
    if k in ("free-private", "free", "turbo"):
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


def select_candidates(route: security.Route, cls: security.Classification, allow_paid: bool, reg: Registry, live: Live, cfg: Config):
    """-> (ordered authorized endpoints, [(endpoint id, Decision)] refused). Pinned routes get exactly one endpoint, no fallback."""
    sr_urls = (cfg.sr_url, cfg.sr_shadow_url)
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
