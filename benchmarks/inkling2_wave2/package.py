"""Build a bounded startup script from an explicit source allowlist only."""

import hashlib
import re
import subprocess
import sys
from pathlib import Path

name, dest, *args = sys.argv[1:]
if not re.fullmatch("z0tq-w2-eval-[a-z0-9-]{1,30}", name):
    raise ValueError("invalid prefix")
root = Path("src/z0int/training")
files = [
    root / "guard.py",
    root / "workers/inkling2_worker.py",
    Path(__file__).with_name("dev.py" if args else "probe.py"),
]
body = """#!/bin/bash
set -eu
mkdir -p /run/w2 /var/lib/w2
cd /run/w2
export HEARTBEAT=/run/w2/pulse
touch "$HEARTBEAT"
"""
if args:
    files.append(Path(__file__).with_name("experts.py"))
    if args[0] in ("Fisher", "Quant"):
        files.append(Path(__file__).with_name("fisher.py"))
    if args[0] in ("T1", "T2"):
        files.append(Path(__file__).with_name("adapt.py"))
        body += "timeout 60 gcloud storage cp gs://kraj-gpu-credits-mirror-us-central1/z0int-training-queue/wave2/dev/61f41671bc3a0b5acda44f94e80f6b15aed9e9d41a956e4282102d303dc35e9f.jsonl train.jsonl || { poweroff; exit 1; }\n"
for f in files:
    body += f"cat > {f.name} <<'PYFILE'\n{f.read_text()}\nPYFILE\n"
body += """out=/var/lib/w2
flush() { timeout 35 gcloud storage rsync --recursive "$out" gs://kraj-gpu-credits-mirror-us-central1/z0int-training-queue/wave2/NAME; }
stop() { trap - EXIT TERM; kill -TERM "$pid" || true; flush || true; poweroff; }
timeout -k 10 6900 /opt/slm-venv/bin/python -u probe.py > "$out/worker.log" 2>&1 &
pid=$!
trap stop EXIT TERM
next=60
while kill -0 "$pid" 2>/dev/null; do
  sleep 10
  if (( $(date +%s) - $(stat -c %Y "$HEARTBEAT") >= 240 )); then touch "$out/stale"; exit 1; fi
  if (( SECONDS >= next )); then next=$((SECONDS+75)); flush || flush; fi
done
wait "$pid"
touch "$out/success"
""".replace("NAME", name)
if args:
    arm, digest, size, cap = args
    if arm not in (
        "V0",
        "LockedV0",
        "LockedI0",
        "LockedIvar1",
        "I0",
        "Ivar1",
        "Ivar2",
        "Ivar3",
        "Ivar4",
        "Fisher",
        "Quant",
        "AA",
        "Rest",
        "T1",
        "T2",
    ) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("arm or panel digest")
    if not 1 <= int(size) <= 64 or not 1 <= int(cap) <= 2048:
        raise ValueError("batch or cap")
    body = body.replace("probe.py >", f"dev.py {arm} {digest} {int(size)} {int(cap)} >")
    if arm in ("V0", "LockedV0"):
        body = body.replace("/opt/slm-venv/bin/python", "/opt/vllm-venv/bin/python")
    body = body.replace(
        "out=/var/lib/w2",
        f"timeout 60 gcloud storage cp gs://kraj-gpu-credits-mirror-us-central1/z0int-training-queue/wave2/dev/{digest}.jsonl items.jsonl || {{ poweroff; exit 1; }}\nout=/var/lib/w2",
    )
subprocess.run(["bash", "-n"], input=body, text=True, check=True)
with (Path(dest) / (name + ".sh")).open("x") as f:
    f.write(body)
print(hashlib.sha256(body.encode()).hexdigest())
