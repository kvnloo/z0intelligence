"""Reconcile a single finished Spot attempt with its provider timestamps."""

import datetime as dt
import fcntl
import json
import math
import re
import subprocess
import sys
from pathlib import Path


def compute(*args):
    return json.loads(
        subprocess.check_output(
            ["gcloud", "compute", *args, "--project=kraj-gpu-credits", "--format=json"],
            timeout=60,
        )
    )


def reconcile(path, name):
    if not re.fullmatch("z0tq-w2-[a-z0-9-]+", name):
        raise ValueError("scope")
    with path.open("a+") as ledger:
        fcntl.flock(ledger, fcntl.LOCK_EX)
        ledger.seek(0)
        events = [r for r in map(json.loads, ledger) if r.get("name") == name]
        if [r["event"] for r in events] == ["reserve"]:
            reservation = events[0]
            zone = reservation["zone"]
            (op,) = compute("operations", "list", f'--filter=targetLink~"/{name}$"')
            if not (
                op["targetLink"].endswith(
                    f"/projects/kraj-gpu-credits/zones/{zone}/instances/{name}"
                )
                and op["operationType"] == "insert"
                and op["status"] == "DONE"
                and [e["code"] for e in op["error"]["errors"]]
                in (
                    ["QUOTA_EXCEEDED"],
                    ["ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS"],
                    ["ZONE_RESOURCE_POOL_EXHAUSTED"],
                )
            ):
                raise ValueError("not a confirmed capacity rejection")
            for _ in range(2):
                for resource in ("instances", "disks"):
                    if compute(resource, "list", f"--filter=name={name}"):
                        raise ValueError("still present")
            event = {
                "ts": dt.datetime.now(dt.UTC).isoformat(),
                "name": name,
                "zone": zone,
                "event": "capacity_rejected",
                "code": op["error"]["errors"][0]["code"],
                "reserved_usd": -reservation["reserved_usd"],
                "estimated_usd": 0,
                "ops": [op["name"]],
            }
            print(json.dumps(event), file=ledger)
            print(event)
            return
        if [r["event"] for r in events] != ["reserve", "create"]:
            raise ValueError("unexpected lifecycle")
        reservation = events[0]
        zone = reservation["zone"]
        ops = compute("operations", "list", f'--filter=targetLink~"/{name}$"')
        matched = {}
        for op in ops:
            if not op["targetLink"].endswith(
                f"/projects/kraj-gpu-credits/zones/{zone}/instances/{name}"
            ):
                continue
            kind = op["operationType"]
            if kind not in (
                "insert",
                "delete",
                "compute.instances.preempted",
                "compute.instances.guestTerminate",
                "compute.instances.terminateOnHostMaintenance",
            ):
                continue
            if kind in matched or "error" in op or op["status"] != "DONE":
                raise ValueError("ambiguous receipt")
            matched[kind] = op
        print(list(matched))
        start = matched["insert"]
        interrupted = "delete" not in matched
        end = matched["compute.instances.preempted" if interrupted else "delete"]
        if not start.get("targetId") or start["targetId"] != end["targetId"]:
            raise ValueError("instance identity")
        for _ in range(2):
            for resource in ("instances", "disks"):
                if compute(resource, "list", f"--filter=name={name}"):
                    raise ValueError("still present")
        duration = (
            dt.datetime.fromisoformat(end["endTime"])
            - dt.datetime.fromisoformat(start["insertTime"])
        ).total_seconds()
        if duration <= 0:
            raise ValueError("invalid span")
        estimate = (
            math.ceil(max(60, duration) * reservation["rate"] / 3600 * 10000) / 10000
        )
        event = {
            "ts": dt.datetime.now(dt.UTC).isoformat(),
            "event": "preempted" if interrupted else "delete",
            "name": name,
            "zone": zone,
            "rate": reservation["rate"],
            "seconds": duration,
            "span_usd": estimate,
            "estimated_usd": reservation["reserved_usd"] if interrupted else estimate,
            "reserved_usd": 0
            if interrupted
            else round(estimate - reservation["reserved_usd"], 4),
            "ops": [start["name"], end["name"]],
        }
        print(json.dumps(event), file=ledger)
        print(event)


if __name__ == "__main__":
    reconcile(Path(sys.argv[1]), sys.argv[2])
