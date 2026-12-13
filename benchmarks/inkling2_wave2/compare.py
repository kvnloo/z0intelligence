"""Paired development comparisons. Batch seconds are amortized, not interactive latency."""

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path


def paired(v, i):
    from score_arm1 import paired as stats

    if (
        not i
        or not i.keys() <= v.keys()
        or any(v[k]["bench"] != r["bench"] for k, r in i.items())
    ):
        raise ValueError("unpaired")

    def incomplete(r):
        if r["bench"] in ("dev_aime", "math500"):
            return not r["boxed"]
        return r["bench"] in ("dev_lcb", "humaneval") and not r["fence"]

    rules = {
        "always": lambda r: True,
        "truncated": lambda r: not r["stopped"],
        "format": incomplete,
        "math": lambda r: r["bench"] in ("dev_aime", "math500"),
        "coding": lambda r: r["bench"] in ("dev_lcb", "humaneval"),
    }
    out = {}
    for b in sorted({r["bench"] for r in i.values()} | {"core"}):
        keys = sorted(
            k
            for k, r in i.items()
            if (
                r["bench"] in ("dev_aime", "dev_lcb", "humaneval")
                if b == "core"
                else r["bench"] == b
            )
        )
        if not keys:
            continue
        matrix = Counter(
            str(int(v[k]["correct"])) + str(int(i[k]["correct"])) for k in keys
        )
        routes = {}
        for name, rule in rules.items():
            escalated = {k for k in keys if rule(v[k])}
            routes[name] = {
                "escalations": len(escalated),
                "correct": sum(
                    (i if k in escalated else v)[k]["correct"] for k in keys
                ),
                "additional_batch_share_s": sum(
                    i[k]["batch_s"] / i[k]["n"] for k in escalated
                ),
            }
        out[b] = {
            "matrix": {k: matrix[k] for k in ("11", "10", "01", "00")},
            "V0_batch_share_s": sum(v[k]["batch_s"] / v[k]["n"] for k in keys),
            "paired": stats([(v[k]["correct"], i[k]["correct"]) for k in keys]),
            "routes": routes,
        }
    return out


def load(path):
    rows = list(map(json.loads, path.read_bytes().splitlines()))
    index = {r["item_id"]: r for r in rows}
    if (
        len(index) != len(rows)
        or len({r["arm"] for r in rows}) != 1
        or any(type(r["correct"]) != bool for r in rows)
    ):
        raise ValueError("invalid grades")
    return index


if __name__ == "__main__":
    from octave.evidence import INCONCLUSIVE, EvidenceLedger

    root, data, base, candidate = map(Path, sys.argv[1:])
    sys.path.insert(0, str(data / "harness"))
    v, i = load(base), load(candidate)
    result = paired(v, i)
    arm = next(iter(i.values()))["arm"]
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    with EvidenceLedger(root / "dev.sqlite") as ledger:
        print(
            ledger.record(
                candidate_sha256=digest,
                baseline_sha256=hashlib.sha256(base.read_bytes()).hexdigest(),
                octave="O2",
                split="val",
                seed=0,
                metric="greedy_dev",
                verdict=INCONCLUSIVE,
                receipt={"arm": arm, "summary": result},
            )
        )
    with (root / (candidate.stem + ".summary.json")).open("x") as f:
        json.dump(result, f, indent=2, allow_nan=False)
    print(arm, {b: r["matrix"] for b, r in result.items()})
