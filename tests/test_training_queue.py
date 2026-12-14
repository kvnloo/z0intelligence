import json
from functools import partial

import pytest

from z0int.cli import main
from z0int.training.queue import SCHEMA, apply, digest


def test_cli(tmp_path):
    directory = tmp_path / "state"
    assert (
        main(["train", "queue", "status", "--state-dir", str(directory), "--dry-run"])
        == 0
    )
    assert not directory.exists()


def test_ladder(tmp_path):
    packet = tmp_path / "packet"
    packet.write_text(
        json.dumps(
            {
                "policy": {"n": 10, "comparisons": 1, "remaining_usd": 5},
                "sealed_sha": "a" * 64,
            }
        )
    )
    act = partial(apply, tmp_path, job_id="run", execute=True)
    job = act("add", model="inkling_2_mini", prereg=packet, sha=digest(packet))
    assert act("step")["stage"] == "rung0_firewall"
    assert act("step")["stage"] == "rung1_smoke"
    with pytest.raises(ValueError):
        act("step")

    def record(stage, **kw):
        row = dict(
            schema=SCHEMA,
            id="run",
            stage=stage,
            revision=job["spec"]["revision"],
            sha=job["sha"],
            ok=True,
            **kw,
        )
        act("record", receipt=row)
        with pytest.raises(ValueError):
            act("record", receipt=row)

    record("rung1_smoke")
    assert act("step")["stage"] == "rung2_probe"
    a = dict.fromkeys(map(str, range(10)), 0)
    arm = {
        "baseline": a,
        "repeat": a,
        "candidate": dict.fromkeys(a, 1),
        "canary_delta": 0,
        "pass8_delta": 0,
        "recipe": "sft_lora",
        "cost_usd": 1,
    }
    evidence = {"seed_a": 1, "seed_b": 2, "arms": [arm]}
    record("rung2_probe", **evidence)
    assert act("decide")["stage"] == "enqueue_followup"
    assert act("step")["stage"] == "rung3_train"
    record("rung3_train")
    assert act("step")["stage"] == "eval_dev"
    record("eval_dev", **evidence)
    assert act("decide")["stage"] == "promote_canary"
    record("promote_canary")
    assert act("step")["stage"] == "eval_sealed"
    record("eval_sealed")
    assert act("step")["stage"] == "done"
    with pytest.raises(ValueError):
        act("step")
