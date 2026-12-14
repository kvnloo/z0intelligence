import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.inkling2_wave2 import panels


def test_frozen_sources():
    from benchmarks.inkling2_wave2.sealed import LOCK, sha

    assert sha(LOCK) == LOCK.with_suffix(".sha256").read_text().strip()
    spec = json.loads(LOCK.read_bytes())
    for path, digest in spec["sources"].items():
        assert sha(LOCK.parent / path) == digest, path


def test_run_once(tmp_path, monkeypatch):
    from benchmarks.inkling2_wave2 import sealed

    lock = tmp_path / "lock"
    lock.write_text("registered")
    monkeypatch.setattr(sealed, "LOCK", lock)
    sealed.consume(tmp_path, "LockedI0", "first")
    with pytest.raises(FileExistsError):
        sealed.consume(tmp_path, "LockedI0", "second")
    assert (tmp_path / "SEALED_LAUNCHED.LockedI0").read_text().endswith(" first\n")


def test_unfenced():
    from benchmarks.inkling2_wave2.extraction import unfenced

    ref = {"prompt": "def f(x):\n", "entry_point": "f"}
    assert unfenced("    return x\n", ref) == "def f(x):\n    return x"
    assert unfenced("def f(x): return x", ref) == "def f(x): return x"
    assert unfenced("```python\nreturn x\n```", ref) is None


def test_local_scorers(monkeypatch):
    if not os.getenv("W2_ITEMS"):
        pytest.skip("set W2_ITEMS for the frozen local grader")
    from benchmarks.inkling2_wave2.extraction import unfenced
    from benchmarks.inkling2_wave2.wasi_grade import runner

    monkeypatch.syspath_prepend(str(Path(os.environ["W2_ITEMS"]).parent / "harness"))
    import score_arm1

    for answer in ("C", "A"):
        result = score_arm1.score(
            {"bench": "gpqa", "text": "</think>Answer: C"}, {"answer": answer}
        )
        assert result["correct"] == (answer == "C")
    run = runner(Path(os.environ["W2_TRAIN"]).parent / "cpython-w2")
    for body, ok in [("    return x", True), ("return x+1", False)]:
        code = unfenced(body, {"prompt": "def f(x):", "entry_point": "f"})
        assert (run(code + "\nassert f(2)==2")[0] == 0) == ok


def test_real_admission():
    if not os.getenv("W2_ITEMS"):
        pytest.skip("set W2_ITEMS and W2_TRAIN for local ID admission")
    root = Path(os.environ["W2_ITEMS"])
    raw = Path(os.environ["W2_TRAIN"]).read_bytes()
    assert (
        hashlib.sha256(raw).hexdigest()
        == "61f41671bc3a0b5acda44f94e80f6b15aed9e9d41a956e4282102d303dc35e9f"
    )
    ids = [json.loads(line)["item_id"] for line in raw.splitlines()]
    assert len(ids) == len(set(ids)) == 24
    report = panels.admit(root, ids)
    assert report["ifeval"]["role"] == "repeated guard"
    for name, count in {"aime2026": 30, "lcb_test6": 175, "gpqa": 198}.items():
        assert report[name]["n"] == count
        with (root / f"{name}.jsonl").open() as f:
            collision = json.loads(next(f))["item_id"]
        with pytest.raises(ValueError, match="training overlap"):
            panels.admit(root, [*ids, collision])


def test_probe_package(tmp_path):
    script = Path(panels.__file__).with_name("package.py")
    name = "z0tq-w2-eval-test"
    cmd = [sys.executable, str(script), name, str(tmp_path)]
    subprocess.run(cmd, check=True)
    body = (tmp_path / (name + ".sh")).read_text()
    for required in (
        "/wave2/" + name,
        "timeout -k 10 6900",
        ">= 240",
        "poweroff",
        "SECONDS+75",
        "flush || flush",
        "trap stop EXIT TERM",
    ):
        assert required in body
    assert "refs/" not in body
    assert not any(b in body for b in panels.SEALED)
    for invalid in (name, "other", "z0tq-w2-eval-../bad"):
        cmd[2] = invalid
        assert subprocess.run(cmd, check=False).returncode != 0


def test_sample_keys_and_overlap(tmp_path, monkeypatch):
    monkeypatch.setattr(panels, "DEV", {"dev": 1})
    monkeypatch.setattr(panels, "GUARD", {})
    monkeypatch.setattr(panels, "SEALED", {"aime2026": 1})
    dev = tmp_path / "dev.jsonl"
    dev.write_text('{"item_id":"d"}\n')
    sealed = tmp_path / "aime2026.jsonl"
    sealed.write_text("".join(f'{{"item_id":"s","sample":{i}}}\n' for i in range(4)))
    assert panels.admit(tmp_path)["aime2026"]["n"] == 1
    with pytest.raises(ValueError, match="training overlap"):
        panels.admit(tmp_path, ["s"])
    dev.write_text('{"item_id":"s"}\n')
    with pytest.raises(ValueError, match="duplicate or overlap"):
        panels.admit(tmp_path)
    sealed.write_text('{"item_id":"s"}\n' * 4)
    with pytest.raises(ValueError, match="sample keys"):
        panels.admit(tmp_path)
