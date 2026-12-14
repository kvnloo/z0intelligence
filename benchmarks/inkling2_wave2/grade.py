"""Local-only strict direct-answer scoring. Never part of the guest package."""

import json
import sys
from pathlib import Path

from langdetect import DetectorFactory
from wasi_grade import runner


def read(path):
    with path.open() as f:
        return list(map(json.loads, f))


def grade(panel, attempts, data, wasi, output, *, sealed=False):
    rows = read(attempts)
    expected = {r["item_id"]: r["bench"] for r in read(panel)}
    if (
        len(rows) != len(expected)
        or {r["item_id"]: r["bench"] for r in rows} != expected
        or len({r["arm"] for r in rows}) != 1
    ):
        raise ValueError("missing or mixed predictions")
    sys.path.insert(0, str(data / "harness"))
    import score_arm1 as scorer
    from voltron_10bench.lanes import livecodebench as lcb

    DetectorFactory.seed = 0
    run = runner(wasi)
    scorer.run_python_sandboxed = run
    lcb.run_python_sandboxed = run
    lcb._FUNC_HARNESS = "\n".join(
        line
        for line in lcb._FUNC_HARNESS.splitlines()
        if not line.strip().startswith(("signal.signal(", "signal.alarm("))
    ).replace("    finally:\n", "    finally:\n        pass\n")
    if not lcb.run_tests(
        "def square(x): return x*x",
        [{"testtype": "functional", "input": "4", "output": "16"}],
        "square",
    )[0]:
        raise RuntimeError("functional harness smoke failed")
    gold = {}
    for b in set(expected.values()):
        if b == "routing":
            for r in read(
                Path(__file__).parents[1] / "orchestrator_slm/cases_heldout_50.jsonl"
            ):
                gold[r["id"]] = [r["gold_decision"], *r["acceptable_decisions"]]
        elif b in (
            ("aime2026", "lcb_test6", "gpqa")
            if sealed
            else ("dev_aime", "dev_lcb", "humaneval", "ifeval", "math500")
        ):
            for r in read(data / "refs" / (b + ".jsonl")):
                if r.get("sample", 0) != 0:
                    continue
                gold[r["item_id"]] = r
        else:
            raise ValueError("not a dev panel")
    with output.open("x", buffering=1) as f:
        for row in rows:
            text = row.pop("raw").split("<|end_message|>")[0].strip()
            ref = gold[row["item_id"]]
            if row["bench"] == "routing":
                correct = text in ref
            else:
                result = scorer.score(
                    {"bench": row["bench"], "text": "</think>" + text}, ref
                )
                if (result["failure_class"] or "").startswith("scorer_error"):
                    raise ValueError(result["failure_class"])
                correct = result["correct"]
            row.update(
                correct=correct,
                boxed="\\boxed{" in text,
                fence=text.count("```") >= 2,
                empty=not text,
            )
            print(json.dumps(row), file=f)


if __name__ == "__main__":
    grade(*map(Path, sys.argv[1:]))
