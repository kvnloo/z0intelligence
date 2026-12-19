from dataclasses import replace

import pytest

from z0int.training.registry import (
    get_model_spec,
    load_training_registry,
    register_model_override,
    validate_accelerator_for_model,
)


def test_overlay(tmp_path):
    assert len(load_training_registry(tmp_path)) == 6
    base = get_model_spec("inkling_2_mini", tmp_path)
    new = replace(base, revision="a" * 40)
    register_model_override(new, tmp_path)
    assert get_model_spec(base.name, tmp_path) == new
    assert get_model_spec(base.name, tmp_path / "other") == base
    with pytest.raises(ValueError):
        replace(base, revision="main")
    with pytest.raises(ValueError):
        validate_accelerator_for_model(base, "g2-standard-8:spot")
