"""Reduce local receipts to aggregates; never export prompt, answer or item text."""

import json
import sys
from pathlib import Path
from statistics import mean

from compare import load
from grade import read
from sealed import sha


def summarize(root):
    arms = {}
    for name in (
        "V0",
        "I0core",
        "Ivar1",
        "Ivar2",
        "Ivar3",
        "Ivar4",
        "longv",
        "longi",
        "Rest",
        "T1",
        "T2",
    ):
        path = root / f"{name}.final.jsonl"
        if not path.exists():
            continue
        rows = load(path).values()
        arm: dict = {"sha256": sha(path)}
        for bench in sorted({r["bench"] for r in rows}):
            subset = [r for r in rows if r["bench"] == bench]
            arm[bench] = {
                "n": len(subset),
                "correct": sum(r["correct"] for r in subset),
                "at_cap": sum(not r["stopped"] for r in subset),
                "batch_share_s": sum(r["batch_s"] / r["n"] for r in subset),
                "batch_sizes": sorted({r["n"] for r in subset}),
            }
        body = root / f"{name}.body.json"
        if body.exists():
            arm["humaneval"]["unfenced_extra"] = json.loads(body.read_bytes())[
                "raw_extra"
            ]
        comparison = root / f"{name}.final.summary.json"
        if comparison.exists():
            arm["vs_v0"] = json.loads(comparison.read_bytes())
        arms[name] = arm
    folder = root / "z0tq-w2-eval-fisher-2df29bbb-b"
    rows = read(folder / "divergence.jsonl")
    sensitivity = json.loads((folder / "sensitivity.json").read_bytes())
    profiles = {}
    for name in ["aa", *sensitivity["profiles"]]:
        subset = [r for r in rows if r["profile"] == name]
        if len(subset) != 24 or len({r["sample"] for r in subset}) != 24:
            raise ValueError("incomplete divergence cohort")
        kl = [r["kl"] for r in subset]
        profiles[name] = {
            "kl_mean": mean(kl),
            "kl_range": [min(kl), max(kl)],
            **{
                key: sum(r[key] for r in subset)
                for key in ("near", "near_flip", "large_flip", "n")
            },
        }
    return {"dev": arms, "fisher": sensitivity, "divergence": profiles}


if __name__ == "__main__":
    root = Path(sys.argv[1])
    result = summarize(root)
    for filename in ("cert-summary", "quant-summary", "adapter-summary"):
        path = root / f"{filename}.json"
        if path.exists():
            result[filename] = json.loads(path.read_bytes())
    if (root / "AA.final.jsonl").exists():
        from compare import paired

        sys.path.insert(0, str(Path(sys.argv[2]) / "harness"))
        original = load(root / "I0core.final.jsonl") | load(root / "Rest.final.jsonl")
        repeat = load(root / "AA.final.jsonl")
        trained = load(root / "T1.final.jsonl")
        if len(repeat) != 721 or repeat.keys() != trained.keys():
            raise ValueError("incomplete A/A")
        routed = {
            k: trained[k] if r["bench"] == "dev_lcb" else r for k, r in repeat.items()
        }
        result["batch_control"] = {
            "sha256": sha(root / "AA.final.jsonl"),
            "original_vs_repeat": paired(original, repeat),
            "repeat_vs_code_only_T1": paired(repeat, routed),
        }
    events = read(root / "spend_wave2.jsonl")
    last = {r["name"]: r["event"] for r in events if r.get("name")}
    if set(last.values()) - {
        "delete",
        "preempted",
        "quota_rejected",
        "capacity_rejected",
    }:
        raise ValueError("pending cloud receipts")
    result["estimated_usd"] = {
        "new": round(sum(r.get("estimated_usd", 0) for r in events), 4),
        "including_carry": round(sum(r.get("reserved_usd", 0) for r in events), 4),
    }
    result["carry_usd"] = events[0]["reserved_usd"]
    result["receipts"] = {
        p.name: sha(p)
        for p in [
            root / "spend_wave2.jsonl",
            root / "train_admission.json",
            *sorted(root.glob("Locked*.raw.jsonl")),
        ]
    }
    result["checkpoints"] = {
        p.parent.name: sha(p) for p in sorted(root.glob("z0tq-w2-eval-t*-*/weights.pt"))
    }
    print(json.dumps(result, allow_nan=False, indent=2))
