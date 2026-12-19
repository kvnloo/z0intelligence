"""Local mutations require --execute. gc is inventory-only."""

import argparse
import json
import os
import subprocess
from dataclasses import asdict
from pathlib import Path

from . import queue, registry
from .gcp_runner import inventory


def main(argv):
    p = argparse.ArgumentParser(prog="z0int train", description=__doc__)
    p.add_argument(
        "group", choices=["models", "queue", "receipts", "gc", "octave", "fleet"]
    )
    p.add_argument("--zone")
    p.add_argument("--count", type=int)
    p.add_argument("--octave-path", type=Path)
    p.add_argument("action", nargs="?")
    p.add_argument("--model")
    p.add_argument("--id")
    p.add_argument("--accelerator")
    p.add_argument("--prereg", type=Path)
    p.add_argument("--sha")
    p.add_argument("--dataset", type=Path, action="append", default=[])
    p.add_argument("--file", type=Path)
    p.add_argument("--state-dir", type=Path)
    p.add_argument("--project", default=os.getenv("GCP_PROJECT"))
    p.add_argument("--json", action="store_true")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    if a.count is not None and (a.group, a.action) != ("fleet", "sweep"):
        p.error("--count requires fleet sweep")
    directory = registry.root(a.state_dir)
    actions = {
        "fleet": ["mirror", "smoke", "sweep"],
        "models": ["list", "show", "check"],
        "queue": ["list", "status", "add", "step", "cancel"],
        "receipts": ["list", "record", "decide"],
        "gc": [None],
        "octave": ["init", "run", "status", "certify", "rollback"],
    }
    if a.action not in actions[a.group]:
        p.error("invalid action")
    try:
        if a.group == "octave":
            from .octave_bridge import dispatch

            result = dispatch(directory, a)
        elif a.group == "fleet":
            from .gcp_runner import launch_mirror, launch_smoke

            if not (a.project and a.zone and a.id):
                p.error("--project, --zone and --id required")
            if a.action == "sweep":
                from .gcp_runner import launch_sweep

                result = launch_sweep(directory, a)
            elif a.action == "smoke":
                if not a.file:
                    p.error("--file mirror manifest required")
                job = queue.snapshot(queue.history(directory))[a.id]
                result = launch_smoke(
                    directory, a.project, a.zone, job, a.file, a.execute
                )
            else:
                specs = [
                    registry.get_model_spec("inkling_2_" + key, directory)
                    for key in ("mini", "varloop", "dflash2")
                ]
                result = launch_mirror(
                    directory, a.project, a.zone, a.id, specs, a.execute
                )
        elif a.group == "models":
            if a.action == "list":
                result = [
                    asdict(s)
                    for s in registry.load_training_registry(directory).values()
                ]
            else:
                spec = registry.get_model_spec(a.model, directory)
                if a.action == "check":
                    registry.validate_accelerator_for_model(spec, a.accelerator)
                result = asdict(spec)
        elif a.group == "gc":
            if not a.project:
                p.error("--project required")
            commands = inventory(a.project)
            result = (
                [json.loads(subprocess.check_output(c, timeout=30)) for c in commands]
                if a.execute
                else commands
            )
        elif a.action in ("list", "status"):
            events = queue.history(directory)
            if a.group == "queue":
                result = queue.snapshot(events)
            else:
                result = [e["receipt"] for e in events if "receipt" in e]
        else:
            if not a.id or (a.action == "record" and not a.file):
                p.error("--id required; record also requires --file")
            job = queue.apply(
                directory,
                a.action,
                a.id,
                execute=a.execute,
                model=a.model,
                accelerator=a.accelerator,
                prereg=a.prereg,
                sha=a.sha,
                datasets=a.dataset,
                receipt=json.loads(a.file.read_text()) if a.file else None,
            )
            result = {"dry_run": not a.execute, "job": job}
        print(json.dumps(result, indent=2, allow_nan=False))
        return 0
    except (
        OSError,
        KeyError,
        ValueError,
        RuntimeError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        p.error(str(exc))
