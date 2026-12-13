"""Reconcile stopped Wave 2 workers, leaving live reservations intact."""

import json
import sys
from pathlib import Path

from collect import collect, compute


def harvest(root):
    ledger = root / "spend_wave2.jsonl"
    records = list(map(json.loads, ledger.read_bytes().splitlines()))
    live = {r["name"]: r for r in records if r.get("name")}
    active = {k for k, v in live.items() if v["event"] == "create"}
    fleet = {
        r["name"]: r for r in compute("instances", "list", "--filter=name~^z0tq-w2-")
    }
    disks = {r["name"] for r in compute("disks", "list", "--filter=name~^z0tq-w2-")}
    print("inventory", {k: v["status"] for k, v in fleet.items()}, flush=True)
    if (
        active != fleet.keys()
        or active != disks
        or any(v["event"] == "reserve" for v in live.values())
    ):
        raise ValueError(("inventory mismatch", active ^ fleet.keys(), active ^ disks))
    for name, vm in fleet.items():
        if vm["status"] == "TERMINATED":
            collect(root, name)
    records = list(map(json.loads, ledger.read_bytes().splitlines()))
    net = sum(r.get("reserved_usd", 0) for r in records)
    print(
        "net incl holds",
        round(net, 4),
        "closed incl carry",
        round(7.8 + sum(r.get("estimated_usd", 0) for r in records), 4),
    )


if __name__ == "__main__":
    harvest(Path(sys.argv[1]))
