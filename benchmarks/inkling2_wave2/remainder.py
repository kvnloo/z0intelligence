"""Rebuild missing prompts from pinned public data, never from worker text."""

import hashlib
import json
import sys
from pathlib import Path

from project_dev import project


def remaining(rows, attempts, arm):
    pending = {r["item_id"]: r for r in rows}
    for r in attempts:
        prompt = pending.pop(r["item_id"], None)
        if (
            not prompt
            or prompt["bench"] != r["bench"]
            or r["arm"] != arm
            or not isinstance(r["raw"], str)
        ):
            raise ValueError("unmatched or duplicate attempt")
    if not pending or len(pending) == len(rows):
        raise ValueError("expected partial coverage")
    return list(pending.values())


if __name__ == "__main__":
    items, dest, arm, panel, *files = sys.argv[1:]
    rows = list(project(Path(items)))
    rows = {"core": rows[:344], "rest": rows[344:]}[panel]
    attempts = (
        json.loads(line) for p in files for line in Path(p).read_bytes().splitlines()
    )
    subset = remaining(rows, attempts, arm)
    raw = b"".join((json.dumps(r, sort_keys=True) + "\n").encode() for r in subset)
    digest = hashlib.sha256(raw).hexdigest()
    with (Path(dest) / (digest + ".jsonl")).open("xb") as f:
        f.write(raw)
    print(len(subset), digest)
