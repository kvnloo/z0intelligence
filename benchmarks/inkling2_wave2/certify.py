"""Budget a single local reduction of frozen predictions, not another model call."""

import hashlib
import json
import sys
from pathlib import Path

import octave as o
from compare import load
from grade import grade, read
from sealed import LOCK, sha


def reduce_pair(v, i, control):
    from score_arm1 import paired

    if not v or v.keys() != i.keys() or v.keys() != control.keys():
        raise ValueError("coverage")
    escalated = {
        k
        for k, r in v.items()
        if r["bench"] == "lcb_test6" or (r["bench"] == "aime2026" and not r["boxed"])
    }
    cascade = {k: (i if k in escalated else v)[k] for k in v}
    result = {}
    for b in ["all", *sorted({r["bench"] for r in v.values()})]:
        keys = sorted(k for k in v if b == "all" or v[k]["bench"] == b)
        result[b] = {
            name: paired([(v[k]["correct"], arm[k]["correct"]) for k in keys])
            for name, arm in [("I0", i), ("Ivar1", control), ("cascade", cascade)]
        }
        result[b]["escalations"] = len(escalated.intersection(keys))
        result[b]["counts"] = {
            name: [
                sum(arm[k]["correct"] for k in keys),
                sum(not arm[k]["stopped"] for k in keys),
            ]
            for name, arm in [
                ("V0", v),
                ("I0", i),
                ("Ivar1", control),
                ("cascade", cascade),
            ]
        }

    def seconds(rows, keys):
        return sum(
            {
                (r["bench"] == "aime2026", r["batch"]): r["batch_s"]
                for k, r in rows.items()
                if k in keys
            }.values()
        )

    result["batch_seconds"] = {
        "V0": seconds(v, v),
        "I0": seconds(i, i),
        "Ivar1": seconds(control, control),
        "extra_whole_mini_batches": seconds(i, escalated),
    }
    return result


class Replay:
    axes = (o.Axis("stages", (1.5,)),)
    lower_is_better = False
    metric = "accuracy"

    def __init__(self, root, data):
        self.control = b"V0"
        self.candidate = LOCK.read_bytes()
        self.root = root
        self.data = data
        self.spec = json.loads(LOCK.read_bytes())
        self.panel = root / (self.spec["panel"] + ".jsonl")
        self.v = load(root / "V0.final.jsonl")

    def inspect_source(self, source):
        return o.Inspection(
            source.decode(), () if source in (b"V0", LOCK.read_bytes()) else ("drift",)
        )

    def build(self, source):
        return o.BuildResult(source in (b"V0", LOCK.read_bytes()), source)

    def descriptor(self, artifact, measurement):
        return {"stages": 1 if artifact == b"V0" else 2}

    def eval_tier_s(self, artifact):
        rows = [r for r in self.v.values() if r["bench"] == "dev_lcb"]
        if artifact != b"V0" or len(rows) != 120:
            raise ValueError("baseline")
        return o.Measurement(True, sum(r["correct"] for r in rows) / len(rows))

    def eval_split(self, artifact, split, seed):
        if artifact != LOCK.read_bytes() or split != "cert" or seed != 0:
            raise ValueError("not registered")
        arms = {}
        for ticket in self.spec["arms"]:
            name = "z0tq-w2-eval-" + ticket.lower() + "-2df29bbb-a"
            path = self.root / name
            raw = self.root / (ticket + ".raw.jsonl")
            with raw.open("xb") as f:
                for key in ["long", "short"]:
                    f.write((path / (key + ".jsonl")).read_bytes())
            out = self.root / (ticket + ".graded.jsonl")
            grade(
                self.panel, raw, self.data, self.root / "cpython-w2", out, sealed=True
            )
            arms[ticket] = load(out)
        result = reduce_pair(arms["LockedV0"], arms["LockedI0"], arms["LockedIvar1"])
        guard = [r["correct"] for r in self.v.values() if r["bench"] == "ifeval"]
        if len(guard) != 541:
            raise ValueError("guard")
        result["reused_v0_guard"] = sum(guard)
        with (self.root / "cert-summary.json").open("x") as f:
            json.dump(result, f, allow_nan=False, indent=2)
        test = result["all"]["cascade"]
        return o.Measurement(
            True,
            test["forced_acc"],
            metrics={
                "gain": test["delta_pp"],
                "significant": float(test["mcnemar_two_sided_p"] < 0.05),
                "guard_delta": 0.0,
            },
        )


def certify(adapter, work, ids):
    manifest = o.SplitManifest(o.EvalSplit.CERT, ids, ids)
    plan = o.SplitPlan("tier_b", o.EvalSplit.CERT, (manifest,))
    panel = o.CertPanel("wave2", plan.manifest_digest, 1)
    cuts = o.CutList(
        [
            o.Rule(
                "freeze",
                "flag",
                "drift",
                "unregistered candidate",
                hashlib.sha256(adapter.candidate).hexdigest(),
            )
        ]
    )
    constraints = [
        o.floor("positive", "gain", 1e-9),
        o.floor("exact", "significant", 1.0),
        o.floor("guard", "guard_delta", -0.01),
    ]
    with o.OctaveEngine(adapter, work, cutlist=cuts, constraints=constraints) as engine:
        if not engine.started:
            engine.start(adapter.control)
        return engine.certify(adapter.candidate, panel, plan)


if __name__ == "__main__":
    root, data = map(Path, sys.argv[1:])
    a = Replay(root, data)
    if (
        sha(LOCK) != LOCK.with_suffix(".sha256").read_text().strip()
        or sha(a.panel) != a.spec["panel"]
        or sha(data / "harness/score_arm1.py") != a.spec["scorer"]
        or any(sha(LOCK.parent / k) != v for k, v in a.spec["sources"].items())
    ):
        raise ValueError("freeze drift")
    ids = tuple(sorted(r["item_id"] for r in read(a.panel)))
    for arm in a.spec["arms"]:
        path = root / ("z0tq-w2-eval-" + arm.lower() + "-2df29bbb-a")
        ticket = (root / ("SEALED_LAUNCHED." + arm)).read_text().split()
        if (
            ticket != [sha(LOCK), sha(path.with_suffix(".sh"))]
            or not (path / "success").exists()
        ):
            raise ValueError("missing receipt")
        rows = read(path / "long.jsonl") + read(path / "short.jsonl")
        if tuple(sorted(r["item_id"] for r in rows)) != ids or any(
            "Locked" + r["arm"] != arm for r in rows
        ):
            raise ValueError("prediction mismatch")
    print(certify(a, root / "octave-cert", ids))
