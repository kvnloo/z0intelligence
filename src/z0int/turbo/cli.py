"""CLI entrypoint for Voltron Turbo Swarm (`z0int turbo`, `python3 -m z0int.turbo`, `hermes turbo`)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .backends import probe_backends
from .swarm import TurboConfig, TurboResult, run_turbo


def _format_human(res: TurboResult) -> str:
    hdr = (
        f"[voltron-turbo | {res.decision.decision}] "
        f"backend={res.backend.kind} ({res.backend.model}) | "
        f"router=bypassed | mode={res.mode} | lanes={len(res.lanes)} | "
        f"{res.elapsed_s:.2f}s | {res.total_tokens_out} tok ({res.agg_tok_s:.0f} tok/s) | "
        f"verified={res.decision.verified_fraction:.0%} closed={res.decision.closed_fraction:.0%} "
        f"margin={res.decision.vote_margin:.2f}"
    )
    parts = [hdr, "-" * min(len(hdr), 100), res.answer.strip() or "(no answer produced)"]
    if res.residual_packet:
        parts.append("")
        parts.append(f"[P1 Escalation Advisory] {res.decision.reason}")
        if res.decision.top_candidates:
            parts.append("Top verified candidates: " + json.dumps(res.decision.top_candidates))
    return "\n".join(parts)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="z0int turbo",
        description="Direct Voltron Turbo Swarm (60s parallel GPU/TPU/MLX swarm — zero semantic router).",
    )
    ap.add_argument(
        "prompt",
        nargs="*",
        help="Prompt to run, or `status` to inspect direct GPU/MLX/local backends without loading weights.",
    )
    ap.add_argument("--mode", choices=("auto", "research", "code", "math", "json"), default="auto")
    ap.add_argument("--lanes", "-k", type=int, default=None, help="Parallel swarm lanes (default: 16 cluster, 8 mlx, 4 local)")
    ap.add_argument("--budget", "-t", type=float, default=60.0, help="Hard wall-clock budget in seconds (default: 60)")
    ap.add_argument("--max-tokens", type=int, default=640, help="Max tokens per lane")
    ap.add_argument("--think-budget", type=int, default=256, help="Thinking tokens before calm-close </think>\\n")
    ap.add_argument("--backend", choices=("auto", "cluster", "mlx", "local_http", "groq_direct"), default="auto")
    ap.add_argument("--endpoint", default=None, help="Direct GPU/TPU cluster OpenAI-compatible URL (e.g. http://host:8000/v1)")
    ap.add_argument("--model", default=None, help="Explicit model id on the target backend")
    ap.add_argument("--model-path", default=None, help="Local Voltron-1.3-mini checkpoint dir for MLX")
    ap.add_argument("--lora", default=None, help="Optional unmerged FP16 LoRA adapter path (never merged into Q4)")
    ap.add_argument("--file", "-f", dest="files", action="append", default=[], help="File to deterministically ground into shared prefix (repeatable)")
    ap.add_argument("--dir", dest="directory", default=None, help="Directory to scan for grounded source snippets")
    ap.add_argument("--recall", action="store_true", help="Include Hermes memory recall in shared grounded prefix")
    ap.add_argument("--check-cmd", default=None, help="Mechanical oracle shell command (receives candidate on stdin or {candidate})")
    ap.add_argument("--tier", dest="privacy_tier", choices=("T0", "T1", "T2", "T3"), default=None)
    ap.add_argument("--allow-t0-groq", action="store_true", help="Allow direct HTTPS Groq fallback ONLY for T0 public queries")
    ap.add_argument("--ignore-memguard", action="store_true", help="Override Studio swap/memguard gate for local MLX")
    ap.add_argument("--no-synth", action="store_true", help="Skip final synthesis pass in research mode")
    ap.add_argument("--no-ledger", action="store_true", help="Do not append content-free receipt to ~/.z0int/state/turbo_runs.jsonl")
    ap.add_argument("--json", dest="as_json", action="store_true", help="Output structured JSON")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(list(argv) if argv is not None else None)

    joined = " ".join(args.prompt).strip()
    if not joined and not sys.stdin.isatty():
        joined = sys.stdin.read().strip()

    if not joined or joined.lower() == "status":
        info = probe_backends(
            endpoint=args.endpoint,
            model_path=args.model_path,
            allow_t0_groq=args.allow_t0_groq,
        )
        print(json.dumps(info, indent=2))
        return 0

    cfg = TurboConfig(
        prompt=joined,
        mode=args.mode,
        lanes=args.lanes,
        budget_s=args.budget,
        max_tokens=args.max_tokens,
        think_budget=args.think_budget,
        backend=args.backend,
        endpoint=args.endpoint,
        model=args.model,
        model_path=args.model_path,
        lora_path=args.lora,
        files=tuple(args.files),
        directory=args.directory,
        use_recall=args.recall,
        check_cmd=args.check_cmd,
        privacy_tier=args.privacy_tier,
        allow_t0_groq=args.allow_t0_groq,
        ignore_memguard=args.ignore_memguard,
        synthesize=not args.no_synth,
        ledger_path=None if args.no_ledger else Path.home() / ".z0int/state/turbo_runs.jsonl",
    )

    try:
        res = run_turbo(cfg)
    except PermissionError as exc:
        err = {"ok": False, "error": str(exc), "code": "privacy_gate"}
        print(json.dumps(err, indent=2) if args.as_json else f"ERROR: {exc}", file=sys.stderr)
        return 4
    except Exception as exc:
        err = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(err, indent=2) if args.as_json else f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        out = {
            "ok": res.ok,
            "answer": res.answer,
            "decision": res.decision.__dict__,
            "backend": {
                "kind": res.backend.kind,
                "endpoint": res.backend.endpoint,
                "model": res.backend.model,
                "router_bypassed": res.backend.router_bypassed,
                "reason": res.backend.reason,
            },
            "mode": res.mode,
            "privacy_tier": res.privacy_tier,
            "elapsed_s": res.elapsed_s,
            "total_tokens_out": res.total_tokens_out,
            "agg_tok_s": res.agg_tok_s,
            "grounded_sources": res.grounded_sources,
            "lanes": [l.__dict__ for l in res.lanes],
            "residual_packet": res.residual_packet,
            "receipt": res.receipt,
        }
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print(_format_human(res))
    return 0 if res.ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
