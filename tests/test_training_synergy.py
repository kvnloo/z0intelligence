import pytest

from z0int.training.workers.voltron_synergy_worker import cascade, paired


def test_uncertain_or_no_survivors_only():
    calls = []

    def escalate(prompt, num_passes):
        calls.append((prompt, num_passes))
        return "B"

    rows = cascade(
        [{"id": k, "prompt": k} for k in "abc"],
        lambda p: ("A", 0.2 if p == "b" else 0.9),
        lambda p, a: p != "c",
        escalate,
        0.8,
    )
    assert calls == [("b", 3), ("c", 3)]
    score = paired({"a": "A", "b": "B", "c": "B"}, dict.fromkeys("abc", "A"), rows)
    assert score["wins"] == 2 and score["p"] == 0.5
    with pytest.raises(ValueError):
        paired({"a": "A"}, {}, rows)
