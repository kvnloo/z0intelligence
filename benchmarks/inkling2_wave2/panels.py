"""Local admission: sealed item IDs only, never labels or prompts in output."""

import hashlib
import json
import sys
from pathlib import Path

DEV = {"dev_aime": 60, "dev_lcb": 120, "humaneval": 164, "math500": 500, "routing": 50}
GUARD = {"ifeval": 541}
SEALED = {"aime2026": 30, "lcb_test6": 175, "gpqa": 198}


def admit(items, train=()):
    seen = set()
    result = {}
    for bench, n in (DEV | GUARD | SEALED).items():
        path = items / (bench + ".jsonl")
        key = "item_id"
        if bench == "routing":
            path = Path(__file__).parents[1] / "orchestrator_slm/cases_heldout_50.jsonl"
            key = "id"
        with path.open() as f:
            samples = [(r[key], r.get("sample", 0)) for r in map(json.loads, f)]
        ids = [i for i, s in samples if s == 0]
        repeats = 4 if bench == "aime2026" else 1
        if len(samples) != n * repeats or set(samples) != {
            (i, s) for i in ids for s in range(repeats)
        }:
            raise ValueError(f"invalid sample keys: {bench}")
        if not all(isinstance(i, str) and i.strip() == i and i for i in ids):
            raise ValueError(f"invalid identifier in {bench}")
        if len(ids) != n or len(set(ids)) != n or seen.intersection(ids):
            raise ValueError(f"wrong count, duplicate or overlap: {bench}")
        seen.update(ids)
        result[bench] = {
            "n": n,
            "ids_sha256": hashlib.sha256(json.dumps(sorted(ids)).encode()).hexdigest(),
            "role": "one-shot"
            if bench in SEALED
            else "repeated guard"
            if bench in GUARD
            else "development",
        }
    if seen.intersection(train):
        raise ValueError("training overlap")
    return result


if __name__ == "__main__":
    print(json.dumps(admit(Path(sys.argv[1])), indent=2))
