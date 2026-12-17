"""functional-sr CLI:  python3 -m functional_sr.cli <serve|health|lanes|classify|compile|run|plist>   (from deploy/vllm-sr)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import server
from .config import DEFAULT_LOCAL_MODEL, HERE, Config


def _load(path: str) -> dict:
    return json.loads(sys.stdin.read() if path == "-" else Path(path).read_text())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="functional-sr", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the HTTP control plane (FUNCTIONAL_SR_PORT, default 8749)")
    sub.add_parser("health", help="in-process health report (no server needed)")
    p = sub.add_parser("lanes", help="plan lanes like POST /v1/lanes")
    p.add_argument("lanes", type=int)
    p.add_argument("--models", type=int)
    p.add_argument("--family")
    p.add_argument("--tier", default="T0")
    p.add_argument("--pinned", action="store_true")
    p.add_argument("--allow-paid", action="store_true")
    p = sub.add_parser("classify", help="classify text (stdin) -> effective tier")
    p.add_argument("--tier")
    p.add_argument("--sanitized")
    for name, h in (("compile", "topology JSON -> vllm-sr v0.5 YAML fragment"), ("run", "execute a topology JSON")):
        p = sub.add_parser(name, help=h)
        p.add_argument("topology", help="path or - for stdin")
        p.add_argument("--yaml-only", action="store_true")
    p = sub.add_parser("plist", help="print the LaunchAgent plist rendered for this checkout (install only through the pc card)")
    p.add_argument("--repo", default=str(HERE.parents[2]))
    p = sub.add_parser("local-plist", help="print the LaunchAgent plist for Studio local llama-server on :11530")
    p.add_argument("--model-path", default=str(Path.home() / ".local/share/z0live/phone-slm/Qwen3.5-4B-Q4_K_M.gguf"))
    p.add_argument("--alias", default=DEFAULT_LOCAL_MODEL)
    p.add_argument("--port", type=int, default=11530)
    sub.add_parser("outcomes", help="summarize recency-decayed execution & verified outcome stats")
    sub.add_parser("shield-status", help="summarize Loop 1 Known-State Shield shadow telemetry")
    p = sub.add_parser("route", help="per-route switch: list | disable <id> --reason R | enable <id> --reason R | rollback <id>")
    p.add_argument("action", choices=("list", "disable", "enable", "rollback"))
    p.add_argument("route_id", nargs="?")
    p.add_argument("--reason", default="")
    p.add_argument("--actor", default="operator")
    p.add_argument("--dir", help="routes dir (default FUNCTIONAL_SR_ROUTES_DIR or ~/.local/state/functional-sr/routes)")
    a = ap.parse_args(argv)
    cfg = Config.from_env()
    if a.cmd == "route":
        from . import routes as _routes
        d = Path(a.dir).expanduser() if a.dir else (cfg.routes_dir or _routes.default_dir())
        if a.action == "list":
            print(json.dumps({"routes_dir": str(d), "routes": _routes.list_routes(d)}, indent=2))
            return 0
        if not a.route_id:
            ap.error("route_id required")
        if a.action in ("disable", "enable") and not a.reason:
            ap.error("--reason required")
        try:
            r = (_routes.rollback(d, a.route_id, actor=a.actor, reason=a.reason or "rollback") if a.action == "rollback"
                 else _routes.set_enabled(d, a.route_id, a.action == "enable", actor=a.actor, reason=a.reason))
        except (ValueError, LookupError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(json.dumps(r, indent=2))
        return 0
    app = server.App(cfg)

    def emit(resp: server.Response) -> int:
        print(json.dumps(resp.body, indent=2))
        return 0 if resp.status < 400 else 1

    if a.cmd == "serve":
        server.serve(cfg)
        return 0
    if a.cmd == "health":
        return emit(app.health())
    if a.cmd == "lanes":
        return emit(app.lanes({"lanes": a.lanes, "models": a.models, "family": a.family, "tier": a.tier, "pinned": a.pinned,
                               "allow_paid": a.allow_paid}, {}))
    if a.cmd == "classify":
        return emit(app.classify({"messages": [{"role": "user", "content": sys.stdin.read()}], "tier": a.tier, "sanitized": a.sanitized}, {}))
    if a.cmd in ("compile", "run"):
        r = app._topology(_load(a.topology), {}, a.cmd == "compile")
        if a.cmd == "compile" and a.yaml_only and r.status < 400:
            print(r.body["yaml"], end="")
            return 0
        return emit(r)
    if a.cmd == "plist":
        tpl = (HERE / "com.zer0.functional-sr.plist.template").read_text()
        print(tpl.replace("{{REPO}}", a.repo).replace("{{PORT}}", str(cfg.port)).replace("{{HOME}}", str(Path.home())), end="")
        return 0
    if a.cmd == "local-plist":
        tpl = (HERE / "com.zer0.local-slm.plist.template").read_text()
        print(tpl.replace("{{MODEL_PATH}}", a.model_path).replace("{{MODEL_ALIAS}}", a.alias)
                 .replace("{{PORT}}", str(a.port)).replace("{{HOME}}", str(Path.home())), end="")
        return 0
    if a.cmd == "outcomes":
        return emit(app.get_outcomes())
    if a.cmd == "shield-status":
        return emit(app.shield_status())
    return 2


if __name__ == "__main__":
    sys.exit(main())
