"""Build argv for the existing VM-side trainer, never the legacy launcher."""

from pathlib import Path

from ..guard import assert_training_clean


def build_train_cmd(spec, recipe, snapshot, traces, destination):
    if spec.family != "hf_causal" or Path(snapshot).name != spec.revision:
        raise ValueError("expected pinned causal snapshot")
    stage = {"sft_lora": "sft", "dpo_lora": "dpo", "grpo_rlvr": "grpo"}[recipe]
    assert_training_clean(paths=[snapshot, traces], gcs_uris=[destination])
    return [
        "python3",
        "-m",
        "z0int.orchestrator_slm.train_gcp_slm",
        "--on-vm",
        "--backend",
        "a100",
        "--stage",
        stage,
        "--base-model",
        str(snapshot),
        "--traces-dir",
        str(traces),
        "--gcs-run-dir",
        destination,
    ]
