#!/usr/bin/env python3
"""Reconcile Boat's verified sr:free pool (srfree/best.json) with the router's candidate pool. Dry run by default.

  python3 sync_boat_pool.py                                  # plan + diff on stdout, writes nothing
  python3 sync_boat_pool.py --best-json PATH --out DIR       # also writes the candidate artifacts into DIR
  python3 sync_boat_pool.py --apply                          # writes boat_candidates.json + pool.json in THIS directory

Boat (boat-lane srfree cycles) live-evals free models and keeps the best in best.json:
  {"at", "cycle", "size", "pool": ["<provider>/<model id>", ...],
   "rows": {"<provider>/<model id>": {"quality_hard", "reliability", "total_p50", "cycle"}}}
Providers it covers: openrouter, kilo, nvidia (NIM), groq, samba, ovh, llm7, cohere, zai, siliconflow and (t_62777d2b)
vercel, nous, mistral, github, cloudflare, opencode. The router names backends `or-`, `kilo-`, `nim-`, `vercel-`, `nous-`,
`mistral-`, `gh-`, `cf-`, `zen-` + slug. Vercel and Nous rows must carry `price_zero: true` (see BOAT-SYNC.md).

Policy (deterministic: same best.json + same committed files = same plan; nothing here reads the cluster or the network):
- Boat is authoritative for the providers it evaluates. A candidate on one of those providers that is not in Boat's
  pool is dropped (--keep-unverified keeps it; so does being listed in Boat's router_pool.json, which its own router serves). Providers Boat has no keys for (Groq, Cohere, SambaNova, ...) stay.
- Excluded with a reason: dead providers (Cerebras: 402, credit gone), closed/Google models, non-chat models, meta-routers
  (openrouter/free, kilo-auto/free: they pick a model for you, so the Google ban cannot be checked), rows under
  --min-quality / --min-reliability, and anything over the router's 32 modelRefs cap (best Boat score kept first).
- A model the router already knows by (host, model id) keeps its name; the same model on a new host reuses that model's
  slug so vllm-sr/m/<model> groups every host. New names are provider prefix + slug.
- A new backend gets a `boat_verified` pool row (Boat's chat eval, tool support unproven) so render() deploys it;
  free_pool.py reprobe replaces that row with a real tool probe on the next live probe.
- The result is rendered with free_pool.render() into a scratch file and validated: unique names, every decision <= 32
  refs, every ref defined, no Google/Cerebras, every keyed host has a known key env.

Exit: 0 plan valid, 2 validation failed, 1 bad input. Writing the live cluster is not this script's job: after --apply
run `free_pool.py render`, review the diff, and deploy through the `pc` card (README: "Boat pool sync").
"""
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import free_pool as fp  # noqa: E402
import no_google_guard  # noqa: E402

BOAT_STATE = Path(os.environ.get("BOAT_LANE_STATE", "~/.local/state/boat-lane")).expanduser()
DEFAULT_BEST = BOAT_STATE / "srfree/best.json"
DEFAULT_ROUTER_POOL = BOAT_STATE / "scripts/srfree/router_pool.json"

# Boat provider -> (router name prefix, base url, key env or ANON)
PROVIDERS = {
    "openrouter": ("or", fp.OR, "OPENROUTER_API_KEY"),
    "kilo": ("kilo", fp.KILO, fp.ANON),
    "nvidia": ("nim", fp.NIM, "NVIDIA_API_KEY"),
    "groq": ("groq", fp.GROQ, "GROQ_API_KEY"),
    "samba": ("samba", fp.SAMBA, "SAMBANOVA_API_KEY"),
    "ovh": ("ovh", fp.OVH, fp.ANON),
    "llm7": ("llm7", fp.LLM7, "LLM7_API_KEY"),
    "cohere": ("cohere", fp.COHERE, "COHERE_API_KEY"),
    "zai": ("zai", fp.ZAI, "ZAI_API_KEY"),
    "siliconflow": ("sf", fp.SF, "SILICONFLOW_API_KEY"),
    # default/t_62777d2b: every free host Boat can hill-climb; names match sr_providers.PROVIDERS (Boat provider == key).
    **{k: (v["prefix"], v["base"], v["env"]) for k, v in fp.sp.PROVIDERS.items()},
}
DEAD_PROVIDERS = {"cerebras": "Cerebras answered 402 (credit used up); free_pool.CREDIT is empty until a top-up",
                  "gemini": "Google/Gemini is banned from the router (owner rule O19; Gemini only via the agy CLI)",
                  "google": "Google/Gemini is banned from the router (owner rule O19; Gemini only via the agy CLI)"}
# Credit-bearing hosts: Boat must have seen the model zero-priced in that cycle's catalog (row.price_zero), else the
# router could spend the $5 gateway credit / Nous credits on a model that quietly became paid.
NEEDS_ZERO_PROOF = set(fp.sp.GUARDED)
META_ROUTER = re.compile(r"^(openrouter/(free|auto)$|kilo-auto/)")
GENERIC_SLUGS = {"free", "auto"}
DEFAULT_CTX = 131072  # unverified window for a model the router has no card for; a too-long prompt 413s and falls over
MIN_QUALITY, MIN_RELIABILITY = fp.QUALITY_FLOOR, 0.8


class BadInput(Exception):
    pass


def load_best(path):
    """best.json -> {"at", "cycle", "pool": [...], "rows": {...}}; BadInput names what is wrong."""
    try:
        raw = Path(path).read_bytes()
        d = json.loads(raw)
    except OSError as e:
        raise BadInput(f"cannot read {path}: {e.strerror or e}")
    except ValueError as e:
        raise BadInput(f"{path} is not JSON: {e}")
    if not isinstance(d, dict) or not isinstance(d.get("pool"), list) or not d["pool"]:
        raise BadInput(f"{path}: expected an object with a non-empty 'pool' list (Boat srfree best.json)")
    if not all(isinstance(m, str) and "/" in m for m in d["pool"]):
        raise BadInput(f"{path}: every pool entry must be '<provider>/<model id>'")
    rows = d.get("rows") if isinstance(d.get("rows"), dict) else {}
    return {"at": d.get("at"), "cycle": d.get("cycle"), "pool": list(dict.fromkeys(d["pool"])), "rows": rows,
            "sha256": hashlib.sha256(raw).hexdigest()}


def _slug(mid):
    parts = mid.removesuffix(":free").split("/")
    s = parts[-1]
    if s in GENERIC_SLUGS and len(parts) > 1:
        s = f"{parts[-2]}-{s}"
    return re.sub(r"[^a-z0-9.\-]+", "-", s.lower()).strip("-")


def reconcile(best, cands=None, pool=None, *, min_quality=MIN_QUALITY, min_reliability=MIN_RELIABILITY,
              allow_meta=False, keep_unverified=False, default_ctx=DEFAULT_CTX, router_pool=None):
    """The sync plan. *cands* / *pool* default to the committed fp.CANDIDATES and pool.json (never the live re-probe)."""
    cands = list(fp.CANDIDATES if cands is None else cands)
    if pool is None:
        pool = {r["name"]: r for r in json.loads((HERE / "pool.json").read_text())["rows"]}
    by_host = {(c[1], c[3]): c for c in cands}
    by_bare = {}
    for c in cands:
        by_bare.setdefault(c[3].removesuffix(":free"), c)
    taken = {c[0] for c in cands}
    budget = fp.MAX_REFS - len(fp.LOCAL)
    entries, covered = [], set()

    for idx, entry in enumerate(best["pool"]):
        prov, mid = entry.split("/", 1)
        row = best["rows"].get(entry) or {}
        e = {"boat": entry, "provider": prov, "model": mid, "status": "excluded", "reason": None, "name": None,
             "quality_hard": row.get("quality_hard"), "reliability": row.get("reliability"),
             "total_p50": row.get("total_p50"), "ttft_p50": row.get("ttft_p50"), "_idx": idx}
        entries.append(e)
        if prov in DEAD_PROVIDERS:
            e["reason"] = f"dead provider: {DEAD_PROVIDERS[prov]}"
            continue
        if prov not in PROVIDERS:
            e["reason"] = f"unknown provider '{prov}' (no router base URL / key env mapped)"
            continue
        covered.add(prov)
        if fp.CLOSED.search(mid) or no_google_guard.BANNED.search(mid):
            e["reason"] = "closed or Google model (owner rule: own route / banned from the router)"
        elif fp.NOT_CHAT.search(mid):
            e["reason"] = "not a chat model"
        elif META_ROUTER.search(mid) and not allow_meta:
            e["reason"] = "meta-router: it picks the model itself, so the Google/closed-model ban cannot be checked"
        elif not row or row.get("quality_hard") is None or row.get("reliability") is None or row.get("total_p50") is None:
            e["reason"] = "no complete Boat eval row (quality_hard, reliability, total_p50)"
        elif row["quality_hard"] < min_quality:
            e["reason"] = f"quality_hard {row['quality_hard']} < {min_quality}"
        elif row["reliability"] < min_reliability:
            e["reason"] = f"reliability {row['reliability']} < {min_reliability}"
        elif row["total_p50"] > fp.SLOW_S:
            e["reason"] = f"p50 {row['total_p50']}s > {fp.SLOW_S}s (stalls every cascade behind it)"
        elif prov in NEEDS_ZERO_PROOF and row.get("price_zero") is not True:
            e["reason"] = f"no $0 proof: {prov} spends credit, and Boat's row lacks price_zero=true from that cycle's catalog"
        if e["reason"]:
            continue
        pfx, base, env = PROVIDERS[prov]
        hit = by_host.get((base, mid))
        if hit:
            e.update(status="matched", name=hit[0])
            continue
        twin = by_bare.get(mid.removesuffix(":free"))  # same model on another host: share its slug
        slug = fp.model_key(twin[0]) if twin else _slug(mid)
        name, n = f"{pfx}-{slug}", 2
        while name in taken:
            name, n = f"{pfx}-{slug}-{n}", n + 1
        taken.add(name)
        e.update(status="new", name=name, candidate=[name, base, env, mid, twin[4] if twin else default_ctx])

    # Boat rank: best eval first, then reliability, then fastest, then Boat's own order. Over the cap, the tail goes.
    ok = sorted((e for e in entries if e["name"]), key=lambda e: (-e["quality_hard"], -e["reliability"], e["ttft_p50"] if e["ttft_p50"] is not None else e["total_p50"],
                                                          e["total_p50"], e["_idx"]))
    over = ok[budget:]
    for e in over:
        e.update(status="excluded", reason=f"over the router's {fp.MAX_REFS}-modelRefs cap (budget {budget} + local fallback)")
    ok = ok[:budget]
    boat_names = {e["name"] for e in ok}

    # Existing candidates Boat did not pick: stale where Boat covers the provider, kept where it has no keys.
    prov_of_base = {PROVIDERS[p][1]: p for p in PROVIDERS}
    served = {by_host[(PROVIDERS[m.split("/", 1)[0]][1], m.split("/", 1)[1])][0] for m in (router_pool or [])
              if isinstance(m, str) and "/" in m and m.split("/", 1)[0] in PROVIDERS
              and (PROVIDERS[m.split("/", 1)[0]][1], m.split("/", 1)[1]) in by_host}
    dropped, kept = [], []
    for c in cands:
        if c[0] in boat_names or not fp.alive(pool.get(c[0], {})):
            continue
        covered_by_boat = prov_of_base.get(c[1]) in covered
        if c[0] in served:
            kept.append(c[0])  # Boat's own router serves it (router_pool.json) though best.json has no eval row for it
        elif covered_by_boat and not keep_unverified:
            dropped.append({"name": c[0], "reason": "provider is evaluated by Boat and this model is not in its verified pool"})
        elif len(boat_names) + len(kept) < budget:
            kept.append(c[0])
        else:
            dropped.append({"name": c[0], "reason": f"over the router's {fp.MAX_REFS}-modelRefs cap"})

    extra = [e["candidate"] for e in sorted((e for e in ok if e["status"] == "new"), key=lambda e: e["name"])]
    rows = {}
    for e in ok:
        prev = pool.get(e["name"], {})
        evidence = {"cycle": best["cycle"], "at": best["at"], "boat_model": e["boat"], "quality_hard": e["quality_hard"],
                    "reliability": e["reliability"], "total_p50": e["total_p50"]}
        if e["provider"] in NEEDS_ZERO_PROOF:
            evidence["price_zero"] = True
        if fp.alive(prev) and not prev.get("boat_verified"):
            rows[e["name"]] = {**prev, "boat": evidence}  # a real tool probe is stronger evidence: keep it
        else:
            rows[e["name"]] = {"name": e["name"], "tool_status": "boat-verified", "tool_call": False, "tool_s": e["total_p50"],
                               "boat_verified": True, "boat": evidence}
    for e in entries:
        if e["status"] == "excluded":
            e.pop("candidate", None)
    drop_names = sorted(d["name"] for d in dropped) + sorted(e["name"] for e in over if e["name"])

    rp = None
    if router_pool is not None:
        rp = {"only_in_router_pool": sorted(set(router_pool) - set(best["pool"])),
              "only_in_best": sorted(set(best["pool"]) - set(router_pool))}
    for e in entries:
        e.pop("_idx")
        if e.get("ttft_p50") is None:
            e.pop("ttft_p50", None)
        if e["name"] and e["status"] != "excluded":
            b = fp.bucket(e["name"])
            e["bucket"], e["rpm_cap"] = b, fp.limits(b).get("req", {}).get(fp.MIN)
            e["keyless"] = PROVIDERS[e["provider"]][2] is None
    return {"schema": "z0int.boat_sync.v1",
            "source": {"cycle": best["cycle"], "at": best["at"], "best_json_sha256": best["sha256"], "pool_size": len(best["pool"])},
            "policy": {"min_quality": min_quality, "min_reliability": min_reliability, "allow_meta": allow_meta,
                       "keep_unverified": keep_unverified, "max_refs": fp.MAX_REFS, "boat_budget": budget},
            "summary": {"boat_pool": len(best["pool"]), "matched": sum(e["status"] == "matched" for e in entries),
                        "new": sum(e["status"] == "new" for e in entries), "excluded": sum(e["status"] == "excluded" for e in entries),
                        "kept_existing": len(kept), "dropped_existing": len(dropped)},
            "entries": entries, "kept_existing": kept, "dropped_existing": dropped, "router_pool_check": rp,
            "boat_candidates": {"extra": extra, "exclude": sorted(set(drop_names))}, "pool_rows": rows}


def apply_to_pool(plan, pool_doc):
    """The committed pool.json document with the plan's rows merged in (a row per name; order stable)."""
    rows = {r["name"]: r for r in pool_doc["rows"]}
    rows.update(plan["pool_rows"])
    order = [r["name"] for r in pool_doc["rows"]] + sorted(n for n in plan["pool_rows"] if n not in {r["name"] for r in pool_doc["rows"]})
    return {**pool_doc, "rows": [rows[n] for n in order]}


def validate_config(cfg, text, max_refs=fp.MAX_REFS, known_envs=None, proof=None):
    """Problems in a rendered router config (empty = valid). *proof(provider, model)*: $0 proof for credit-bearing hosts."""
    bad = []
    models = cfg["providers"]["models"]
    names = [m["name"] for m in models]
    if len(set(names)) != len(names):
        bad.append("duplicate provider model names")
    envs = known_envs if known_envs is not None else ({c[2] for c in fp.CANDIDATES if c[2]} | {"FREE_ANON_API_KEY"}
                                                      | {c[2] for c in fp.CREDIT} | {v[2] for v in PROVIDERS.values() if v[2]})
    proof = proof or (lambda prov, mid: fp.sp.free_proven(prov, mid, fp.CATALOGS))
    for m in models:
        for b in m["backend_refs"]:
            prov = fp.sp.provider_of_base(b["base_url"])
            if prov in fp.sp.GUARDED and not proof(prov, m["provider_model_id"]):
                bad.append(f"{m['name']}: {prov} backend without a $0 proof")
            if "{CLOUDFLARE_ACCOUNT_ID}" in b["base_url"]:
                bad.append(f"{m['name']}: unresolved Cloudflare account id in base_url")
            if b.get("api_key_env") not in envs:
                bad.append(f"{m['name']}: unknown key env {b.get('api_key_env')}")
            if "cerebras" in b["base_url"] and not any(c[0] == m["name"] for c in fp.CREDIT):
                bad.append(f"{m['name']}: Cerebras backend in the pool")
    decisions = list(cfg["routing"]["decisions"]) + [d for r in cfg["recipes"] for d in r["routing"]["decisions"]]
    for d in decisions:
        if len(d["modelRefs"]) > max_refs:
            bad.append(f"decision {d['name']}: {len(d['modelRefs'])} modelRefs > {max_refs}")
        undefined = [r["model"] for r in d["modelRefs"] if r["model"] not in names]
        if undefined:
            bad.append(f"decision {d['name']}: undefined refs {undefined}")
    for n, line in enumerate(text.splitlines(), 1):
        if no_google_guard.BANNED.search(line) and not no_google_guard.ALLOWED_LINE.search(line):
            bad.append(f"line {n}: Google/Gemini reference")
    return bad


def zero_proof(plan):
    """proof(provider, model) trusting exactly the credit-bearing models Boat's rows marked price_zero, plus any fresh
    catalog read on this machine."""
    boat = {(PROVIDERS[e["provider"]][1], e["model"]) for e in plan["entries"]
            if e["status"] != "excluded" and e["provider"] in NEEDS_ZERO_PROOF}
    return lambda prov, mid: (fp.sp.PROVIDERS[prov]["base"], mid) in boat or fp.sp.free_proven(prov, mid, fp.CATALOGS)


def render_candidate(plan, out_dir):
    """Render the router config the plan would produce into *out_dir*; returns (cfg, text, ref counts)."""
    import io
    import contextlib
    import yaml
    pool_doc = apply_to_pool(plan, json.loads((HERE / "pool.json").read_text()))
    pool = {r["name"]: r for r in pool_doc["rows"]}
    cands = fp.CANDIDATES + [tuple(c) for c in plan["boat_candidates"]["extra"]]
    out = Path(out_dir) / "config.yaml"
    with contextlib.redirect_stdout(io.StringIO()):
        fp.render(exclude=plan["boat_candidates"]["exclude"], out=out, pool=pool, cands=cands, proof=zero_proof(plan))
    text = out.read_text()
    return yaml.safe_load(text), text, pool_doc


def diff(cfg_new, cfg_old):
    new = [m["name"] for m in cfg_new["providers"]["models"]]
    old = [m["name"] for m in cfg_old["providers"]["models"]]
    return {"added": [n for n in new if n not in old], "removed": [n for n in old if n not in new],
            "kept": [n for n in new if n in old], "count_old": len(old), "count_new": len(new)}


def run(args):
    best = load_best(args.best_json)
    rp = None
    rp_path = Path(args.router_pool or DEFAULT_ROUTER_POOL)
    if rp_path.is_file():
        try:
            rp = json.loads(rp_path.read_text()).get("pool")
        except ValueError:
            rp = None
    plan = reconcile(best, min_quality=args.min_quality, min_reliability=args.min_reliability, allow_meta=args.allow_meta,
                     keep_unverified=args.keep_unverified, router_pool=rp)
    scratch = None if args.out else tempfile.TemporaryDirectory(prefix="boat-sync-")
    out_dir = Path(args.out or scratch.name)
    out_dir.mkdir(parents=True, exist_ok=True)
    import yaml
    cfg, text, pool_doc = render_candidate(plan, out_dir)
    plan["validation"] = validate_config(cfg, text, proof=zero_proof(plan))
    plan["config_diff"] = diff(cfg, yaml.safe_load((HERE / "config.yaml").read_text()))
    plan["cascade_refs"] = {d["name"]: len(d["modelRefs"]) for d in cfg["routing"]["decisions"]}
    plan["pool_rows"] = {k: plan["pool_rows"][k] for k in sorted(plan["pool_rows"])}
    (out_dir / "boat-sync-plan.json").write_text(json.dumps(plan, indent=1, sort_keys=True) + "\n")
    (out_dir / "boat_candidates.json").write_text(json.dumps(plan["boat_candidates"], indent=1, sort_keys=True) + "\n")
    (out_dir / "pool.json").write_text(json.dumps(pool_doc, indent=1) + "\n")
    s = plan["summary"]
    print(f"boat {plan['source']['cycle']} ({plan['source']['at']}): {s['boat_pool']} in pool -> {s['matched']} matched, "
          f"{s['new']} new, {s['excluded']} excluded; existing kept {s['kept_existing']}, dropped {s['dropped_existing']}")
    for e in plan["entries"]:
        tag = e["status"].upper().ljust(8)
        print(f"  {tag} {e['boat']:<62} {e['name'] or '-':<40} {e['reason'] or ''}")
    for d in plan["dropped_existing"]:
        print(f"  DROP     {d['name']:<62} {'':<40} {d['reason']}")
    cd = plan["config_diff"]
    print(f"config: {cd['count_old']} -> {cd['count_new']} backends; +{len(cd['added'])} {cd['added']} -{len(cd['removed'])} {cd['removed']}")
    print(f"decision refs: {plan['cascade_refs']} (cap {fp.MAX_REFS})")
    if plan["router_pool_check"]:
        print("router_pool.json vs best.json:", json.dumps(plan["router_pool_check"]))
    if plan["validation"]:
        print("VALIDATION FAILED:\n  " + "\n  ".join(plan["validation"]), file=sys.stderr)
        return 2
    print("validation: ok")
    if args.apply:
        (HERE / "boat_candidates.json").write_text((out_dir / "boat_candidates.json").read_text())
        (HERE / "pool.json").write_text((out_dir / "pool.json").read_text())
        print(f"applied: wrote {HERE / 'boat_candidates.json'} and {HERE / 'pool.json'} (repo files only; the cluster is untouched)."
              " Next: python3 free_pool.py render && review `git diff config.yaml`, then deploy via the pc card.")
    elif args.out:
        print(f"artifacts in {out_dir}: boat-sync-plan.json boat_candidates.json pool.json config.yaml")
    else:
        print("dry run: nothing written (use --out DIR for artifacts, --apply to update this directory)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--best-json", default=str(DEFAULT_BEST), help="Boat srfree best.json (default: %(default)s)")
    ap.add_argument("--router-pool", help="Boat router_pool.json, cross-checked against best.json only")
    ap.add_argument("--out", help="write boat-sync-plan.json, boat_candidates.json, pool.json, config.yaml here")
    ap.add_argument("--apply", action="store_true", help="write boat_candidates.json and pool.json next to this script")
    ap.add_argument("--min-quality", type=float, default=MIN_QUALITY)
    ap.add_argument("--min-reliability", type=float, default=MIN_RELIABILITY)
    ap.add_argument("--allow-meta", action="store_true", help="admit meta-routers (openrouter/free, kilo-auto/free)")
    ap.add_argument("--keep-unverified", action="store_true", help="keep existing candidates on Boat-covered providers that Boat did not verify")
    args = ap.parse_args(argv)
    try:
        return run(args)
    except BadInput as e:
        print(f"sync_boat_pool: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
