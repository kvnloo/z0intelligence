"""Secondary HumanEval endpoint: accept an entire unfenced answer as Python."""

import json
import sys
from pathlib import Path


def unfenced(raw, ref):
    text = raw.split("<|end_message|>")[0].rstrip()
    if not text or "```" in text:
        return None
    if f"def {ref['entry_point']}(" in text:
        return text
    from textwrap import dedent, indent

    return ref["prompt"].rstrip() + "\n" + indent(dedent(text), "    ")


def sensitivity(root, data, arms):
    from compare import load
    from grade import read
    from wasi_grade import runner

    run = runner(root / "cpython-w2")
    refs = {r["item_id"]: r for r in read(data / "refs/humaneval.jsonl")}
    for arm in arms:
        strict = load(root / (arm + ".final.jsonl"))
        attempts = [
            r for r in read(root / (arm + ".jsonl")) if r["bench"] == "humaneval"
        ]
        if len(attempts) != 164 or {r["item_id"] for r in attempts} != refs.keys():
            raise ValueError("incomplete")
        gained = []
        for row in attempts:
            k = row["item_id"]
            text = unfenced(row["raw"], refs[k])
            if not text or strict[k]["correct"]:
                continue
            ref = refs[k]
            code = (
                text
                + "\n\n"
                + ref["test"]
                + f"\ncheck({ref['entry_point']})\nprint('completed')\n"
            )
            rc, out, _, timeout = run(code, timeout=10)
            if not rc and not timeout and out.endswith("completed\n"):
                gained.append(k)
        result = {
            "arm": arm,
            "n": len(refs),
            "strict": sum(strict[k]["correct"] for k in refs),
            "raw_extra": len(gained),
            "extra_ids": gained,
        }
        with (root / (arm + ".body.json")).open("x") as f:
            json.dump(result, f)
        print(arm, result["strict"], len(gained))


if __name__ == "__main__":
    sensitivity(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:])
