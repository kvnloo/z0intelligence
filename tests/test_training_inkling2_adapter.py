import pytest

from z0int.training.adapters.inkling2 import PROJECTIONS, dense_targets, evaluation_grid
from z0int.training.registry import get_model_spec


def test_loop_protection():
    from z0int.training.workers.inkling2_worker import lr_scale

    assert [
        lr_scale(f"model.layers.{i}.self_attn.q_proj.linear") for i in range(24)
    ] == [1] * 6 + [0.6] * 12 + [1] * 4 + [0] * 2
    with pytest.raises(ValueError):
        lr_scale("model.layers.24.weight")


def test_precision_budget():
    from z0int.training.adapters.inkling2 import TAPS, mini_precision

    assert TAPS == (5, 23, 41, 48)
    errors = {i: [(4, 1, 1), (8, 2, 0)] for i in range(24)}
    errors[10] = [(4, 1, 3), (8, 2, 0)]
    plan = mini_precision(errors, 27)
    assert [i for i, bits in enumerate(plan) if bits == 8] == [10, 22, 23]
    with pytest.raises(ValueError, match="protected"):
        mini_precision(errors, 25)
    errors[22] = [(4, 1, 0)]
    with pytest.raises(ValueError, match="protected"):
        mini_precision(errors, 100)


def test_targets(tmp_path):
    names = ["model.llm.layers.0.attn." + p for p in PROJECTIONS]
    assert dense_targets(names + ["model.visual.layers.0.attn.wq_du"]) == sorted(names)
    with pytest.raises(ValueError):
        dense_targets(names[:-1])
    grid = evaluation_grid(get_model_spec("inkling_2_varloop", tmp_path))
    assert {x["num_passes"] for x in grid} == {1, 2, 3, 5}
