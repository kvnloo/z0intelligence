import pytest

from z0int.training.policy import decide_next_jobs


@pytest.mark.parametrize(
    "change",
    [
        {"pass8_delta": -0.01},
        {"canary_delta": -0.01},
        {"cost_usd": 6},
        {"repeat": dict.fromkeys(range(10), 1)},
    ],
)
def test_veto(change):
    a = dict.fromkeys(range(10), 0)
    row = {
        "recipe": "sft_lora",
        "baseline": a,
        "repeat": a,
        "candidate": dict.fromkeys(a, 1),
        "cost_usd": 1,
        "canary_delta": 0,
        "pass8_delta": 0,
    }
    row.update(change)
    receipt = {"stage": "rung2_probe", "arms": [row], "seed_a": 1, "seed_b": 2}
    policy = {"remaining_usd": 5, "n": 10, "comparisons": 1}
    assert decide_next_jobs(receipt, policy)["action"] == "halt_killed"
    row["candidate"].pop(0)
    with pytest.raises(ValueError):
        decide_next_jobs(receipt, policy)
