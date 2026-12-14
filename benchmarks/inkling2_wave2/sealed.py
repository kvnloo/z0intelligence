"""Local one-shot admission. One durable ticket per paired arm, never per VM."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCK = HERE / "PREREG_SEALED.json"
ARMS = {"LockedV0": 24, "LockedI0": 24, "LockedIvar1": 24}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def consume(root, arm, digest):
    with (root / f"SEALED_LAUNCHED.{arm}").open("x") as f:
        print(sha(LOCK), digest, file=f, flush=True)
        os.fsync(f.fileno())


def verify(root, name, arm, panel, batch, cap):
    spec = json.loads(LOCK.read_bytes())
    subprocess.run(
        [
            "git",
            "diff",
            "--exit-code",
            "HEAD",
            "--",
            str(LOCK),
            str(LOCK.with_suffix(".sha256")),
        ],
        check=True,
    )
    if sha(LOCK) != LOCK.with_suffix(".sha256").read_text().strip() or any(
        sha(HERE / k) != v for k, v in spec["sources"].items()
    ):
        raise ValueError("freeze drift")
    if (
        (panel, batch, cap) != (spec["panel"], str(spec["arms"][arm]), "256")
        or name != "z0tq-w2-eval-" + arm.lower() + "-2df29bbb-a"
        or sha(root / (panel + ".jsonl")) != panel
    ):
        raise ValueError("unregistered run")
    if (root / f"SEALED_LAUNCHED.{arm}").exists():
        raise FileExistsError(arm)


def freeze(root, data):
    from panels import SEALED, admit

    items = data / "items"
    train = Path(os.environ["W2_TRAIN"])
    if (
        sha(train)
        != json.loads((root / "train_admission.json").read_bytes())["train_sha256"]
    ):
        raise ValueError("train pin")
    admit(items, [json.loads(x)["item_id"] for x in train.read_bytes().splitlines()])
    rows = {}
    for b in SEALED:
        for r in map(json.loads, (items / (b + ".jsonl")).read_bytes().splitlines()):
            row = {"bench": b, "messages": r["messages"], "item_id": r["item_id"]}
            if rows.setdefault(r["item_id"], row) != row:
                raise ValueError("inconsistent repeat")
    raw = b"".join(
        (json.dumps(r, sort_keys=True) + "\n").encode() for r in rows.values()
    )
    panel = hashlib.sha256(raw).hexdigest()
    path = root / (panel + ".jsonl")
    if not path.exists():
        path.write_bytes(raw)
    if sha(path) != panel:
        raise ValueError("panel drift")
    spec = {
        "panel": panel,
        "arms": ARMS,
        "counts": SEALED,
        "sampling": "greedy one per ID. AIME 1024, otherwise 256. Grouped Inkling BF16. Varloop one pass speed control.",
        "router": "Voltron then official Mini for all coding, or AIME missing boxed answer. Voltron for GPQA and repeated IFEval guard.",
        "primary": "cascade vs V0 micro paired accuracy, exact two-sided sign p < .05 positive, guard drop <= .01; no incomplete promotion. Sum full decode batches, not online latency.",
        "manifests": {
            "V0": "bb18b0ee16e0bb856f2050051f49403fdc526c6f5ef628b5392b4b6588d21162",
            "I0": "dc134fe2837a76e21e175246874b2391430436c1bc21b616bf24871b75f665b4",
            "Ivar1": "d30c00719f2b7e4ad7aaea824acbc2bbef755a5ad8ecc534de996e34b811b9d3",
        },
        "sources": {
            k: sha(HERE / k)
            for k in [
                "dev.py",
                "experts.py",
                "grade.py",
                "wasi_grade.py",
                "sealed.py",
                "package.py",
                "../../src/z0int/training/workers/inkling2_worker.py",
            ]
        },
        "scorer": sha(data / "harness/score_arm1.py"),
    }
    with LOCK.open("x") as f:
        print(json.dumps(spec, indent=2), file=f)
    with LOCK.with_suffix(".sha256").open("x") as f:
        print(sha(LOCK), file=f)
    print(panel, sha(LOCK))


if __name__ == "__main__":
    freeze(*map(Path, sys.argv[1:]))
