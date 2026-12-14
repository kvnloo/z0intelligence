"""Compare development challengers to matched BF16 rows. No sealed inputs."""

import json
import sys
from pathlib import Path

import octave as o
from certify import certify
from compare import load, paired
from grade import grade, read
from sealed import sha


def quant(root, data):
    panel = (
        root / "2a3130b42eb5d53fa00df384afe909e30f4a287925e526ac2a31c9ba39b9fbb8.jsonl"
    )
    if sha(panel) != panel.stem:
        raise ValueError("diagnostic panel drift")
    folder = root / "z0tq-w2-eval-quant-2df29bbb-a"
    profiles = json.loads(
        (root / "z0tq-w2-eval-fisher-2df29bbb-b/sensitivity.json").read_bytes()
    )["profiles"]
    grades = {}
    raw = {}
    for profile in ["bf16", *profiles, "repeat"]:
        source = folder / f"{profile}.jsonl"
        target = root / f"quant-{profile}.final.jsonl"
        rows = read(source)
        if {r["arm"] for r in rows} != {profile}:
            raise ValueError("profile mismatch")
        raw[profile] = {r["item_id"]: r["raw"] for r in rows}
        grade(panel, source, data, root / "cpython-w2", target)
        grades[profile] = load(target)
    return {
        name: {
            "vs_bf16": paired(grades["bf16"], rows),
            "changed_text": sum(
                text != raw[name][key] for key, text in raw["bf16"].items()
            ),
            "sha256": sha(folder / f"{name}.jsonl"),
        }
        for name, rows in grades.items()
    }


class DevPair:
    metric = "accuracy"
    lower_is_better = False

    def __init__(self, root, path, base, rows):
        self.axes = (o.Axis("trained", (0.5,)),)
        self.base = base
        self.rows = rows
        self.control = (
            sha(root / "I0core.final.jsonl") + sha(root / "Rest.final.jsonl")
        ).encode()
        self.candidate = sha(path).encode()
        self.result = {}

    def inspect_source(self, source):
        return o.Inspection(
            source.decode(),
            () if source in (self.control, self.candidate) else ("drift",),
        )

    def build(self, source):
        return o.BuildResult(source in (self.control, self.candidate), source)

    def descriptor(self, artifact, measurement):
        return {"trained": int(artifact == self.candidate)}

    def eval_tier_s(self, artifact):
        if artifact != self.control:
            raise ValueError("control")
        scores = [
            self.base[k]["correct"]
            for k, r in self.rows.items()
            if r["bench"] != "ifeval"
        ]
        return o.Measurement(True, sum(scores) / len(scores))

    def eval_split(self, artifact, split, seed):
        if (artifact, split, seed) != (self.candidate, "cert", 0):
            raise ValueError("unregistered")
        self.result = paired(self.base, self.rows)
        stat = self.result["core"]["paired"]
        return o.Measurement(
            True,
            stat["forced_acc"],
            metrics={
                "gain": stat["delta_pp"],
                "significant": float(stat["mcnemar_two_sided_p"] < 0.05),
                "guard_delta": self.result["ifeval"]["paired"]["delta_pp"] / 100,
            },
        )


def adapters(root):
    base = load(root / "I0core.final.jsonl") | load(root / "Rest.final.jsonl")
    result = {}
    for arm in ["T1", "T2"]:
        path = root / f"{arm}.final.jsonl"
        if not path.exists():
            continue
        rows = load(path)
        if (
            set(rows)
            != {
                k
                for k, r in base.items()
                if r["bench"] in ("dev_aime", "dev_lcb", "ifeval")
            }
            or len(rows) != 721
        ):
            raise ValueError("incomplete paired panel")
        adapter = DevPair(root, path, base, rows)
        verdict = certify(adapter, root / ("octave-dev-" + arm), tuple(sorted(rows)))
        result[arm] = {**adapter.result, "verdict": verdict.verdict}
    return result


if __name__ == "__main__":
    root, data = map(Path, sys.argv[1:3])
    sys.path.insert(0, str(data / "harness"))
    name = sys.argv[3]
    if name not in ("quant", "adapter"):
        raise ValueError(name)
    result = quant(root, data) if name == "quant" else adapters(root)
    with (root / f"{name}-summary.json").open("x") as f:
        json.dump(result, f, allow_nan=False, indent=2)
