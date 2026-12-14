"""sr: Hermes plugin for the free semantic router (vllm-sr, sr:free).

reuse-checked: wraps deploy/vllm-sr (free_pool.py CANDIDATES/inventory/lanes, bench_fanout.py) and Hermes'
own credential paths (hermes_cli.config.save_env_value_secure, secret_prompt.masked_secret_prompt, the
`secrets.bitwarden` config of `hermes secrets bitwarden`). No second provider list, router or vault.

  hermes sr status                       router health, endpoints, pool size, which provider keys are set
  hermes sr providers                    every free provider: key set?, free guard, backend count
  hermes sr onboard --tier T --store S   key checklist for a tier; on a TTY, masked prompt per missing key
  hermes sr bench [N C] [--model M]      fanout throughput bench through the router (default turbo)
  hermes sr lanes X [--models Y]         free_pool.py lane plan
  /sr [status|tiers|providers]          same facts in chat (never values)

Tiers are cumulative and derived from free_pool.CANDIDATES, so a new provider lands in `all` without an edit
here (the test fails until it is given a signup URL). Values are never printed, logged or returned.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SR_DIR = HERE.parent  # deploy/vllm-sr (the plugin dir is symlinked into a profile's plugins/)
# Router URL: VLLM_SR_BASE (this plugin's own name), else VLLM_SR_URL / ROUTER_BASE, else the mbp live NodePort.
# groot (100.113.138.100) no longer answers. Normalized to end in /v1.
def _base() -> str:
    raw = os.environ.get("VLLM_SR_BASE") or os.environ.get("VLLM_SR_URL") or os.environ.get("ROUTER_BASE") or "http://100.78.215.21:30899"
    raw = raw.strip().rstrip("/")
    for tail in ("/chat/completions", "/v1"):
        raw = raw[: -len(tail)] if raw.endswith(tail) else raw
    return (raw if "://" in raw else "http://" + raw).rstrip("/") + "/v1"


BASE = _base()

# env -> (provider, where to get a free key). Tier = the first tier that lists it.
PROVIDERS = {
    "OPENROUTER_API_KEY": ("OpenRouter (:free models)", "https://openrouter.ai/settings/keys"),
    "GROQ_API_KEY": ("Groq", "https://console.groq.com/keys"),
    "NVIDIA_API_KEY": ("NVIDIA NIM", "https://build.nvidia.com/settings/api-keys"),
    "COHERE_API_KEY": ("Cohere (trial key)", "https://dashboard.cohere.com/api-keys"),
    "ZAI_API_KEY": ("Z.ai", "https://z.ai/manage-apikey/apikey-list"),
    "SAMBANOVA_API_KEY": ("SambaNova", "https://cloud.sambanova.ai/apis"),
    "SILICONFLOW_API_KEY": ("SiliconFlow", "https://cloud.siliconflow.com/account/ak"),
    "LLM7_API_KEY": ("LLM7 (free key; anonymous calls get 401 since 12-01)", "https://token.llm7.io"),
    # default/t_62777d2b: catalog-discovered providers (strict free filters in profiles/sr_providers.py)
    "VERCEL_AI_GW_KEY": ("Vercel AI Gateway ($0 models only)", "https://vercel.com/~/ai-gateway/api-keys"),
    "NOUS_API_KEY": ("Nous Portal (free-plan $0 models only)", "https://portal.nousresearch.com/api-keys"),
    "MISTRAL_API_KEY": ("Mistral Experiment (open-weight)", "https://console.mistral.ai/api-keys"),
    "GITHUB_MODELS_TOKEN": ("GitHub Models (open-weight)", "https://github.com/settings/personal-access-tokens"),
    "CLOUDFLARE_API_TOKEN": ("Cloudflare Workers AI (Free plan)", "https://dash.cloudflare.com/profile/api-tokens"),
    "CLOUDFLARE_ACCOUNT_ID": ("Cloudflare account id (not secret; builds the Workers AI URL)", "https://dash.cloudflare.com/"),
    "OPENCODE_ZEN_API_KEY": ("OpenCode Zen (*-free models)", "https://opencode.ai/auth"),
}
# What each added provider can and cannot do for you; shown by `hermes sr providers` and the onboarding table.
NOTES = {
    "VERCEL_AI_GW_KEY": "also read from AI_GATEWAY_API_KEY; only zero-priced catalog rows are ever called, so the $5 credit stays untouched",
    "NOUS_API_KEY": "optional: a signed-in Hermes `nous` login (~/.hermes/auth.json) serves local probes for ~30 min; the router needs this long-lived key",
    "MISTRAL_API_KEY": "Experiment plan may train on your prompts: public data only",
    "GITHUB_MODELS_TOKEN": "needs the `models:read` permission; free tier is ~50-150 requests/day and 8k-token prompts",
    "CLOUDFLARE_API_TOKEN": "keep the account on the Free plan (10,000 neurons/day): a Workers Paid plan bills the overage",
    "CLOUDFLARE_ACCOUNT_ID": "set together with CLOUDFLARE_API_TOKEN",
    "OPENCODE_ZEN_API_KEY": "Zen keys expire: the vault key answered 401 api_key_expired on 2026-12-06",
}
MINIMAL = ["OPENROUTER_API_KEY", "GROQ_API_KEY"]
POWERUSER = MINIMAL + ["NVIDIA_API_KEY", "COHERE_API_KEY", "ZAI_API_KEY"]
STORES = ("hermes", "bws")


def free_pool():
    sys.path.insert(0, str(SR_DIR))
    try:
        import free_pool as fp  # noqa: PLC0415 (module-level side effects are behind __main__)
    finally:
        sys.path.remove(str(SR_DIR))
    return fp


def tiers(fp=None) -> dict[str, list[str]]:
    fp = fp or free_pool()
    envs = fp.provider_envs()
    return {"minimal": MINIMAL, "poweruser": POWERUSER, "all": POWERUSER + [e for e in envs if e not in POWERUSER]}


def backends_per_key(fp=None) -> dict[str, int]:
    """Router backends each key unlocks: the committed CANDIDATES plus what the last catalog refresh discovered."""
    out: dict[str, int] = {}
    fp = fp or free_pool()
    for c in fp.CANDIDATES + fp.discovered():
        out[c[2] or "keyless"] = out.get(c[2] or "keyless", 0) + 1
    return out


def _bws_cfg(project: str | None) -> tuple[str, str]:
    cfg = {}
    try:
        from hermes_cli.config import load_config  # noqa: PLC0415
        cfg = ((load_config() or {}).get("secrets") or {}).get("bitwarden") or {}
    except Exception:
        pass
    return (project or str(cfg.get("project_id") or "") or os.environ.get("BWS_PROJECT_ID", ""),
            str(cfg.get("access_token_env") or "BWS_ACCESS_TOKEN"))


def _bws_env() -> dict:
    """bws needs BWS_ACCESS_TOKEN; Hermes may have it in the process env or in the profile .env."""
    _, tok = _bws_cfg(None)
    val = os.environ.get(tok)
    if not val:
        try:
            from hermes_cli.config import get_env_value  # noqa: PLC0415
            val = get_env_value(tok)
        except Exception:
            val = None
    return {**os.environ, "BWS_ACCESS_TOKEN": val} if val else {}


def _bws(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["bws", *args, "-o", "json"], capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL, env=_bws_env() or None)


def present(keys: list[str], store: str, project: str | None = None) -> dict[str, bool]:
    """Which keys the store already holds (names only)."""
    if store == "bws":
        proj, tok = _bws_cfg(project)
        if not proj:
            raise SystemExit("bws: needs a project id (--bws-project, secrets.bitwarden.project_id from "
                             "`hermes secrets bitwarden setup`, or BWS_PROJECT_ID)")
        if not _bws_env():
            raise SystemExit(f"bws: {tok} is not in the environment or the profile .env "
                             "(run `hermes secrets bitwarden setup`, or export it for this call)")
        r = _bws(["secret", "list", proj])
        if r.returncode:
            raise SystemExit(f"bws secret list failed: {r.stderr.strip()[:200]}")
        have = {s.get("key") for s in json.loads(r.stdout or "[]")}
        return {k: k in have for k in keys}
    try:
        from hermes_cli.config import get_env_value  # noqa: PLC0415
    except Exception:
        get_env_value = os.environ.get
    return {k: bool(get_env_value(k)) for k in keys}


def store_key(key: str, value: str, store: str, project: str | None = None) -> str:
    if store == "hermes":
        from hermes_cli.config import save_env_value_secure  # noqa: PLC0415
        save_env_value_secure(key, value)
        return "saved to the profile .env"
    proj, _ = _bws_cfg(project)
    r = _bws(["secret", "list", proj])
    sid = next((s["id"] for s in json.loads(r.stdout or "[]") if s.get("key") == key), None)
    # bws takes the value as an argument (no stdin mode); it is visible in /proc for the call's lifetime.
    r = _bws(["secret", "edit", sid, "--value", value] if sid else ["secret", "create", key, value, proj])
    if r.returncode:
        raise SystemExit(f"bws failed for {key}: {r.stderr.strip()[:200]}")
    return f"{'updated' if sid else 'created'} in bws project {proj[:8]}…"


def onboard(tier: str, store: str, project: str | None = None, prompt=None, check_only: bool = False) -> list[dict]:
    fp = free_pool()
    keys, per = tiers(fp)[tier], backends_per_key(fp)
    have = present(keys, store, project)
    interactive = not check_only and sys.stdin.isatty() if prompt is None else not check_only
    if prompt is None:
        from hermes_cli.secret_prompt import masked_secret_prompt as prompt  # noqa: PLC0415
    rows = []
    for k in keys:
        name, url = PROVIDERS[k]
        row = {"key": k, "provider": name, "signup": url, "backends": per.get(k, 0), "status": "set" if have[k] else "missing"}
        if k in NOTES:
            row["note"] = NOTES[k]
        if not have[k] and interactive:
            v = (prompt(f"{name} key ({url}), Enter to skip: ") or "").strip()
            row["status"] = store_key(k, v, store, project) if v else "skipped"
            del v
        rows.append(row)
    rows.append({"key": "(none)", "provider": "keyless: Kilo, OVH", "signup": "-", "backends": per.get("keyless", 0),
                 "status": "always on; may log prompts, so public data only"})
    return rows


def status() -> dict:
    out: dict = {"base_url": BASE}
    try:
        with urllib.request.urlopen(BASE + "/models", timeout=10) as r:
            ids = [m["id"] for m in json.load(r).get("data", [])]
        out.update(up=True, models=len(ids), turbo="vllm-sr/turbo" in ids,
                   entrypoints=[i for i in ids if not i.startswith(("vllm-sr/m/", "vllm-sr/b/"))])
    except Exception as e:  # router down or unreachable: say so, never guess
        out.update(up=False, error=f"{type(e).__name__}: {e}"[:200])
    pace = Path.home() / ".z0int/state/posture/free-pace.json"
    if pace.exists():
        p = json.loads(pace.read_text())
        out.update(pool_alive=len(p.get("pool", [])), excluded=len(p.get("excluded", [])))
    keys = tiers()["all"]
    out["keys_set"] = {k: v for k, v in present(keys, "hermes").items()}
    out["nous_oauth"] = free_pool().sp.nous_oauth_state()[0]  # valid | expired | absent (state only, never the token)
    return out


def providers() -> list[dict]:
    """Every free provider the pool can use, for `hermes sr providers`: env, whether it is set (names only), how it is
    kept free, and how many backends it has. Google/Gemini and Cerebras are listed as refused, not as options."""
    fp = free_pool()
    per = backends_per_key(fp)
    sp = fp.sp
    have = present(sorted({k for k in PROVIDERS}), "hermes")
    rows = []
    for env, (name, url) in PROVIDERS.items():
        prov = next((p for p, v in sp.PROVIDERS.items() if v["env"] == env), None)
        rows.append({"provider": name, "key": env, "set": have.get(env, False), "backends": per.get(env, 0),
                     "guard": "$0 proof required before any call" if prov in sp.GUARDED else
                              ("catalog filter" if prov else "pool candidate"), "signup": url, "note": NOTES.get(env, "")})
    rows.append({"provider": "keyless: Kilo, OVH", "key": "(none)", "set": True, "backends": per.get("keyless", 0),
                 "guard": "public data only", "signup": "-", "note": ""})
    rows += [{"provider": "Google/Gemini", "key": "-", "set": False, "backends": 0, "guard": "REFUSED (owner rule O19)", "signup": "-", "note": ""},
             {"provider": "Cerebras", "key": "-", "set": False, "backends": 0, "guard": "REFUSED (402 until funded)", "signup": "-", "note": ""}]
    return rows


BENCH_RESULTS = Path("/mnt/zer0models/workspace/zer0/data/operations/bench-round1-20261105/results.jsonl")
LEDGER = SR_DIR / "profiles/capability.jsonl"  # read by free_pool.capability() (#339)


def graded(r: dict) -> bool:
    """A trial says something about the model: it ran and was graded. A timeout counts (the model ran out of
    time); infra failures, lane skips and a verifier that produced no reward do not."""
    e = str(r.get("error_class") or "")
    return not (e.startswith(("infra:", "skipped:")) or e == "verifier_no_reward" or r.get("reward") is None)


def ledger_rows(results: list[dict]) -> list[dict]:
    """bench-r1 trial rows -> one capability row per (free model, suite): pass rate over scored trials.

    Infra failures, smoke runs and unclean trials are not evidence about the model, so they never count."""
    agg: dict[tuple, list] = {}
    for r in results:
        if not str(r.get("combo", "")).startswith("free/") or not graded(r) or r.get("smoke") \
                or r.get("clean") is False:
            continue
        k = (str(r["model"]).split("/")[-1].removesuffix(":free"), r.get("suite") or "bench")
        a = agg.setdefault(k, [0, 0, ""])
        a[0] += 1 if (r.get("reward") or 0) >= 1 or r.get("passed") else 0
        a[1] += 1
        a[2] = max(a[2], str(r.get("finished_at", ""))[:10])
    return [{"model": m, "source": s, "score0to1": round(p / n, 4), "n": n, "date": d}
            for (m, s), (p, n, d) in sorted(agg.items())]


def scores(src: Path = BENCH_RESULTS, write: bool = False) -> dict:
    rows = [json.loads(l) for l in src.read_text().splitlines() if l.strip()] if src.exists() else []
    out = ledger_rows(rows)
    infra = sum(1 for r in rows if str(r.get("combo", "")).startswith("free/") and r.get("error_class"))
    if write and out:
        LEDGER.parent.mkdir(parents=True, exist_ok=True)
        LEDGER.write_text("".join(json.dumps(r) + "\n" for r in out))
    return {"source": str(src), "trials": len(rows), "free_infra_failures": infra, "rows": out,
            "written": str(LEDGER) if write and out else None}


def _table(rows: list[dict]) -> str:
    return "\n".join(f"{r['status']:<34} {r['key']:<20} {r['backends']:>3} backends  {r['provider']}  {r['signup']}" for r in rows)


def setup_parser(p):
    sub = p.add_subparsers(dest="sr_cmd")
    sub.add_parser("status", help="router health, endpoints, pool, keys present")
    sub.add_parser("providers", help="every free provider: key, free guard, backend count")
    o = sub.add_parser("onboard", help="store free-provider keys for a tier")
    o.add_argument("--tier", choices=("minimal", "poweruser", "all"), default="minimal")
    o.add_argument("--store", choices=STORES, default="hermes")
    o.add_argument("--bws-project", default=None)
    o.add_argument("--check", action="store_true", help="checklist only, no prompts")
    b = sub.add_parser("bench", help="fanout throughput bench through the router")
    b.add_argument("n", nargs="?", type=int, default=60)
    b.add_argument("c", nargs="?", type=int, default=20)
    b.add_argument("--out", default=None)
    s = sub.add_parser("scores", help="bench-r1 results -> capability.jsonl rows (free models; infra excluded)")
    s.add_argument("--from", dest="src", default=str(BENCH_RESULTS))
    s.add_argument("--write", action="store_true", help=f"write {LEDGER.name} for the ranker")
    lp = sub.add_parser("lanes", help="free_pool.py lanes plan")
    lp.add_argument("rest", nargs="*")


def run(args) -> int:
    cmd = getattr(args, "sr_cmd", None) or "status"
    if cmd == "status":
        print(json.dumps(status(), indent=1))
    elif cmd == "providers":
        print(json.dumps(providers(), indent=1))
    elif cmd == "onboard":
        print(_table(onboard(args.tier, args.store, args.bws_project, check_only=args.check)))
    elif cmd == "bench":
        env = {**os.environ, "VSR_URL": BASE}
        return subprocess.call([sys.executable, str(SR_DIR / "bench_fanout.py"), str(args.n), str(args.c),
                                *([args.out] if args.out else [])], env=env)
    elif cmd == "scores":
        print(json.dumps(scores(Path(args.src), args.write), indent=1))
    elif cmd == "lanes":
        return subprocess.call([sys.executable, str(SR_DIR / "free_pool.py"), "lanes", *args.rest])
    return 0


def slash(raw_args: str = "", invocation=None) -> str:
    a = raw_args.strip().lower()
    if a == "tiers":
        per = backends_per_key()
        return json.dumps({t: {k: per.get(k, 0) for k in ks} for t, ks in tiers().items()}, indent=1)
    if a == "providers":
        return json.dumps([{k: r[k] for k in ("provider", "key", "set", "backends", "guard")} for r in providers()], indent=1)
    if a not in ("", "status"):
        return "Usage: /sr [status|tiers|providers]   (onboarding asks for keys, so it runs in a terminal: hermes sr onboard)"
    return json.dumps(status(), indent=1)


def _turbo_cli_module():
    src_dir = str(HERE.parents[2] / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    from z0int.turbo import cli as turbo_cli  # noqa: PLC0415
    return turbo_cli


def setup_turbo_parser(p):
    # Mirror key z0int.turbo flags directly on the subparser so `hermes turbo --gcp --lanes 16 "..."` works without `--`.
    p.add_argument("--mode", default=None)
    p.add_argument("--lanes", "-k", type=int, default=None)
    p.add_argument("--budget", "-t", type=float, default=None)
    p.add_argument("--max-tokens", type=int, default=None)
    p.add_argument("--think-budget", type=int, default=None)
    p.add_argument("--backend", default=None)
    p.add_argument("--gcp", action="store_true")
    p.add_argument("--accel", default=None)
    p.add_argument("--idle-min", type=int, default=None)
    p.add_argument("--max-min", type=int, default=None)
    p.add_argument("--wait-s", type=int, default=None)
    p.add_argument("--yes", action="store_true")
    p.add_argument("--all", action="store_true")
    p.add_argument("--endpoint", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--model-path", default=None)
    p.add_argument("--lora", default=None)
    p.add_argument("--file", "-f", dest="files", action="append", default=[])
    p.add_argument("--dir", dest="directory", default=None)
    p.add_argument("--recall", action="store_true")
    p.add_argument("--check-cmd", default=None)
    p.add_argument("--tier", dest="privacy_tier", default=None)
    p.add_argument("--allow-t0-groq", action="store_true")
    p.add_argument("--ignore-memguard", action="store_true")
    p.add_argument("--no-synth", action="store_true")
    p.add_argument("--no-ledger", action="store_true")
    p.add_argument("--sync-gdrive", default=None)
    p.add_argument("--show-script", action="store_true")
    p.add_argument("--json", dest="as_json", action="store_true")
    p.add_argument("turbo_args", nargs="*",
                   help="Prompt, `status`, `gcp ...`, or `mirrors` passed to z0int.turbo (no semantic router)")


def _reconstruct_turbo_argv(args) -> list[str]:
    rest = list(getattr(args, "turbo_args", None) or [])
    if rest and rest[0] == "--":
        rest = rest[1:]
    flags: list[str] = []
    for attr, flag in (
        ("mode", "--mode"), ("lanes", "--lanes"), ("budget", "--budget"),
        ("max_tokens", "--max-tokens"), ("think_budget", "--think-budget"),
        ("backend", "--backend"), ("accel", "--accel"), ("idle_min", "--idle-min"),
        ("max_min", "--max-min"), ("wait_s", "--wait-s"), ("endpoint", "--endpoint"),
        ("model", "--model"), ("model_path", "--model-path"), ("lora", "--lora"),
        ("directory", "--dir"), ("check_cmd", "--check-cmd"),
        ("privacy_tier", "--tier"), ("sync_gdrive", "--sync-gdrive"),
    ):
        val = getattr(args, attr, None)
        if val is not None:
            flags.extend([flag, str(val)])
    for fp in (getattr(args, "files", None) or ()):
        flags.extend(["--file", str(fp)])
    for attr, flag in (
        ("gcp", "--gcp"), ("yes", "--yes"), ("all", "--all"), ("recall", "--recall"),
        ("allow_t0_groq", "--allow-t0-groq"), ("ignore_memguard", "--ignore-memguard"),
        ("no_synth", "--no-synth"), ("no_ledger", "--no-ledger"),
        ("show_script", "--show-script"), ("as_json", "--json"),
    ):
        if getattr(args, attr, False):
            flags.append(flag)
    # Keep subcommands (`gcp ...`, `mirrors`) first so subcommand parsers see their own flags!
    if rest and rest[0] in ("gcp", "mirrors"):
        return rest + flags
    return flags + rest


def run_turbo_cli(args) -> int:
    return int(_turbo_cli_module().main(_reconstruct_turbo_argv(args)))


def slash_turbo(raw_args: str = "", invocation=None) -> str:
    import io  # noqa: PLC0415
    import shlex  # noqa: PLC0415
    from contextlib import redirect_stderr, redirect_stdout  # noqa: PLC0415

    text = raw_args.strip()
    if not text or text.lower() in ("status", "--status"):
        argv = ["status"]
    else:
        try:
            argv = shlex.split(text)
        except ValueError:
            argv = [text]
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = int(_turbo_cli_module().main(argv))
    body = out.getvalue().strip() or err.getvalue().strip()
    return body if rc == 0 else f"(turbo rc={rc}) {body}"


def register(ctx):
    ctx.register_cli_command(name="sr", help="Free semantic router: status, onboarding tiers, bench, lanes",
                             setup_fn=setup_parser, handler_fn=run)
    ctx.register_command("sr", handler=slash, description="Free router status and key tiers", args_hint="[status|tiers|providers]")
    ctx.register_cli_command(name="turbo", help="Direct Voltron Turbo Swarm (60s GPU/TPU/MLX, zero semantic router)",
                             setup_fn=setup_turbo_parser, handler_fn=run_turbo_cli)
    ctx.register_command("turbo", handler=slash_turbo,
                         description="Direct Voltron Turbo Swarm on GPU/TPU/MLX (zero semantic router)",
                         args_hint="[status|<prompt>] [--lanes K] [--budget 60] [--mode research|code|math]")
