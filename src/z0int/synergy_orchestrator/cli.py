"""`python3 -m z0int.synergy_orchestrator {policy-fit, render-spend-card, status, arena}`.

Nothing here spends money or sends messages: policy-fit reads receipts, render-spend-card prints a
card and its Bot API payload, status probes local endpoints only when asked, and arena only plans
(--dry-run); a live arena run is refused until a separately approved sender exists.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Sequence

from . import _deps
from .inventory import CATALOG_DEFAULT, DomainExclusion, ModelInventory
from .patterns import DEFAULT_FALLBACK, FINAL_CAP_TOK, PATTERNS, PLAN_CAP_TOK, est_tokens
from .schema import SchemaError, SynergyLedger, SynergyTask

DEFAULT_ASSIGNMENTS: dict[str, dict[str, Any]] = {
    "FrontierSolo": {"solver": "claude-opus-5-5"},
    "Tier0Spec2Exec": {"spec": "voltron-1.3-armc-q4"},
    "BottomUpP1Cascade": {"proposer": "voltron-1.3-armc-q4", "escalate": "claude-opus-5-5"},
    "TopDownFrontierOffload": dict(DEFAULT_FALLBACK),
    "MassiveContextVerify": {"planner": "claude-opus-5-5", "swarm": "voltron-a100-swarm"},
    "RepoLocalizeAndRace": {"localizer": "qwen3.8-27b", "racers": ["zaya1.5-8b-diffusion", "qwen3.8-27b"],
                            "residual": "claude-opus-5-5"},
}
# Worst-case output tokens per frontier role (caps the dry-run spend estimate).
_FRONTIER_OUT = {"solver": 2048, "escalate": 2048, "planner": PLAN_CAP_TOK, "finalizer": FINAL_CAP_TOK,
                 "residual": 1024}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="z0int.synergy_orchestrator", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)

    f = sub.add_parser("policy-fit", help="fit the per-cell Pareto policy from receipts with Octave-X")
    f.add_argument("--receipts", nargs="*", default=[], help="SynergyRun JSONL files (Arena receipts)")
    f.add_argument("--ledger", help="SynergyLedger SQLite path to ingest")
    f.add_argument("--grades", nargs="*", default=[], help="hardbench grades JSON files")
    f.add_argument("--grades-policy", nargs="*", default=[], help="policy id per --grades file")
    f.add_argument("--grades-usd", type=float, default=0.0, help="measured cost of each grades run")
    f.add_argument("--baseline-pattern", default="FrontierSolo")
    f.add_argument("--min-items", type=int, default=20)
    f.add_argument("--alpha", type=float, default=0.05)
    f.add_argument("--out", help="write the policy table JSON here")

    c = sub.add_parser("render-spend-card", help="render a Telegram spend-approval card (dry run)")
    c.add_argument("--goal", required=True)
    c.add_argument("--models", required=True, help="comma-separated model ids")
    c.add_argument("--hard-cap-usd", type=float, required=True)
    c.add_argument("--oracle", required=True)
    c.add_argument("--kill", action="append", required=True, help="kill criterion (repeatable)")
    c.add_argument("--expected-lift", required=True)
    c.add_argument("--tasks", required=True, help="tasks JSONL for the dry-run arena command")
    c.add_argument("--policies", required=True, help="comma-separated pattern names")
    c.add_argument("--estimate-usd", type=float)
    c.add_argument("--json", action="store_true", help="print the sendMessage payload as JSON")

    s = sub.add_parser("status", help="inventory, ledger and dependency status")
    s.add_argument("--ledger")
    s.add_argument("--catalog", default=str(CATALOG_DEFAULT))
    s.add_argument("--probe", action="store_true", help="probe local model endpoints (127.0.0.1 only)")

    a = sub.add_parser("arena", help="plan an arena run over tasks x policies (dry run only)")
    a.add_argument("--tasks", required=True)
    a.add_argument("--policies", required=True, help="comma-separated pattern names")
    a.add_argument("--hard-cap-usd", type=float, required=True)
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--out")
    return p


def _print(obj: Any) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def _load_tasks(path: str) -> list[SynergyTask]:
    tasks = []
    with Path(path).open(encoding="utf-8") as fh:
        for ln, line in enumerate(fh, 1):
            if line.strip():
                try:
                    tasks.append(SynergyTask(**json.loads(line)))
                except (TypeError, json.JSONDecodeError, SchemaError) as e:
                    raise SchemaError(f"{path}:{ln}: bad task: {e}") from None
    return tasks


def cmd_policy_fit(ns) -> int:
    from .optimizer import PolicyOptimizer, ingest_hardbench_grades
    if len(ns.grades) != len(ns.grades_policy):
        print("error: give one --grades-policy per --grades file", file=sys.stderr)
        return 2
    opt = PolicyOptimizer(alpha=ns.alpha, min_items=ns.min_items, baseline_pattern=ns.baseline_pattern)
    n = 0
    for path in ns.receipts:
        n += opt.ingest_jsonl(path)
    if ns.ledger:
        with SynergyLedger(ns.ledger) as led:
            n += opt.ingest_ledger(led)
    for i, (path, pid) in enumerate(zip(ns.grades, ns.grades_policy)):
        n += opt.ingest(ingest_hardbench_grades(path, policy_id=pid, run_usd=ns.grades_usd, run_tag=str(i)))
    if n == 0:
        print("error: no receipts ingested", file=sys.stderr)
        return 2
    fitted = opt.fit()
    table = opt.policy_table(fitted)
    table["receipts"] = n
    table["cells_detail"] = [cp.to_dict() for cp in fitted.values()]
    if ns.out:
        Path(ns.out).write_text(json.dumps(table, indent=2, sort_keys=True, default=str), encoding="utf-8")
    _print(opt.policy_table(fitted))
    return 0


def cmd_render_spend_card(ns) -> int:
    from .spend_card import NativeCommandBuilder, SpendApprovalCard
    models = tuple(m.strip() for m in ns.models.split(",") if m.strip())
    policies = [x.strip() for x in ns.policies.split(",") if x.strip()]
    argv = NativeCommandBuilder().build(tasks=ns.tasks, policies=policies, hard_cap_usd=ns.hard_cap_usd)
    card = SpendApprovalCard(goal=ns.goal, models=models, hard_cap_usd=ns.hard_cap_usd, oracle=ns.oracle,
                             kill_criteria=tuple(ns.kill), expected_lift=ns.expected_lift,
                             dry_run_cmd=NativeCommandBuilder.to_shell(argv), estimate_usd=ns.estimate_usd)
    if ns.json:
        _print({"dry_run": True, "sent": False, "card": card.to_dict(), "payload": card.to_sendmessage_payload()})
    else:
        print(card.render_html())
        print("\n[dry run: not sent]")
    return 0


def cmd_status(ns) -> int:
    inv = ModelInventory.load(ns.catalog)
    out: dict[str, Any] = {
        "models": [{"model_id": p.model_id, "tier": p.tier, "backend": p.backend_url,
                    "max_parallel_lanes": p.max_parallel_lanes, "packing_mode": p.packing_mode,
                    "excluded_domains": list(p.excluded_domains),
                    "pricing_is_estimate": p.pricing_is_estimate} for p in inv.all()],
        "dependencies": _deps.availability(),
        "patterns": sorted(PATTERNS),
    }
    if ns.ledger:
        with SynergyLedger(ns.ledger) as led:
            out["ledger"] = led.stats()
    if ns.probe:
        from .patterns import HttpOpenAIClient, SpendRefused
        cl = HttpOpenAIClient(inv)
        probes = {}
        for p in inv.all():
            try:
                cl.endpoint(p.model_id)
            except SpendRefused:
                continue
            probes[p.model_id] = cl.probe(p.model_id)
        out["probes"] = probes
    _print(out)
    return 0


def plan_arena(tasks: Sequence[SynergyTask], policies: Sequence[str], inv: ModelInventory) -> dict[str, Any]:
    """Route every (task, policy) through the hard exclusions and bound the frontier spend."""
    rows, max_usd = [], 0.0
    for t in tasks:
        for name in policies:
            assign = DEFAULT_ASSIGNMENTS[name]
            pat = PATTERNS[name](**assign)
            route, excl = name, None
            try:
                pat.preflight(t, inv)
            except DomainExclusion as e:
                route, excl = "TopDownFrontierOffload", str(e)
                pat = PATTERNS[route](**DEFAULT_FALLBACK)
            usd = 0.0
            in_tok = est_tokens(t.prompt) + 512
            for role, m in pat.models():
                prof = inv.get(m)
                if prof.tier == 3:
                    usd += prof.cost(in_tok, _FRONTIER_OUT.get(role, 1024))
            max_usd += usd
            rows.append({"task_id": t.task_id, "policy": name, "route": route, "exclusion": excl,
                         "max_usd": round(usd, 6)})
    return {"rows": rows, "max_usd": round(max_usd, 6)}


def cmd_arena(ns) -> int:
    policies = [x.strip() for x in ns.policies.split(",") if x.strip()]
    unknown = [x for x in policies if x not in PATTERNS]
    if unknown:
        print(f"error: unknown pattern(s) {unknown}", file=sys.stderr)
        return 2
    if not math.isfinite(ns.hard_cap_usd) or ns.hard_cap_usd <= 0:
        print("error: --hard-cap-usd must be > 0", file=sys.stderr)
        return 2
    if not ns.dry_run:
        print("refused: live arena runs need an approved spend card and a separate sender; use --dry-run",
              file=sys.stderr)
        return 3
    plan = plan_arena(_load_tasks(ns.tasks), policies, ModelInventory.load())
    plan.update({"dry_run": True, "hard_cap_usd": ns.hard_cap_usd,
                 "within_cap": plan["max_usd"] <= ns.hard_cap_usd})
    if ns.out:
        Path(ns.out).write_text(json.dumps(plan, indent=2, sort_keys=True), encoding="utf-8")
    _print(plan)
    return 0 if plan["within_cap"] else 4


def main(argv: Sequence[str] | None = None) -> int:
    ns = build_parser().parse_args(argv)
    handler = {"policy-fit": cmd_policy_fit, "render-spend-card": cmd_render_spend_card,
               "status": cmd_status, "arena": cmd_arena}[ns.command]
    try:
        return handler(ns)
    except (SchemaError, ValueError, OSError, _deps.DependencyUnavailable) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
