"""Collect final objects and reconcile only named, ledger-bound stopped workers."""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

from close import compute, reconcile


def collect(root, name):
    ledger = root / "spend_wave2.jsonl"
    events = [
        e
        for e in map(json.loads, ledger.read_bytes().splitlines())
        if e.get("name") == name
    ]
    if not re.fullmatch(r"z0tq-w2-eval-[a-z0-9-]{1,30}", name) or [
        e["event"] for e in events
    ] != ["reserve", "create"]:
        raise ValueError("lifecycle")
    record = events[1]
    zone = record["zone"]
    if (
        hashlib.sha256((root / (name + ".sh")).read_bytes()).hexdigest()
        != record["sha256"]
    ):
        raise ValueError("package")
    vm = compute("instances", "describe", name, "--zone=" + zone)
    if vm["name"] != name or vm["status"] != "TERMINATED":
        print(name, vm["status"])
        return
    dest = root / name
    dest.mkdir(exist_ok=True)
    prefix = (
        "gs://kraj-gpu-credits-mirror-us-central1/z0int-training-queue/wave2/" + name
    )
    subprocess.run(
        ["gcloud", "storage", "rsync", prefix, str(dest)], check=True, timeout=120
    )
    if (dest / "success").exists() and (dest / "answers.jsonl").exists():
        answers = list(
            map(json.loads, (dest / "answers.jsonl").read_bytes().splitlines())
        )
        print(name, len(answers), flush=True)
    else:
        print(name, "check output", flush=True)
    subprocess.run(
        [
            "gcloud",
            "compute",
            "instances",
            "delete",
            name,
            "--zone=" + zone,
            "--project=kraj-gpu-credits",
            "--quiet",
        ],
        check=True,
        timeout=600,
    )
    reconcile(ledger, name)


if __name__ == "__main__":
    for worker in sys.argv[2:]:
        collect(Path(sys.argv[1]), worker)
