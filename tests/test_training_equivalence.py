from itertools import product

import pytest

from z0int.training.equivalence import ACTIONS, FIELDS, State, compile_table, shadow


@pytest.mark.parametrize("action", ACTIONS)
def test_shadow(action):
    versions = {"policy": "v1", "source": "a"}
    plan = compile_table(action, versions)
    for bits in product((False, True), repeat=len(FIELDS)):
        state = State(*bits)
        assert shadow(plan, action, state, versions, fresh=True) == state.incumbent(
            action
        )
        assert shadow(plan, action, state, versions, fresh=False) is None
        assert (
            shadow(plan, action, state, dict(versions, policy="v2"), fresh=True) is None
        )
        assert shadow(plan, "unseen", state, versions, fresh=True) is None
    for pair in plan["counterexamples"]:
        assert all(pair["left"][k] == pair["right"][k] for k in pair["fields"])
        assert [
            State(**pair[side]).incumbent(action) for side in ("left", "right")
        ] == pair["labels"]
        assert len(set(pair["labels"])) == 2
    if action == "commit_local":
        assert plan["fields"] == ["default", "dirty", "blocked"]
    with pytest.raises(ValueError):
        State(*([1] * len(FIELDS)))
