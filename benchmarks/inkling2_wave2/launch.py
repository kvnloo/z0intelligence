"""Reserve the full Spot lifetime before submitting one frozen dev worker."""

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path


def launch(root, name, zone, arm, panel, batch, cap):
    if zone not in (
        "us-central1-a",
        "us-central1-b",
        "us-central1-c",
        "us-east1-b",
        "us-west1-b",
    ) or not re.fullmatch("z0tq-w2-eval-[a-z0-9-]{1,30}", name):
        raise ValueError("scope")
    locked = arm.startswith("Locked")
    if locked:
        from sealed import verify

        verify(root, name, arm, panel, batch, cap)
    elif panel not in {
        "db3605b43a452fb60ac8c96b56c9156bb38f69d17d5fcd3a3bf9fa1ac7357718",
        "2a3130b42eb5d53fa00df384afe909e30f4a287925e526ac2a31c9ba39b9fbb8",
        "2dc001c3cc4a217993ce9754dcec165dd7096d903984540a65ac9426fb9128e3",
        "8ec3ccdd934d269d137b1d51efe8df3db88c3e23a70a19d5321975c122e0c4e3",
        "4462e510a4b63fa4bb15a942d6c6af73aca59da1ca3ca638320c00d2c540eaa5",
        "b4f28fe2a7bf13c4a6fe301d95b20e79aca78820625ad5ee2b186c34d6ca6772",
        "f2a272571df8e589213e906bc97fd353873eb01d0e2a90542cca40a385a18584",
        "9d64b0efcb8f191381baa41e3dd77ae6e8d12d56d24d9415211c66bd30fb3356",
        "aa0fc910124a7913d1d00f4ca0506641897c60b0209e24facf064d118282e627",
        "f2ccc789556e5b669b5690ead70de2f11e2437132e2475bdb21f6935bbc8a12a",
    }:
        raise ValueError("unknown dev panel")
    rate = 1.30 if arm in ("V0", "LockedV0") else 2.60
    machine = "a2-highgpu-1g" if rate == 1.30 else "a2-highgpu-2g"
    script = root / (name + ".sh")
    digest = subprocess.check_output(
        [
            sys.executable,
            str(Path(__file__).with_name("package.py")),
            name,
            str(root),
            arm,
            panel,
            batch,
            cap,
        ],
        text=True,
    ).strip()
    if hashlib.sha256(script.read_bytes()).hexdigest() != digest:
        raise ValueError("package changed")
    with (root / "spend_wave2.jsonl").open("r+") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        records = list(map(json.loads, file))
        if records[0]["reserved_usd"] != 7.8 or any(
            r.get("name") == name for r in records
        ):
            raise ValueError("invalid ledger or reused name")
        total = sum(r.get("reserved_usd", 0) for r in records)
        if total < 7.8 or total + rate * 2 > 60:
            raise ValueError("budget")

        def log(event, amount):
            row = {
                "ts": dt.datetime.now(dt.UTC).isoformat(),
                "name": name,
                "zone": zone,
                "event": event,
                "rate": rate,
                "reserved_usd": amount,
                "sha256": digest,
                "arm": arm,
                "panel": panel,
            }
            print(json.dumps(row), file=file, flush=True)
            os.fsync(file.fileno())
            print(row, flush=True)

        if locked:
            from sealed import consume

            consume(root, arm, digest)
        log("reserve", rate * 2)
        subprocess.run(
            [
                "gcloud",
                "compute",
                "instances",
                "create",
                name,
                "--project=kraj-gpu-credits",
                "--zone=" + zone,
                "--machine-type=" + machine,
                "--provisioning-model=SPOT",
                "--instance-termination-action=DELETE",
                "--maintenance-policy=TERMINATE",
                "--max-run-duration=7200s",
                "--boot-disk-type=pd-balanced",
                "--boot-disk-auto-delete",
                "--boot-disk-size=180GB",
                "--image=gpu-slm-golden-v1",
                "--image-project=kraj-gpu-credits",
                "--labels=z0int_queue=1,owner=astra",
                "--scopes=storage-rw",
                "--metadata-from-file=startup-script=" + str(script),
                "--format=value(name,status)",
            ],
            check=True,
            timeout=180,
        )
        log("create", 0)


if __name__ == "__main__":
    launch(Path(sys.argv[1]), *sys.argv[2:])
