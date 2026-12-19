"""Single-host journal. queue.jsonl is authoritative; views are rebuildable."""

import hashlib
import json
import re
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path

from .guard import verify_packet
from .policy import decide_next_jobs
from .registry import (
    atomic,
    get_model_spec,
    locked,
    root,
    validate_accelerator_for_model,
)

NEXT = {
    "rung1_smoke": "rung2_probe",
    "rung3_train": "eval_dev",
    "eval_dev": "gate_decision",
    "promote_canary": "eval_sealed",
    "eval_sealed": "done",
}
SCHEMA = "z0int.train_receipt.v1"


def history(directory):
    path = directory / "queue.jsonl"
    return (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )


def snapshot(events):
    return {e["id"]: e for e in events}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def apply(
    directory,
    operation,
    job_id,
    *,
    execute=False,
    model=None,
    accelerator=None,
    prereg=None,
    sha=None,
    datasets=(),
    receipt=None,
):
    directory = root(directory)
    if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,62}", job_id):
        raise ValueError("invalid job id")
    with locked(directory) if execute else nullcontext():
        events = history(directory)
        jobs = snapshot(events)
        if operation == "add":
            if not prereg or not sha:
                raise ValueError("preregistration and digest required")
            if job_id in jobs:
                raise ValueError("duplicate job")
            spec = get_model_spec(model, directory)
            accelerator = accelerator or spec.allowed_accelerators[0]
            validate_accelerator_for_model(spec, accelerator)
            verify_packet(prereg, sha, datasets)
            job = {
                "id": job_id,
                "stage": "queued",
                "spec": asdict(spec),
                "accelerator": accelerator,
                "prereg": str(Path(prereg).resolve()),
                "sha": sha,
                "inputs": {str(Path(p).resolve()): digest(p) for p in datasets},
            }
        else:
            job = jobs[job_id].copy()
            stage = job["stage"]
            if stage in ("halt_killed", "done", "cancelled"):
                raise ValueError("terminal job")
            if operation == "cancel":
                job["stage"] = "cancelled"
            else:
                packet = verify_packet(job["prereg"], job["sha"], job["inputs"])
                if any(digest(p) != sha256 for p, sha256 in job["inputs"].items()):
                    raise ValueError("dataset drift")
                if operation == "step" and stage in ("queued", "rung0_firewall"):
                    job["stage"] = (
                        "rung0_firewall" if stage == "queued" else "rung1_smoke"
                    )
                elif operation == "record" and stage in (*NEXT, "rung2_probe"):
                    expected = {
                        "schema": SCHEMA,
                        "id": job_id,
                        "stage": stage,
                        "sha": job["sha"],
                        "revision": job["spec"]["revision"],
                    }
                    if (
                        "receipt" in job
                        or not receipt
                        or any(receipt.get(k) != v for k, v in expected.items())
                    ):
                        raise ValueError("duplicate or foreign receipt")
                    if type(receipt.get("ok")) is not bool:
                        raise ValueError("missing outcome")
                    job["receipt"] = receipt
                    if not receipt["ok"]:
                        job["stage"] = "halt_killed"
                    elif stage == "eval_dev":
                        job["stage"] = "gate_decision"
                elif operation == "decide" and stage in (
                    "rung2_probe",
                    "gate_decision",
                ):
                    decision = decide_next_jobs(job.pop("receipt"), packet["policy"])
                    job["decision"] = decision
                    job["stage"] = decision["action"]
                    if stage == "gate_decision" and decision.get("recipe") not in (
                        None,
                        job["recipe"],
                    ):
                        raise ValueError("winner changed")
                elif operation == "step" and stage == "enqueue_followup":
                    job.update(stage="rung3_train", recipe=job["decision"]["recipe"])
                elif operation == "step" and stage in NEXT and "receipt" in job:
                    if stage == "promote_canary":
                        sealed = packet.get("sealed_sha", "")
                        consumed = any(e.get("sealed") == sealed for e in events)
                        if not re.fullmatch("[0-9a-f]{64}", sealed) or consumed:
                            raise ValueError("sealed unavailable or already consumed")
                        job["sealed"] = sealed
                    job.pop("receipt")
                    job["stage"] = NEXT[stage]
                else:
                    raise ValueError("missing receipt or illegal transition")
        if execute:
            events.append(job)
            lines = "".join(json.dumps(e, allow_nan=False) + "\n" for e in events)
            atomic(directory / "queue.jsonl", lines)
            atomic(directory / "state.json", json.dumps(snapshot(events)))
            if operation == "record":
                folder = directory / "receipts"
                folder.mkdir(exist_ok=True)
                atomic(folder / f"{job_id}.{stage}.json", json.dumps(receipt))
        return job
