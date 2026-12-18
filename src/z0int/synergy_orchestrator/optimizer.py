"""Fit the per-cell orchestration policy from SynergyLedger receipts with Octave-X.

For each cell (domain, difficulty, oracle_kind):
  1. The baseline is the best FrontierSolo policy with receipts in that cell.
  2. Every other policy is converted to Octave-X ItemRecords on the task ids it shares with the
     baseline and certified by SequentialDeployedGate (paired CI + sign test + Ville e-process,
     with a Pareto cost-per-correct path at non-inferior accuracy).
  3. ParetoSurrogate observes each policy's ProgramGenome; HeadroomAllocator diagnoses the
     chosen policy's failure buckets.
  4. The chosen policy is the KEEP candidate with the best accuracy, ties broken by $/solved.
     With no KEEP candidate the frontier baseline stays (fail closed). With no baseline the
     cell is left unassigned.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import _deps
from .schema import OrchestrationStep, SchemaError, SynergyRun, load_runs_jsonl, sha256_text

DEPLOY_PRECISION = "deployed"
BASELINE_PATTERN = "FrontierSolo"


def pattern_of(policy_id: str) -> str:
    return policy_id.split("[", 1)[0]


@dataclass(frozen=True)
class CellPolicy:
    cell: tuple[str, str, str]
    policy_id: str
    pattern: str
    verdict: str               # KEEP | BASELINE | UNASSIGNED
    n_items: int
    verified_accuracy: float
    usd_per_solved: float
    frontier_tokens_saved: int
    e_value: float
    baseline_policy_id: str | None
    baseline_accuracy: float
    reason: str
    candidates: tuple[dict, ...] = ()
    headroom: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["cell"] = list(self.cell)
        d["candidates"] = list(self.candidates)
        for k in ("usd_per_solved",):
            if not math.isfinite(d[k]):
                d[k] = None
        return d


def genome_for(octave, policy_id: str, runs: Sequence[SynergyRun]):
    """Describe a policy as an Octave-X ProgramGenome so the ParetoSurrogate can learn across cells."""
    pat = pattern_of(policy_id)
    steps = [s for r in runs for s in r.steps]
    tiers = sorted({s.tier for s in steps}) or [3]
    mech = any(s.model_id == "exact-solver" for s in steps)
    k = 8 if pat == "BottomUpP1Cascade" else 1
    esc = {
        "BottomUpP1Cascade": {"mode": "vote_margin", "margin_tau": 0.5, "closed_tau": 0.75, "target_tier": "tier3"},
        "TopDownFrontierOffload": {"mode": "top_down_offload", "plan_cap": 400, "final_cap": 250},
        "RepoLocalizeAndRace": {"mode": "patch_race_residual", "target_tier": "tier3"},
    }.get(pat, {"mode": "none"})
    return octave.ProgramGenome(
        model_tier=f"tier{max(tiers)}:{policy_id}",
        deploy_precision=DEPLOY_PRECISION,
        k_samples=k,
        verifier="counterexample" if pat == "RepoLocalizeAndRace" else ("mechanical" if mech else "none"),
        solver_binding="exact_spec_solver" if mech else None,
        escalation_policy=esc,
        cache_policy="verifier_gated_l1a" if mech else "none",
    )


def _failure_fields(run: SynergyRun) -> tuple[str, bool]:
    if run.verified_pass:
        return "stop", True
    if not run.final_answer:
        return "length", False  # unclosed: no parseable answer
    return "stop", True


def runs_to_records(octave, policy_id: str, runs: Sequence[SynergyRun], *, program_sha: str,
                    split: str = "arena") -> list:
    """One ItemRecord per task. Repeated runs of a task average into one outcome in [0, 1]."""
    by_task: dict[str, list[SynergyRun]] = defaultdict(list)
    for r in runs:
        by_task[r.task_id].append(r)
    out = []
    art = sha256_text(policy_id)
    for tid in sorted(by_task):
        rs = by_task[tid]
        n = len(rs)
        finish, parsed = _failure_fields(rs[-1])
        out.append(octave.ItemRecord(
            item_id=tid, group_id=rs[0].benchmark, split=split, artifact_sha=art, program_sha=program_sha,
            outcome=sum(1.0 for r in rs if r.verified_pass) / n, finish_reason=finish,
            tokens=int(round(sum(r.frontier_tokens + r.slm_tokens for r in rs) / n)),
            cost_usd=sum(r.total_usd for r in rs) / n, latency_s=sum(r.total_wall_ms for r in rs) / n / 1000.0,
            k_samples=1, parsed_ok=parsed,
        ))
    return out


def _cpc(records) -> float:
    ok = sum(r.outcome for r in records)
    return (sum(r.cost_usd for r in records) / ok) if ok > 0 else float("inf")


class PolicyOptimizer:
    def __init__(self, *, alpha: float = 0.05, min_items: int = 20, min_cost_reduction: float = 0.20,
                 max_acc_loss_for_cost_win: float = 0.01, n_boot: int = 2000, seed: int = 0,
                 baseline_pattern: str = BASELINE_PATTERN):
        self.baseline_pattern = baseline_pattern
        self.octave = _deps.octave()  # fail closed: no Octave-X, no policy fit
        self.gate = self.octave.SequentialDeployedGate(
            required_deploy_precision=DEPLOY_PRECISION, alpha=alpha, min_items=min_items,
            min_cost_reduction=min_cost_reduction, max_acc_loss_for_cost_win=max_acc_loss_for_cost_win,
            n_boot=n_boot, seed=seed)
        self.surrogate = self.octave.ParetoSurrogate()
        self.headroom = self.octave.HeadroomAllocator(alpha=alpha)
        self.runs: list[SynergyRun] = []

    # -- ingestion --------------------------------------------------------------------------
    def ingest(self, runs: Iterable[SynergyRun]) -> int:
        n = 0
        for r in runs:
            if not isinstance(r, SynergyRun):
                raise SchemaError("ingest expects SynergyRun objects")
            self.runs.append(r)
            n += 1
        return n

    def ingest_jsonl(self, path: str | Path) -> int:
        """Arena receipts from other workers: one SynergyRun dict per line (schema.SynergyRun)."""
        return self.ingest(load_runs_jsonl(path))

    def ingest_ledger(self, ledger) -> int:
        return self.ingest(ledger.iter_runs())

    # -- fitting ----------------------------------------------------------------------------
    def fit(self) -> dict[tuple[str, str, str], CellPolicy]:
        cells: dict[tuple, dict[str, list[SynergyRun]]] = defaultdict(lambda: defaultdict(list))
        for r in self.runs:
            cells[r.cell][r.policy_id].append(r)
        return {cell: self._fit_cell(cell, pols) for cell, pols in sorted(cells.items())}

    def _fit_cell(self, cell, pols: Mapping[str, list[SynergyRun]]) -> CellPolicy:
        oc = self.octave
        recs, genomes = {}, {}
        for pid, runs in pols.items():
            g = genome_for(oc, pid, runs)
            genomes[pid] = g
            recs[pid] = runs_to_records(oc, pid, runs, program_sha=g.sha256())
            acc = sum(x.outcome for x in recs[pid]) / len(recs[pid])
            self.surrogate.observe(g, acc, sum(x.cost_usd for x in recs[pid]) / len(recs[pid]))

        baselines = [p for p in pols if pattern_of(p) == self.baseline_pattern]
        if not baselines:
            return CellPolicy(cell, "", "", "UNASSIGNED", 0, 0.0, float("inf"), 0, 0.0, None, 0.0,
                              f"no {self.baseline_pattern} baseline receipts in this cell; refusing to assign")
        base_pid = max(baselines, key=lambda p: (sum(x.outcome for x in recs[p]) / len(recs[p]), -_cpc(recs[p]), p))
        base = {x.item_id: x for x in recs[base_pid]}
        base_ft = {r.task_id: r.frontier_tokens for r in pols[base_pid]}

        cands = []
        for pid in sorted(pols):
            if pid == base_pid or pattern_of(pid) == self.baseline_pattern:
                continue
            c = {x.item_id: x for x in recs[pid]}
            ids = sorted(set(c) & set(base))
            if not ids:
                cands.append({"policy_id": pid, "verdict": "UNMATCHED", "n_items": 0})
                continue
            b_sub, c_sub = [base[i] for i in ids], [c[i] for i in ids]
            res = self.gate.evaluate(b_sub, c_sub, candidate_deploy_precision=DEPLOY_PRECISION)
            ft_c = {r.task_id: r.frontier_tokens for r in pols[pid]}
            saved = sum(base_ft.get(i, 0) for i in ids) - sum(ft_c.get(i, 0) for i in ids)
            pred_acc, pred_cost = self.surrogate.predict(genomes[pid])
            cands.append({
                "policy_id": pid, "pattern": pattern_of(pid), "verdict": res.verdict, "n_items": res.n_items,
                "verified_accuracy": res.candidate_acc, "baseline_accuracy": res.baseline_acc,
                "acc_ci": [res.acc_ci_low, res.acc_ci_high], "e_value": res.e_value, "sign_p": res.sign_p,
                "usd_per_solved": res.candidate_cost_per_correct if math.isfinite(res.candidate_cost_per_correct) else None,
                "cost_reduction_frac": res.cost_reduction_frac, "frontier_tokens_saved": int(saved),
                "surrogate_pred": [pred_acc, pred_cost], "reason": res.reason,
            })

        keep = [c for c in cands if c["verdict"] == oc.KEEP]
        front = _pareto_front(keep)
        b_acc = sum(x.outcome for x in recs[base_pid]) / len(recs[base_pid])
        if front:
            best = max(front, key=lambda c: (c["verified_accuracy"],
                                             -(c["usd_per_solved"] if c["usd_per_solved"] is not None else math.inf),
                                             c["frontier_tokens_saved"], c["policy_id"]))
            chosen_recs = recs[best["policy_id"]]
            hr = self._headroom(chosen_recs)
            return CellPolicy(
                cell, best["policy_id"], best["pattern"], "KEEP", best["n_items"], best["verified_accuracy"],
                best["usd_per_solved"] if best["usd_per_solved"] is not None else float("inf"),
                best["frontier_tokens_saved"], best["e_value"], base_pid, best["baseline_accuracy"],
                best["reason"], tuple(cands), hr)
        return CellPolicy(
            cell, base_pid, self.baseline_pattern, "BASELINE", len(recs[base_pid]), b_acc, _cpc(recs[base_pid]), 0, 1.0,
            base_pid, b_acc, "no candidate certified KEEP; frontier baseline retained (fail closed)",
            tuple(cands), self._headroom(recs[base_pid]))

    def _headroom(self, records) -> dict:
        rep = self.headroom.analyze(records)
        return {"pooled_accuracy": rep.pooled_accuracy, "mde": rep.mde,
                "bucket_counts": dict(rep.bucket_counts), "digest": rep.digest}

    # -- reporting --------------------------------------------------------------------------
    @staticmethod
    def policy_table(fitted: Mapping[tuple, CellPolicy]) -> dict[str, Any]:
        rows = []
        for cell, cp in fitted.items():
            rows.append({"domain": cell[0], "difficulty": cell[1], "oracle_kind": cell[2], **{
                k: v for k, v in cp.to_dict().items() if k not in ("cell", "candidates", "headroom")}})
        return {"deploy_precision": DEPLOY_PRECISION, "cells": rows}


def _pareto_front(cands: list[dict]) -> list[dict]:
    """Non-dominated set on (maximize accuracy, minimize $/solved)."""
    def cost(c):
        return c["usd_per_solved"] if c["usd_per_solved"] is not None else math.inf
    front = []
    for c in cands:
        dominated = any(
            (o["verified_accuracy"] >= c["verified_accuracy"] and cost(o) <= cost(c))
            and (o["verified_accuracy"] > c["verified_accuracy"] or cost(o) < cost(c))
            for o in cands if o is not c)
        if not dominated:
            front.append(c)
    return front


# ---------------------------------------------------------------------------------------------
# Real receipts: voltron_hardbench grades{0,1}.json
# ---------------------------------------------------------------------------------------------

BENCH_CELLS = {
    "aime2026": ("math_competition", "hard", "exact"),
    "lcb_test6": ("code_contest", "hard", "unit_test"),
}
FAILURE_TO_STEP = {None: True, "wrong_answer": False, "no_answer": False, "runtime": False,
                   "no_code": False, "timeout": False}


def ingest_hardbench_grades(path: str | Path, *, policy_id: str, model_id: str = "voltron-1.3-armc-q4",
                            run_usd: float = 0.0, run_tag: str = "") -> list[SynergyRun]:
    """Convert a hardbench grades file ({item_id: {correct, correct_lenient, failure_class}}) into
    SynergyRuns. `run_usd` is the measured cost of the whole run, split evenly over items.
    Token counts are not in the grades file, so they are recorded as 0 (unknown, not free)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data:
        raise SchemaError(f"{path}: expected a non-empty object of item grades")
    per = float(run_usd) / len(data)
    tier = 3 if model_id in ("claude-opus-5-5", "gpt-6.3-astra", "gemini-4-neon") else 1
    out = []
    for item_id in sorted(data):
        g = data[item_id]
        bench = item_id.split("/", 1)[0]
        if bench not in BENCH_CELLS or not isinstance(g, Mapping) or "correct" not in g:
            raise SchemaError(f"{path}: unrecognized grade row {item_id!r}")
        fc = g.get("failure_class")
        if fc not in FAILURE_TO_STEP:
            raise SchemaError(f"{path}: unknown failure_class {fc!r} for {item_id}")
        domain, diff, oracle = BENCH_CELLS[bench]
        ok = bool(g["correct"])
        answer = "" if fc in ("no_answer", "no_code", "timeout") else ("<graded>" if ok else "<wrong>")
        step = OrchestrationStep(0, "solo", model_id, tier, "solo", 0, 0, 0.0, per, ok, sha256_text(f"{path}|{item_id}"))
        out.append(SynergyRun(
            run_id=sha256_text(f"{policy_id}|{item_id}|{run_tag}")[:24], policy_id=policy_id, task_id=item_id,
            benchmark=bench, domain=domain, final_answer=answer, verified_pass=ok, total_usd=per,
            total_wall_ms=0.0, frontier_tokens=0, slm_tokens=0, steps=(step,), difficulty=diff, oracle_kind=oracle))
    return out
