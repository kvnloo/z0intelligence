"""Construct independent, executable format-repair tasks; never import benchmark answers."""

import hashlib
import json
import sys
from pathlib import Path

from panels import admit

from z0int.training.guard import assert_training_clean


def build():
    rows = []
    for n in range(7, 15):
        answer = pow(n, 5, 997)
        if answer != n**5 % 997:
            raise ValueError("modular solution")
        rows.append(
            (
                f"Find the remainder of {n}^5 modulo 997. Return only a boxed integer.",
                f"\\boxed{{{answer}}}",
            )
        )
        code = f"def count_{n}(xs):\n    return sum(x % {n} == 0 for x in xs)"
        for xs in ([], list(range(-70, 80)), [n, n, 0, 1]):
            if sum(x % n == 0 for x in xs) != len([x for x in xs if (x // n) * n == x]):
                raise ValueError("code solution")
        rows.append(
            (
                f"Write count_{n}(xs) to count multiples of {n} in an integer list. Return a Python code block only.",
                f"```python\n{code}\n```",
            )
        )
        question, label = (
            ("List the entries in directory", "ACT")
            if n % 2
            else ("Which of two unnamed folders should I use for", "CLARIFY")
        )
        rows.append(
            (
                f"{question} project {n}. Choose ACT for a specified read, CLARIFY for missing target. Reply with one label.",
                label,
            )
        )
    return [
        {
            "item_id": "w2-" + hashlib.sha256(p.encode()).hexdigest(),
            "prompt": p,
            "answer": a,
        }
        for p, a in rows
    ]


if __name__ == "__main__":
    items, root = map(Path, sys.argv[1:])
    assert_training_clean(dataset_ids=["wave2-format-repair"])
    rows = build()
    ids = {r["item_id"] for r in rows}
    if len(rows) != len(ids):
        raise ValueError("training duplicates")
    gate = admit(items, ids)
    raw = b"".join((json.dumps(r, sort_keys=True) + "\n").encode() for r in rows)
    digest = hashlib.sha256(raw).hexdigest()
    path = root / (digest + ".jsonl")
    with path.open("xb") as f:
        f.write(raw)
    assert_training_clean(jsonl_files=[path])
    with (root / "train_admission.json").open("x") as f:
        json.dump({"train_sha256": digest, "n": len(rows), "panels": gate}, f, indent=2)
    print(len(rows), digest)
