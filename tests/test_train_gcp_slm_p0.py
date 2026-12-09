"""Regression tests for the live GCP / TRL landmines hit while baking the orchestrator SLM."""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from z0int.orchestrator_slm import train_gcp_slm as tg  # noqa: E402


def _cfg(backend="a100"):
    args = tg.build_parser().parse_args(["--backend", backend, "--stage", "sft+grpo", "--run-id", "t1",
                                         "--project", "p", "--bucket", "gs://b"])
    return tg.resolve(args)


def test_image_family_is_live_dlvm_not_retired_cu124():
    assert tg.BACKENDS["a100"]["image_family"] == "pytorch-2-9-cu129-ubuntu-2204-nvidia-580"
    assert "common-cu124" not in tg.BACKENDS["a100"]["image_family"]
    assert _cfg()["image_family"] == "pytorch-2-9-cu129-ubuntu-2204-nvidia-580"
    create = tg.gcloud_commands(_cfg(), "s.sh")["create"][0]
    assert "--image-family=pytorch-2-9-cu129-ubuntu-2204-nvidia-580" in create


def test_grpo_batch_divisible_by_num_generations():
    a = tg.grpo_batch_args()
    assert a["per_device_train_batch_size"] >= a["num_generations"]
    assert a["per_device_train_batch_size"] % a["num_generations"] == 0
    assert tg.grpo_batch_args(4, 4)["per_device_train_batch_size"] == 4
    for bad in ((4, 8), (12, 8)):
        with pytest.raises(ValueError):
            tg.grpo_batch_args(*bad)
    src = inspect.getsource(tg._train_a100)
    assert "**grpo_batch_args()" in src and "num_generations=8" not in src


def test_a100_startup_has_image_landmine_guards_before_venv():
    s = tg.startup_script(_cfg())
    assert "python3.10-dev" in s
    assert "pip uninstall -y torchaudio" in s
    assert "jinja2>=3.1.0" in s
    assert s.index("python3.10-dev") < s.index("python3 -m venv")
    assert s.index("jinja2>=3.1.0") < s.index("PYTHONPATH=.")


def test_tpu_startup_has_no_gpu_image_guards():
    s = tg.startup_script(_cfg("tpu"))
    assert "python3.10-dev" not in s and "torchaudio" not in s


def test_peft_adapter_saved_via_trainer_not_model_save_pretrained():
    src = inspect.getsource(tg._train_a100)
    assert 'trainer.save_model(str(out / "adapter"))' in src
    assert "trainer.model.save_pretrained" not in src
    assert src.count("peft_config=lora") == 3
