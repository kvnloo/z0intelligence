import subprocess
from pathlib import Path

import pytest

from z0int.training.cli import main
from z0int.training.workers.sweep import schedule, trim


def test_disjoint_abba():
    control, sweep = schedule()
    assert [row[0] for row in control] == ["A", "B", "B", "A"]
    assert len({r[-1] for r in control}) == 4
    assert [(p, e) for _, p, e, _ in sweep[:8]] == [
        (p, e) for p in (1, 2, 3, 5) for e in (None, 0.0)
    ]
    assert sweep[8:] == list(reversed(sweep[:8]))
    assert trim([12, 34, 9, 9], [9]) == [12, 34, 9]
    assert trim([1, 2], [9]) == [1, 2]


def test_reject_device_mismatch(tmp_path):
    with pytest.raises(SystemExit) as err:
        main(
            [
                "fleet",
                "sweep",
                "--count",
                "1",
                "--project",
                "example",
                "--id",
                "ab",
                "--zone",
                "us-central1-a",
                "--state-dir",
                str(tmp_path),
            ]
        )
    assert err.value.code == 2
    assert not list(tmp_path.iterdir())


def test_guest_failure_reaches_host(monkeypatch):
    from z0int.training.gcp_runner import monitor

    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kw: b"[]")

    def missing(cmd, **kw):
        assert kw["check"] and cmd[4].endswith("/success")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(subprocess.CalledProcessError):
        monitor("example", "z0tq-trial", "gs://example/z0tq-trial", attempts=1)


def test_launcher_exit(tmp_path, monkeypatch):
    tool = tmp_path / "z0int"
    tool.write_text("#!/bin/sh\nexit 23\n")
    tool.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert (
        subprocess.run(
            [
                "/bin/bash",
                str(Path("scripts/inkling-sweep.sh")),
                "a",
                "b",
                "c",
                "d",
                "e",
            ],
            check=False,
        ).returncode
        == 23
    )
