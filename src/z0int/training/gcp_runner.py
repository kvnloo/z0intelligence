"""Spot lifecycle and conservative reservations. Never delete by prefix."""

import hashlib
import json
import re
import shlex
import subprocess
import time
from decimal import Decimal
from pathlib import Path

from .guard import assert_training_clean
from .registry import atomic, locked, root, validate_accelerator_for_model


def spend(directory, name, event, worst_usd=None):
    directory = root(directory)
    with locked(directory):
        path = directory / "spend.jsonl"
        text = path.read_text() if path.exists() else ""
        rows = [json.loads(s) for s in text.splitlines()]
        previous = {r["name"]: r["event"] for r in rows}.get(name)
        if event not in {
            None: ("reserve",),
            "reserve": ("create", "rejected"),
            "create": ("delete",),
        }.get(previous, ()):
            raise ValueError("unexpected spend event")
        cost = Decimal(str(worst_usd)) if event == "reserve" else Decimal(0)
        # Keep even terminated reservations charged until independent reconciliation.
        if event == "reserve" and (
            not cost.is_finite()
            or cost <= 0
            or cost + sum(Decimal(r["usd"]) for r in rows) >= 60
        ):
            raise ValueError("invalid amount or soft stop")
        atomic(
            path,
            text + json.dumps({"name": name, "event": event, "usd": str(cost)}) + "\n",
        )


def inventory(project):
    return [
        [
            "gcloud",
            "compute",
            kind,
            "list",
            "--project=" + project,
            "--filter=name~^z0tq-",
            "--format=json",
        ]
        for kind in ("instances", "disks")
    ] + [
        [
            "gcloud",
            "compute",
            "tpus",
            "tpu-vm",
            "list",
            "--zone=-",
            "--project=" + project,
            "--filter=name~z0tq-",
            "--format=json",
        ]
    ]


def mirror_bucket(project, zone):
    region = zone.rsplit("-", 1)[0]
    suffix = (
        "mirror-" + region
        if region in {"us-central1", "us-west1", "europe-west4"}
        else "phase0"
    )
    uri = f"gs://{project}-{suffix}"
    assert_training_clean(gcs_uris=[uri])
    return uri


def tpu_plan(spec, project, zone, name, tier, runtime, command):
    validate_accelerator_for_model(spec, tier)
    if not tier.startswith("v5litepod-") or not re.fullmatch("z0tq-[a-z0-9-]+", name):
        raise ValueError("invalid TPU plan")
    prefix = ["gcloud", "compute", "tpus", "tpu-vm"]
    flags = [name, "--project=" + project, "--zone=" + zone]
    return [
        prefix
        + [
            "create",
            *flags,
            "--spot",
            "--version=" + runtime,
            "--accelerator-type=" + tier.split(":")[0],
            "--labels=z0int_queue=1,owner=astra,model=" + spec.name.replace("_", "-"),
        ],
        prefix + ["ssh", *flags, "--command=" + shlex.join(command)],
        prefix + ["delete", *flags, "--async", "--quiet"],
    ]


def plans(spec, project, zones, suffix, script, seconds=3600):
    if (
        not re.fullmatch("[a-z0-9][a-z0-9-]{0,49}[a-z0-9]", suffix)
        or not 300 <= seconds <= 3600
    ):
        raise ValueError("invalid instance or fuse")
    for tier in spec.allowed_accelerators:
        validate_accelerator_for_model(spec, tier)
        machine = tier.split(":")[0]
        if machine.startswith("v5"):
            continue  # TPU API cannot enforce this GCE termination contract.
        for zone in zones:
            yield [
                "gcloud",
                "compute",
                "instances",
                "create",
                "z0tq-" + suffix,
                "--project=" + project,
                "--zone=" + zone,
                "--machine-type=" + machine,
                "--provisioning-model=SPOT",
                "--instance-termination-action=DELETE",
                "--maintenance-policy=TERMINATE",
                f"--max-run-duration={seconds}s",
                "--boot-disk-type=pd-balanced",
                "--boot-disk-auto-delete",
                "--image-family=gpu-slm-golden",
                "--image-project=" + project,
                "--labels=z0int_queue=1,owner=astra,model="
                + spec.name.replace("_", "-"),
                "--metadata-from-file=startup-script=" + str(script),
            ]


def startup(argv, destination, seconds=3600, files=()):
    assert_training_clean(gcs_uris=[destination])
    if (
        not re.fullmatch(
            "gs://[a-z0-9.-]+/z0int-training-queue/[a-z0-9_-]+", destination
        )
        or not 300 <= seconds <= 3600
    ):
        raise ValueError("invalid destination or fuse")
    payload = ""
    for file in files:
        if not re.fullmatch(r"[a-z0-9_]+\.py", file.name):
            raise ValueError("invalid worker name")
        payload += (
            f"cat > /run/z0tq/{file.name} <<'Z0FILE'\n{file.read_text()}\nZ0FILE\n"
        )
    return f"""#!/bin/bash
set -eu
mkdir -p /run/z0tq /var/lib/z0tq
{payload}
export HEARTBEAT=/run/z0tq/heartbeat
touch "$HEARTBEAT"
flush() {{ timeout 45 gcloud storage rsync --recursive /var/lib/z0tq {destination}; }}
stop() {{ trap - TERM EXIT; kill -TERM "$pid" || true; flush || true; poweroff; }}
timeout -k 20 {seconds - 90} {shlex.join(argv)} > /var/lib/z0tq/worker.log 2>&1 &
pid=$!
trap stop TERM EXIT
while kill -0 "$pid" 2>/dev/null; do
  sleep 30
  if (( $(date +%s) - $(stat -c %Y "$HEARTBEAT") >= 240 )); then
    touch /var/lib/z0tq/stale-heartbeat
    exit 1
  fi
  if (( SECONDS >= 120 )); then flush; SECONDS=0; fi
done
wait "$pid"
touch /var/lib/z0tq/success
"""


def launch_mirror(directory, project, zone, suffix, specs, execute=False):
    bucket = mirror_bucket(project, zone)
    if not bucket.endswith("-mirror-us-central1"):
        raise ValueError("primary mirror only")
    pins = {s.repo: s.revision for s in specs}
    assert_training_clean(dataset_ids=pins, gcs_uris=[bucket])
    directory = root(directory)
    name = "z0tq-mirror-" + suffix
    script = directory / (name + ".sh")
    seconds = 3600
    cmd = next(plans(specs[0], project, [zone], "mirror-" + suffix, script, seconds))
    cmd[7] = "--machine-type=e2-standard-8"
    cmd += ["--scopes=storage-rw", "--boot-disk-size=180GB", "--format=json"]
    dest = bucket + "/z0int-training-queue/" + name
    if not execute:
        return cmd
    here = Path(__file__).parent
    body = startup(
        ["python3", "/run/z0tq/mirror_hf.py", bucket, json.dumps(pins)],
        dest,
        seconds,
        [here / "guard.py", here / "workers/mirror_hf.py"],
    )
    return submit(directory, cmd, script, body, dest, "1.00")


def submit(directory, cmd, script, body, dest, reservation):
    name = cmd[4]
    subprocess.run(["bash", "-n"], input=body, text=True, check=True, timeout=5)
    spend(directory, name, "reserve", reservation)
    atomic(script, body)
    start = time.monotonic()
    subprocess.run(cmd, check=True, timeout=180, stdout=subprocess.DEVNULL)
    spend(directory, name, "create")
    return {"name": name, "dest": dest, "create_seconds": time.monotonic() - start}


def launch_smoke(directory, project, zone, job, manifest, execute=False):
    from .guard import verify_packet
    from .octave_bridge import load, study
    from .queue import digest
    from .registry import ModelSpec

    if job["stage"] != "rung1_smoke" or "receipt" in job:
        raise ValueError("expected pending smoke")
    packet = verify_packet(job["prereg"], job["sha"], job["inputs"])
    if not job["inputs"] or any(digest(k) != v for k, v in job["inputs"].items()):
        raise ValueError("missing or changed inputs")
    spec = ModelSpec(**job["spec"])
    options = study(load(), packet)
    if (
        spec.name != "inkling_2_mini"
        or not options["cutlist"].check(json.dumps(job)).passed
    ):
        raise ValueError("smoke admission failed")
    tier = job["accelerator"]
    seconds, reservation = {
        "a2-highgpu-2g:spot": (1200, "1.60"),
        "a2-highgpu-4g:spot": (1800, "3.40"),
    }[tier]
    bucket = mirror_bucket(project, zone)
    source = f"{bucket}/hf/{spec.repo}/{spec.revision}"
    suffix = "smoke-" + job["id"]
    dest = bucket + "/z0int-training-queue/z0tq-" + suffix
    assert_training_clean(gcs_uris=[source, dest], paths=[manifest])
    raw = manifest.read_bytes()
    if hashlib.sha256(raw).hexdigest() != packet["mirror_sha256"]:
        raise ValueError("unfrozen mirror")
    script = directory / (suffix + ".sh")
    cmd = next(
        c
        for c in plans(spec, project, [zone], suffix, script, seconds)
        if "--machine-type=" + tier.split(":")[0] in c
    )
    cmd += ["--scopes=storage-rw", "--boot-disk-size=180GB", "--format=json"]
    here = Path(__file__).parent
    if digest(here / "workers/inkling2_worker.py") != packet["worker_sha"]:
        raise ValueError("smoke worker changed")
    body = startup(
        [
            "/opt/slm-venv/bin/python",
            "-u",
            "/run/z0tq/inkling2_worker.py",
            source,
            dest,
            packet["mirror_sha256"],
        ],
        dest,
        seconds,
        [
            here / "guard.py",
            here / "workers/checkpoint.py",
            here / "workers/inkling2_worker.py",
        ],
    )
    if not execute:
        return cmd
    if (
        subprocess.check_output(
            ["gcloud", "storage", "cat", source + "/SHA256.json"], timeout=20
        )
        != raw
    ):
        raise ValueError("remote manifest changed")
    return submit(directory, cmd, script, body, dest, reservation)


def launch_sweep(directory, args):
    from .guard import verify_packet
    from .octave_bridge import load, study
    from .queue import digest
    from .registry import get_model_spec

    if args.count != 2 or not re.fullmatch("us-central1-[abcf]", args.zone):
        raise ValueError("sweep requires two co-located A100s")
    if not args.prereg or not args.sha or args.dataset or args.file:
        raise ValueError("provide only a pinned dev preregistration")
    packet = verify_packet(args.prereg, args.sha)
    options = study(load(args.octave_path), packet)
    prompts = packet["prompts"]
    if (
        not prompts
        or not options["cutlist"].check(json.dumps(packet)).passed
        or {k: hashlib.sha256(q.encode()).hexdigest() for k, q in prompts.items()}
        != packet["splits"]["val"]
    ):
        raise ValueError("invalid dev panel")
    bucket = mirror_bucket(args.project, args.zone)
    suffix = "sweep-" + args.id
    name = "z0tq-" + suffix
    dest = bucket + "/z0int-training-queue/" + name
    script = directory / (name + ".sh")
    models = []
    for key in ("mini", "varloop"):
        spec = get_model_spec("inkling_2_" + key, directory)
        source = f"{bucket}/hf/{spec.repo}/{spec.revision}"
        assert_training_clean(gcs_uris=[source, dest])
        pin = packet["mirrors"][key]
        if spec.revision != pin["revision"] or not re.fullmatch(
            "[0-9a-f]{64}", pin["manifest"]
        ):
            raise ValueError("mirror pin")
        models.append((source, pin["manifest"]))
        validate_accelerator_for_model(spec, "a2-highgpu-2g:spot")
    cmd = next(
        c
        for c in plans(spec, args.project, [args.zone], suffix, script)
        if "--machine-type=a2-highgpu-2g" in c
    )
    cmd[cmd.index("--image-family=gpu-slm-golden")] = "--image=gpu-slm-golden-v1"
    cmd += ["--scopes=storage-rw", "--boot-disk-size=180GB", "--format=json"]
    here = Path(__file__).parent
    files = [
        here / f for f in ("guard.py", "workers/checkpoint.py", "workers/sweep.py")
    ]
    if packet["workers"] != {f.name: digest(f) for f in files}:
        raise ValueError("worker drift")
    body = startup(
        [
            "/opt/slm-venv/bin/python",
            "-u",
            "/run/z0tq/sweep.py",
            json.dumps(prompts),
            json.dumps(models),
        ],
        dest,
        files=files,
    )
    if not args.execute:
        return cmd
    for source, manifest in models:
        raw = subprocess.check_output(
            ["gcloud", "storage", "cat", source + "/SHA256.json"], timeout=25
        )
        if hashlib.sha256(raw).hexdigest() != manifest:
            raise ValueError("mirror changed")
    if any(
        json.loads(subprocess.check_output(c, timeout=20))
        for c in inventory(args.project)
    ):
        raise ValueError("non-empty fleet")
    if digest(directory / "spend.jsonl") != packet["opening_ledger"]:
        raise ValueError("budget ledger changed")
    receipt = submit(directory, cmd, script, body, dest, "3.50")
    deadline = time.monotonic() + 3750
    while time.monotonic() < deadline:
        if monitor(args.project, name, dest) == "verified_exit":
            spend(directory, name, "delete")
            return receipt
        print("pending", name, flush=True)
    raise RuntimeError("fleet timeout; reconcile inventory before retry")


def monitor(project, name, destination, attempts=3):
    """Bound each call so the driver can heartbeat. Require a success marker, not just VM exit."""
    if not re.fullmatch(r"z0tq-[a-z0-9-]+", name) or not destination.endswith(
        "/" + name
    ):
        raise ValueError("invalid resource identity")
    assert_training_clean(gcs_uris=[destination])
    for index in range(attempts):
        if index:
            time.sleep(20)
        instances, disks = [
            json.loads(subprocess.check_output(cmd, timeout=12))
            for cmd in inventory(project)[:2]
        ]
        active = [row for row in instances if row["name"] == name]
        if not active and not any(row["name"] == name for row in disks):
            subprocess.run(
                [
                    "gcloud",
                    "storage",
                    "objects",
                    "describe",
                    destination + "/success",
                    "--format=value(size)",
                ],
                check=True,
                timeout=15,
            )
            return "verified_exit"
        if active and active[0]["status"] == "TERMINATED":
            raise RuntimeError("stopped VM requires ownership check before teardown")
    return "pending"
