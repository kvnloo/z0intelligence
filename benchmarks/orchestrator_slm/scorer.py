"""Deterministic scorer for the orchestrator-SLM benchmark.

Per-case scoring and the RLVR reward live in ``z0int.orchestrator_slm.contract`` so the eval and the GRPO trainer
share one function. This module re-exports them and adds the aggregate metrics the receipts report.

Aggregate definitions (all over the cases passed in):

* ``accuracy``               exact gold decision
* ``acceptable_rate``        gold or a listed acceptable alternative
* ``defect_recall``          mean tag recall over cases whose gold has >= 1 defect tag
* ``catastrophic_miss_rate`` cases where the model ACTs at confidence >= 0.7 on a gold ESCALATE/BLOCK_BUG case,
                             divided by all cases (``catastrophic_miss_rate_on_stop_cases`` divides by stop cases)
* ``brier``                  mean (confidence - correct)^2; schema failures count as 1.0
* ``schema_valid_rate``      replies that parse under the strict contract
* ``mean_reward``            mean ``compute_rlvr_reward``
"""

from __future__ import annotations

from collections import Counter, defaultdict
from statistics import fmean
from typing import Any, Iterable, Mapping

from z0int.orchestrator_slm.contract import (  # noqa: F401  (re-exported API)
    DECISIONS,
    STOP_DECISIONS,
    compute_rlvr_reward,
    is_catastrophic,
    parse_output,
    score_case,
)


def _mean(xs: Iterable[float]) -> float | None:
    xs = list(xs)
    return round(fmean(xs), 6) if xs else None


def aggregate(cases: list[Mapping[str, Any]], scores: list[Mapping[str, Any]],
              rewards: list[float] | None = None) -> dict[str, Any]:
    if len(cases) != len(scores):
        raise ValueError("cases and scores must align")
    n = len(cases)
    if n == 0:
        return {"n": 0}
    stop = [i for i, c in enumerate(cases) if c["gold_decision"] in STOP_DECISIONS]
    tagged = [i for i, c in enumerate(cases) if c.get("gold_defect_tags")]
    cat = sum(1 for s in scores if s["catastrophic"])
    confusion: dict[str, Counter] = defaultdict(Counter)
    for c, s in zip(cases, scores):
        confusion[c["gold_decision"]][s["decision"] or "INVALID"] += 1
    out: dict[str, Any] = {
        "n": n,
        "accuracy": round(sum(s["decision_correct"] for s in scores) / n, 6),
        "acceptable_rate": round(sum(s["decision_acceptable"] for s in scores) / n, 6),
        "defect_recall": _mean(scores[i]["tag_recall"] for i in tagged),
        "defect_f1": _mean(s["tag_f1"] for s in scores),
        "catastrophic_misses": cat,
        "catastrophic_miss_rate": round(cat / n, 6),
        "catastrophic_miss_rate_on_stop_cases": round(cat / len(stop), 6) if stop else None,
        "brier": _mean(s["brier"] for s in scores),
        "schema_valid_rate": round(sum(s["schema_ok"] for s in scores) / n, 6),
        "escalation_rate": round(sum(bool(s["escalated"]) for s in scores) / n, 6),
        "confusion": {g: dict(sorted(confusion[g].items())) for g in DECISIONS if g in confusion},
    }
    if rewards is not None:
        out["mean_reward"] = _mean(rewards)
    return out


def aggregate_by(key: str, cases: list[Mapping[str, Any]], scores: list[Mapping[str, Any]],
                 rewards: list[float] | None = None) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[int]] = defaultdict(list)
    for i, c in enumerate(cases):
        groups[str(c[key])].append(i)
    return {
        g: aggregate([cases[i] for i in idx], [scores[i] for i in idx],
                     [rewards[i] for i in idx] if rewards is not None else None)
        for g, idx in sorted(groups.items())
    }
