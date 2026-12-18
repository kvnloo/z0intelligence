"""CLI entrypoint for Voltron Turbo Swarm (`z0int turbo`, `python3 -m z0int.turbo`, `hermes turbo`)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .backends import probe_backends
from .gcp_iac import (
    ACCEL_CHOICES,
    DEFAULT_LOCAL_TUNNEL_PORT,
    EXPORT_FORMATS,
    TPU_ENGINES,
    audit_mirrors,
    build_gcp_plan,
    export_tpu_iac,
    gcp_down,
    gcp_status,
    gcp_up,
)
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
    ap.add_argument("--gcp", action="store_true", help="Run on GCP GPU/TPU via IaC (reuses a warm VM/TPU in <1s; pass --yes to spin up cold Spot capacity)")
    ap.add_argument("--accel", choices=ACCEL_CHOICES, default="l4", help="GCP accelerator preset for --gcp (GPU or TPU; default: l4)")
    ap.add_argument("--idle-min", type=int, default=20, help="GCP dead-man idle auto-shutdown minutes (default: 20)")
    ap.add_argument("--max-min", type=int, default=90, help="GCP hard max-run-duration minutes (default: 90)")
    ap.add_argument("--yes", action="store_true", help="Confirm GCP Spot spend if cold spin-up is needed")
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


def _run_gcp_subcmd(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(prog="z0int turbo gcp", description="Declarative GCP GPU/TPU IaC for Voltron Turbo Swarm.")
    sub = ap.add_subparsers(dest="action", required=True)
    for name in ("plan", "up"):
        p = sub.add_parser(name)
        p.add_argument("--accel", choices=ACCEL_CHOICES, default="l4")
        p.add_argument("--project", default=None)
        p.add_argument("--zone", default=None)
        p.add_argument("--idle-min", type=int, default=20)
        p.add_argument("--max-min", type=int, default=90)
        p.add_argument("--local-port", type=int, default=DEFAULT_LOCAL_TUNNEL_PORT)
        p.add_argument("--packing", choices=("single", "2x_mps_apc_multilora"), default="single",
                       help="GPU packing: single vLLM, or 2x CUDA MPS replicas with APC (+Multi-LoRA)")
        p.add_argument("--enable-lora", action="store_true", default=None,
                       help="Enable vLLM LoRA (default on for 2x_mps_apc_multilora)")
        p.add_argument("--queued", action=argparse.BooleanOptionalAction, default=True,
                       help="TPU only: provision through a Queued Resource (default) or --no-queued for a direct tpu-vm create")
        p.add_argument("--tpu-engine", choices=TPU_ENGINES, default="vllm_tpu", help="TPU only: serving engine")
        p.add_argument("--xla-cache-uri", default=None,
                       help="TPU only: gs://bucket/prefix that persists the XLA compile cache across respawns")
        if name == "up":
            p.add_argument("--yes", action="store_true", help="Confirm Spot VM spend if no warm VM is running")
            p.add_argument("--wait-s", type=int, default=240)
        else:
            p.add_argument("--show-script", action="store_true")
    ps = sub.add_parser("status")
    ps.add_argument("--project", default=None)
    ps.add_argument("--local-port", type=int, default=DEFAULT_LOCAL_TUNNEL_PORT)
    pe = sub.add_parser("export", help="Render a TPU IaC blueprint (Terraform / SkyPilot / GKE LWS)")
    pe.add_argument("--format", dest="fmt", choices=EXPORT_FORMATS, required=True)
    pe.add_argument("--accel", choices=[c for c in ACCEL_CHOICES if c.startswith("tpu_")], default="tpu_v6e_8")
    pe.add_argument("--model", default=None, help="HF model id to serve (default: the manifest's pinned Voltron model)")
    pe.add_argument("--xla-cache-uri", default=None)
    pe.add_argument("--out-dir", default=None, help="Write files here instead of printing them")
    pd = sub.add_parser("down")
    pd.add_argument("--project", default=None)
    pd.add_argument("--vm", default=None)
    pd.add_argument("--all", action="store_true")
    pd.add_argument("--local-port", type=int, default=DEFAULT_LOCAL_TUNNEL_PORT)

    a = ap.parse_args(list(argv))
    if a.action == "export":
        try:
            files = export_tpu_iac(a.fmt, accel=a.accel, model_name=a.model, xla_cache_uri=a.xla_cache_uri)
        except ValueError as e:
            print(json.dumps({"ok": False, "error": str(e)}, indent=2))
            return 2
        if a.out_dir:
            out_dir = Path(a.out_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            for name, text in files.items():
                (out_dir / name).write_text(text, encoding="utf-8")
            print(json.dumps({"ok": True, "format": a.fmt, "accel": a.accel, "out_dir": str(out_dir),
                              "files": sorted(files)}, indent=2))
        else:
            for name, text in files.items():
                print(f"# ===== {name} =====")
                print(text.rstrip("\n"))
        return 0
    if a.action == "plan":
        try:
            plan = build_gcp_plan(
                accel=a.accel,
                project=a.project,
                zone=a.zone,
                idle_min=a.idle_min,
                max_min=a.max_min,
                local_port=a.local_port,
                packing_mode=a.packing,
                enable_lora=a.enable_lora,
                queued=a.queued,
                tpu_engine=a.tpu_engine,
                xla_cache_uri=a.xla_cache_uri,
            )
        except ValueError as e:
            print(json.dumps({"ok": False, "error": str(e)}, indent=2))
            return 2
        out = {
            "vm_name": plan.vm_name,
            "project": plan.project,
            "zones": list(plan.zones_tried),
            "accel": plan.accel,
            "machine_type": plan.machine_type,
            "image_family": plan.image_family,
            "boot_disk_gb": plan.boot_disk_gb,
            "spot_usd_hr": plan.spot_usd_hr,
            "max_cost_usd": round(plan.spot_usd_hr * (plan.max_min / 60.0), 2),
            "idle_min": plan.idle_min,
            "max_min": plan.max_min,
            "model_hf_repo": plan.model_hf_repo,
            "model_hf_rev": plan.model_hf_rev,
            "safetensors_sha256": plan.safetensors_sha256,
            "gcs_mirror_uri": plan.gcs_mirror_uri,
            "vllm_env": plan.vllm_env,
            "packing_mode": plan.packing_mode,
            "replicas": plan.replicas,
            "enable_lora": plan.enable_lora,
            "remote_ports": list(plan.remote_ports),
            "create_cmd": " ".join(plan.create_argv),
            "ssh_tunnel_cmd": " ".join(plan.ssh_tunnel_argv),
        }
        if plan.kind == "tpu":
            out.update({
                "kind": "tpu",
                "accelerator_type": plan.accelerator_type,
                "runtime_version": plan.runtime_version,
                "chips": plan.chips,
                "topology": plan.topology,
                "queued": plan.queued,
                "qr_name": plan.qr_name,
                "tpu_engine": plan.tpu_engine,
                "xla_cache_uri": plan.xla_cache_uri,
                "internal_ips": plan.internal_ips,
            })
        if a.show_script:
            out["startup_script"] = plan.startup_script
        print(json.dumps(out, indent=2))
        return 0
    if a.action == "status":
        print(json.dumps(gcp_status(project=a.project, local_port=a.local_port), indent=2))
        return 0
    if a.action == "up":
        try:
            res = gcp_up(
                accel=a.accel,
                project=a.project,
                zone=a.zone,
                idle_min=a.idle_min,
                max_min=a.max_min,
                local_port=a.local_port,
                wait_ready_s=a.wait_s,
                yes=a.yes,
                packing_mode=a.packing,
                enable_lora=a.enable_lora,
                queued=a.queued,
                tpu_engine=a.tpu_engine,
                xla_cache_uri=a.xla_cache_uri,
            )
        except ValueError as e:
            print(json.dumps({"ok": False, "error": str(e)}, indent=2))
            return 2
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if a.action == "down":
        res = gcp_down(project=a.project, vm_name=None if a.all else a.vm, local_port=a.local_port)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    return 2


def _run_mirrors_subcmd(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(prog="z0int turbo mirrors", description="Audit/sync GH, HF, GCS, and Google Drive mirrors.")
    ap.add_argument("--sync-gdrive", default=None, help="Optional rclone destination (e.g. gdrive:z0-voltron-turbo)")
    a = ap.parse_args(list(argv))
    print(json.dumps(audit_mirrors(sync_gdrive=a.sync_gdrive), indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    raw = list(argv) if argv is not None else sys.argv[1:]
    if raw and raw[0] == "gcp":
        return _run_gcp_subcmd(raw[1:])
    if raw and raw[0] == "mirrors":
        return _run_mirrors_subcmd(raw[1:])

    ap = build_parser()
    args = ap.parse_args(raw)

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

    endpoint = args.endpoint
    backend_pref = args.backend
    if args.gcp and not endpoint:
        up = gcp_up(
            accel=args.accel,
            idle_min=args.idle_min,
            max_min=args.max_min,
            yes=args.yes,
        )
        if not up.get("ok"):
            print(json.dumps(up, indent=2), file=sys.stderr)
            return 1
        endpoint = str(up["endpoint"])
        backend_pref = "cluster"

    cfg = TurboConfig(
        prompt=joined,
        mode=args.mode,
        lanes=args.lanes,
        budget_s=args.budget,
        max_tokens=args.max_tokens,
        think_budget=args.think_budget,
        backend=backend_pref,
        endpoint=endpoint,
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
