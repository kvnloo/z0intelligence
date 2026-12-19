"""Checkpoint-aware target selection; don't assume Qwen naming or tune the vision tower."""

import math
from itertools import product


def mini_precision(fisher_errors, budget_bytes):
    """Minimize summed measured error over (bits, packed bytes, error) per layer.

    Supply whole-loop calibration errors, not per-visit averages. Keys are
    physical decoder layer indices, never hidden-state visit numbers.
    """
    if (
        type(budget_bytes) is not int
        or budget_bytes <= 0
        or set(fisher_errors) != set(range(24))
    ):
        raise ValueError("expected a positive byte budget and all Mini layers")
    frontier = {0: (0.0, ())}
    for layer in range(24):
        candidates = {}
        for bits, size, error in fisher_errors[layer]:
            if (
                type(bits) is not int
                or bits not in (2, 3, 4, 5, 6, 8, 16)
                or type(size) is not int
                or size <= 0
                or type(error) not in (int, float)
                or not math.isfinite(error)
                or error < 0
            ):
                raise ValueError("invalid precision option")
            if layer >= 22 and bits not in (8, 16):
                continue
            for used, (loss, plan) in frontier.items():
                total = used + size
                if (
                    total <= budget_bytes
                    and loss + error < candidates.get(total, (math.inf,))[0]
                ):
                    candidates[total] = (loss + error, plan + (bits,))
        frontier = {}
        best = math.inf
        for size, option in sorted(candidates.items()):
            if option[0] < best:
                frontier[size] = option
                best = option[0]
        if not frontier:
            raise ValueError("no feasible protected precision plan")
    return min(frontier.values())[1]


TAPS = (5, 23, 41, 48)
PROJECTIONS = ("wq_du", "wk_dv", "wv_dv", "wo_ud")


def evaluation_grid(spec):
    if spec.family != "inkling2":
        raise ValueError("target checkpoint required")
    passes = (1, 2, 3, 5) if spec.max_passes == 5 else (None,)
    return [
        {"num_passes": n, "reasoning_effort": e}
        for n, e in product(passes, (None, 0.0))
    ]


def dense_targets(names):
    targets = [
        n
        for n in names
        if n.startswith("model.llm.layers.")
        and n.endswith(tuple(".attn." + p for p in PROJECTIONS))
        and ".experts." not in n
    ]
    if {n.split(".")[-1] for n in targets} != set(PROJECTIONS):
        raise ValueError("missing Inkling attention projection")
    return sorted(targets)
