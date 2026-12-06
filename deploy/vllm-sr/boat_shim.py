#!/usr/bin/env python3
"""What Boat's srfree lane needs so its hill-climb covers every free provider (default/t_62777d2b). No secrets here.

Boat vendors this directory as scripts/srfree/z0int/ (SOURCE_SHA names the commit). Its cycle.py, srlane.py and
free_router.py have their own PROV / CONC / GAP / inventory tables, so a re-vendor alone adds nothing. This module is
the one place those additions come from; BOAT-SYNC.md + boat-sync.patch show the exact edits that import it.

  python3 boat_shim.py env      # key NAMES a vault/apply.py or sops allow-list must carry (never values)
  python3 boat_shim.py tables   # PROV / CONC / GAP additions for cycle.py as JSON
  python3 boat_shim.py check    # offline self-check of the tables above (exit 1 on a problem)

Provider names match sync_boat_pool.PROVIDERS, so best.json entries "<provider>/<model id>" round-trip.
"""
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "profiles"))
import sr_providers as sp  # noqa: E402

PROVIDERS = tuple(sp.PROVIDERS)  # vercel, nous, mistral, github, cloudflare, opencode
ENV_ALLOW = sp.ENV_ALLOW
CONC = {p: v["conc"] for p, v in sp.PROVIDERS.items()}  # parallel models per provider (cycle.py CONC)
GAP = {p: v["gap"] for p, v in sp.PROVIDERS.items()}  # seconds between calls per provider (cycle.py GAP)


def prov_extra():
    """cycle.PROV additions: base URL -> Boat provider name (Cloudflare keeps its template; sp.resolve_base fills it)."""
    return {v["base"]: p for p, v in sp.PROVIDERS.items()}


def free_router_extra():
    """free_router.PROV additions: Boat provider -> (base URL template, key env)."""
    return {p: (v["base"], v["env"]) for p, v in sp.PROVIDERS.items()}


def inventory(fp, get=None):
    """cycle.inventory() rows for the six providers: {name: {"listed", "free", "models", "price_zero"}}.

    One keyless or keyed GET per provider (sp.catalog_request), strict $0/open-weight filters (sp.free_models). A
    provider whose key/account is missing is skipped silently: Boat runs only what its sops file provides. Credit-bearing
    providers (vercel, nous) also record the in-process $0 proof that eval_free.call and free_pool.call require."""
    get = get or fp._get_json
    inv, now = {}, time.time()
    for prov in PROVIDERS:
        try:
            ids = fp.fetch_free_catalog(prov, get)
        except Exception as e:  # noqa: BLE001
            inv[prov] = {"error": str(e)[:200]}
            continue
        if ids is None:
            continue
        inv[prov] = {"listed": len(ids), "free": len(ids), "models": ids, "price_zero": prov in sp.GUARDED}
        if prov in sp.GUARDED:
            sp.record_proof(prov, ids, now)
    return inv


def catalogs_doc(inv, base=None):
    """catalogs.json content: *base* (cycle.py's existing {"nim": [...]}) plus each provider's free ids and the `_at`
    stamps free_pool.discovered() / sp.free_proven read."""
    out = dict(base or {})
    at = dict(out.get("_at") or {})
    for prov in PROVIDERS:
        if isinstance(inv.get(prov, {}).get("models"), list):
            out[prov], at[prov] = inv[prov]["models"], time.time()
    out["_at"] = at
    return out


def price_zero_models(inv):
    """Boat model ids ("<provider>/<id>") of credit-bearing providers this cycle's catalog listed at $0: copied into
    summary.json so srlane can put price_zero=true on the best.json rows sync_boat_pool.py demands."""
    return sorted(f"{p}/{m}" for p in sp.GUARDED for m in inv.get(p, {}).get("models", []))


def check():
    problems = []
    if set(CONC) != set(GAP) or set(PROVIDERS) != set(CONC):
        problems.append("CONC/GAP/PROVIDERS keys differ")
    if any(g < 1.0 for g in GAP.values()):
        problems.append("a GAP is under the 1 s Mistral spacing")
    for p, v in sp.PROVIDERS.items():
        if sp.GOOGLE.search(p + v["base"] + v["env"]):
            problems.append(f"{p}: Google reference")
    if "cerebras" in json.dumps(prov_extra()).lower():
        problems.append("Cerebras must not be mapped (402)")
    if not {"VERCEL_AI_GW_KEY", "NOUS_API_KEY", "MISTRAL_API_KEY", "GITHUB_MODELS_TOKEN", "CLOUDFLARE_API_TOKEN",
            "CLOUDFLARE_ACCOUNT_ID", "OPENCODE_ZEN_API_KEY"} <= set(ENV_ALLOW):
        problems.append("ENV_ALLOW misses a provider key name")
    return problems


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "tables"
    if cmd == "env":
        print("\n".join(ENV_ALLOW))
    elif cmd == "tables":
        print(json.dumps({"PROV": prov_extra(), "CONC": CONC, "GAP": GAP, "free_router_PROV": free_router_extra()}, indent=1))
    elif cmd == "check":
        bad = check()
        print("\n".join(bad) or "ok")
        sys.exit(1 if bad else 0)
    else:
        sys.exit(__doc__)
