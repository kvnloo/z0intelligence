import json
import subprocess
from pathlib import Path

import pytest

from z0int.training.gcp_runner import (
    inventory,
    launch_mirror,
    mirror_bucket,
    plans,
    spend,
    startup,
    tpu_plan,
)
from z0int.training.registry import get_model_spec


def test_fleet_smoke(tmp_path):
    o = pytest.importorskip("octave")
    from z0int.training import gcp_runner
    from z0int.training.gcp_runner import launch_smoke
    from z0int.training.queue import apply, digest

    panel = tmp_path / "dev.jsonl"
    panel.write_text('{"id":"val"}\n')
    mirror = tmp_path / "manifest.json"
    mirror.write_text("{}")
    packet = tmp_path / "study.json"
    packet.write_text(
        json.dumps(
            {
                "splits": {s.value: {s.value: s.value} for s in o.EvalSplit},
                "accuracy_floor": 1,
                "mirror_sha256": digest(mirror),
                "worker_sha": digest(
                    Path(gcp_runner.__file__).parent / "workers/inkling2_worker.py"
                ),
            }
        )
    )
    apply(
        tmp_path,
        "add",
        "unit",
        execute=True,
        model="inkling_2_mini",
        prereg=packet,
        sha=digest(packet),
        datasets=[panel],
    )
    apply(tmp_path, "step", "unit", execute=True)
    job = apply(tmp_path, "step", "unit", execute=True)
    cmd = launch_smoke(tmp_path, "demo", "us-central1-a", job, mirror)
    assert "--machine-type=a2-highgpu-2g" in cmd
    assert not (tmp_path / "spend.jsonl").exists()
    mirror.write_text("changed")
    with pytest.raises(ValueError, match="unfrozen"):
        launch_smoke(tmp_path, "demo", "us-central1-a", job, mirror, True)


def test_silent_pipe_progress(tmp_path, monkeypatch):
    import sys

    from z0int.training import guard

    monkeypatch.setitem(sys.modules, "guard", guard)
    from z0int.training.workers import mirror_hf

    source = tmp_path / "source"
    source.write_bytes(b"x" * (8388608 + 1))
    output = tmp_path / "output"
    pulse = tmp_path / "heartbeat"
    consumer = tmp_path / "consumer.py"
    consumer.write_text(
        "import sys, pathlib\npathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())\n"
    )
    popen = subprocess.Popen

    def silent(argv, **kwargs):
        assert argv[-3:] == ["--if-generation-match=0", "-", "gs://example/test"]
        return popen([sys.executable, consumer, output], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", silent)
    mirror_hf.stream_upload(source, "gs://example/test", pulse)
    assert pulse.exists() and output.read_bytes() == source.read_bytes()


def test_spot(tmp_path):
    spec = get_model_spec("inkling_2_mini", tmp_path)
    cmds = list(plans(spec, "example", ["zone-a", "zone-b"], "unit", "boot.sh"))
    assert len(cmds) == 4
    assert all(
        "--instance-termination-action=DELETE" in c and "--provisioning-model=SPOT" in c
        for c in cmds
    )
    script = startup(["python", "worker.py"], "gs://example/z0int-training-queue/test")
    subprocess.run(["bash", "-n"], input=script, text=True, check=True)


def test_reserve(tmp_path):
    spend(tmp_path, "first", "reserve", 30)
    spend(tmp_path, "first", "create")
    spend(tmp_path, "first", "delete")
    for amount in (30, 99, -1, "NaN"):
        with pytest.raises(ValueError):
            spend(tmp_path, "second", "reserve", amount)


def test_mirror_and_tpu(tmp_path):
    spec = get_model_spec("inkling_2_mini", tmp_path)
    assert mirror_bucket("demo", "us-west1-b") == "gs://demo-mirror-us-west1"
    assert mirror_bucket("demo", "us-east5-b") == "gs://demo-phase0"
    cmd = launch_mirror(tmp_path, "demo", "us-central1-a", "unit", [spec])
    assert "--machine-type=e2-standard-8" in cmd and not list(tmp_path.iterdir())
    create, ssh, delete = tpu_plan(
        spec,
        "demo",
        "us-central1-a",
        "z0tq-unit",
        "v5litepod-8:spot",
        "v2-alpha-tpuv5-lite",
        ["true"],
    )
    assert "--spot" in create and "ssh" in ssh and "--async" in delete
    assert "tpu-vm" in inventory("demo")[-1]
