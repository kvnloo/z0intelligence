"""Bake the orchestrator contract into a small model on a GCP Spot A100 (TRL + LoRA) or a Spot TPU v5p-8 (JAX/Tunix).

The same file runs in two places:

* **Locally (launcher):** builds the GCS bundle (this file + ``contract.py`` + the trace splits), a VM startup script
  and the ``gcloud`` commands. ``--dry-run`` only prints the plan; it never calls ``gcloud``/``gsutil`` and never
  imports torch/jax. ``--teardown`` deletes the VM or TPU for a run id.
* **On the VM (``--on-vm``):** trains the stages in order (``sft``, ``dpo``, ``grpo``; joined with ``+``). Each stage
  starts from the previous stage's merged weights, writes HF checkpoints, and a background thread runs
  ``gsutil -m rsync`` to ``gs://<bucket>/runs/<run_id>/ckpt`` every 5 minutes (plus on SIGTERM, which is what a
  Spot preemption sends). Relaunching the same ``--run-id`` pulls the checkpoints back and resumes; finished stages
  are skipped via ``DONE`` markers. The final merged model is exported to GGUF (llama.cpp ``convert_hf_to_gguf.py``
  + ``llama-quantize Q4_K_M``) on the VM. MLX conversion (``mlx_lm.convert -q``) runs on Apple silicon after the
  merged weights are pulled down; the plan prints that command.

GRPO uses ``compute_rlvr_reward`` from ``contract.py``: the reward that trains the policy is the one the benchmark
scores with. Training uses the Arm A (minimal) system prompt that the trace splits already carry. The point is to
move the contract out of the 1.5k-token Arm B prompt and into the weights.

Never commit project ids, buckets or keys: pass ``--project`` or set ``$GCP_PROJECT`` (and ``--bucket`` /
``$Z0INT_SLM_BUCKET``). This module makes no claims about prices; check the current Spot rates for your region.

Verification status: the launcher and ``--dry-run`` are tested. The on-VM training paths import torch/TRL/PEFT or
JAX/Tunix lazily and have only been syntax-checked, not run on hardware. Image families, the TPU runtime version
and library versions move, so they are flags.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Sequence

STAGES = ("sft", "dpo", "grpo")
TPU_STAGES = ("sft", "grpo")
DEFAULT_BASE_MODEL = "Qwen/Qwen3.5-4B"
CHECKPOINT_EVERY_S = 300
CASE_KEYS = ("id", "gold_decision", "gold_defect_tags", "acceptable_decisions", "risk_tier", "high_stakes")

# common-cu124-debian-11* now 404s on GCP; this is the live Deep Learning VM family (Ubuntu 22.04, driver 580).
DLVM_IMAGE_FAMILY = "pytorch-2-9-cu129-ubuntu-2204-nvidia-580"
GRPO_NUM_GENERATIONS = 8
GRPO_PER_DEVICE_BATCH = 8
GRPO_GRAD_ACCUM = 2


def grpo_batch_args(per_device: int = GRPO_PER_DEVICE_BATCH, num_generations: int = GRPO_NUM_GENERATIONS,
                    grad_accum: int = GRPO_GRAD_ACCUM) -> dict[str, int]:
    """TRL GRPO needs per_device_train_batch_size >= num_generations and divisible by it (single GPU)."""
    if per_device < num_generations or per_device % num_generations:
        raise ValueError(f"per_device_train_batch_size={per_device} must be >= and divisible by "
                         f"num_generations={num_generations}")
    return {"num_generations": num_generations, "per_device_train_batch_size": per_device,
            "gradient_accumulation_steps": grad_accum}


# Landmines on the pytorch-2-9-cu129 image: Triton's fused logprob kernel needs Python.h, the system torchaudio is
# built against a different torch, and TRL's chat templates need jinja2>=3.1.
A100_BOOTSTRAP = """\
# pytorch-2-9-cu129 image guards
apt-get update -qq && apt-get install -y -qq python3.10-dev build-essential
pip uninstall -y torchaudio || true
"""
A100_VENV_GUARDS = "pip install -q 'jinja2>=3.1.0'\n"


BACKENDS: dict[str, dict[str, Any]] = {
    "a100": {
        "zone": "us-central1-a",
        "machine_type": "a2-highgpu-1g",
        "accelerator": "type=nvidia-tesla-a100,count=1",
        "image_project": "deeplearning-platform-release",
        "image_family": DLVM_IMAGE_FAMILY,
        "boot_disk_gb": 200,
        "pip": ["torch", "transformers", "trl>=0.14", "peft", "accelerate", "datasets"],
    },
    "tpu": {
        "zone": "us-east5-a",
        "accelerator_type": "v5p-8",
        "runtime_version": "v2-alpha-tpuv5",
        "pip": ["jax[tpu]", "google-tunix", "qwix", "flax", "optax", "orbax-checkpoint", "transformers",
                "safetensors", "datasets"],
        "pip_find_links": "https://storage.googleapis.com/jax-releases/libtpu_releases.html",
    },
}


# ============================================================================================ launcher (local)
def parse_stages(spec: str, backend: str) -> list[str]:
    stages = [s.strip().lower() for s in spec.split("+") if s.strip()]
    allowed = TPU_STAGES if backend == "tpu" else STAGES
    bad = [s for s in stages if s not in allowed]
    if not stages or bad or len(set(stages)) != len(stages):
        raise ValueError(f"--stage {spec!r}: use {'+'.join(allowed)} stages joined by '+', each at most once")
    return sorted(stages, key=STAGES.index)


def instance_name(run_id: str) -> str:
    safe = "".join(c if c.isalnum() else "-" for c in run_id.lower()).strip("-")
    return f"z0int-slm-{safe}"[:62]


def resolve(args: argparse.Namespace) -> dict[str, Any]:
    """Fill defaults from the backend table and the environment. Placeholders stay visible in dry runs."""
    b = BACKENDS[args.backend]
    project = args.project or os.environ.get("GCP_PROJECT") or ""
    bucket = args.bucket or os.environ.get("Z0INT_SLM_BUCKET") or (f"gs://{project}-z0int-slm" if project else "")
    if bucket and not bucket.startswith("gs://"):
        bucket = "gs://" + bucket
    return {
        "backend": args.backend,
        "stages": parse_stages(args.stage, args.backend),
        "base_model": args.base_model,
        "run_id": args.run_id,
        "name": instance_name(args.run_id),
        "project": project or "$GCP_PROJECT",
        "bucket": bucket or "gs://$Z0INT_SLM_BUCKET",
        "zone": args.zone or b["zone"],
        "max_run_duration": args.max_run_duration,
        "gcs_run_dir": f"{(bucket or 'gs://$Z0INT_SLM_BUCKET').rstrip('/')}/runs/{args.run_id}",
        "traces_dir": str(args.traces_dir) if args.traces_dir else "~/.z0int/orchestrator_slm/traces/v1",
        "lora_r": args.lora_r,
        "image_family": args.image_family or b.get("image_family"),
        "tpu_version": args.tpu_version or b.get("runtime_version"),
        "checkpoint_every_s": args.checkpoint_every_s,
    }


def on_vm_argv(cfg: dict[str, Any]) -> list[str]:
    return ["python3", "train_gcp_slm.py", "--on-vm", "--backend", cfg["backend"], "--stage", "+".join(cfg["stages"]),
            "--base-model", cfg["base_model"], "--run-id", cfg["run_id"], "--gcs-run-dir", cfg["gcs_run_dir"],
            "--lora-r", str(cfg["lora_r"]), "--checkpoint-every-s", str(cfg["checkpoint_every_s"])]


def startup_script(cfg: dict[str, Any]) -> str:
    """Bash run by the VM at boot. Re-running it after a Spot relaunch resumes from GCS."""
    b = BACKENDS[cfg["backend"]]
    pip = " ".join(shlex.quote(p) for p in b["pip"])
    find_links = f" -f {b['pip_find_links']}" if b.get("pip_find_links") else ""
    run = cfg["gcs_run_dir"]
    if cfg["backend"] == "a100":
        delete_self = (f"gcloud compute instances delete {cfg['name']} --zone {cfg['zone']} "
                       f"--project {cfg['project']} --quiet")
    else:
        delete_self = (f"gcloud compute tpus tpu-vm delete {cfg['name']} --zone {cfg['zone']} "
                       f"--project {cfg['project']} --quiet --async")
    llama = ""
    if cfg["backend"] == "a100":
        llama = ("[ -d llama.cpp ] || git clone --depth 1 https://github.com/ggml-org/llama.cpp\n"
                 "cmake -S llama.cpp -B llama.cpp/build && cmake --build llama.cpp/build --target llama-quantize -j\n"
                 "pip install -q -r llama.cpp/requirements/requirements-convert_hf_to_gguf.txt\n")
    bootstrap = A100_BOOTSTRAP if cfg["backend"] == "a100" else ""
    venv_guards = A100_VENV_GUARDS if cfg["backend"] == "a100" else ""
    return f"""#!/bin/bash
# z0int orchestrator SLM training: run {cfg['run_id']} ({cfg['backend']}). Generated by train_gcp_slm.py.
set -euo pipefail
RUN={shlex.quote(run)}
WORK=/opt/z0int-slm
mkdir -p "$WORK/ckpt" && cd "$WORK"
exec > >(tee -a "$WORK/train.log") 2>&1
gsutil -m rsync -r "$RUN/bundle" bundle
gsutil -m rsync -r "$RUN/ckpt" ckpt || true      # resume after a Spot preemption
{bootstrap}python3 -m venv .venv && . .venv/bin/activate
pip install -q --upgrade pip
pip install -q --upgrade {pip}{find_links}
{venv_guards}{llama}cd bundle
PYTHONPATH=. WORK="$WORK" {shlex.join(on_vm_argv(cfg))}
gsutil -m rsync -r "$WORK/ckpt" "$RUN/ckpt"
gsutil cp "$WORK/train.log" "$RUN/logs/train.log"
echo ok | gsutil cp - "$RUN/DONE"
{delete_self}
"""


def bundle_files(repo_src: Path) -> dict[str, Path]:
    """Files staged to ``<run>/bundle``: a tiny import tree so ``z0int.orchestrator_slm.contract`` resolves."""
    pkg = repo_src / "z0int" / "orchestrator_slm"
    return {"train_gcp_slm.py": pkg / "train_gcp_slm.py",
            "z0int/orchestrator_slm/contract.py": pkg / "contract.py"}


def gcloud_commands(cfg: dict[str, Any], startup_path: str) -> dict[str, list[list[str]]]:
    p, z, n, run = cfg["project"], cfg["zone"], cfg["name"], cfg["gcs_run_dir"]
    stage = [
        ["gsutil", "-m", "rsync", "-r", cfg["traces_dir"], f"{run}/bundle/traces"],
        ["gsutil", "-m", "rsync", "-r", "<bundle_dir>", f"{run}/bundle"],
    ]
    if cfg["backend"] == "a100":
        b = BACKENDS["a100"]
        create = ["gcloud", "compute", "instances", "create", n, f"--project={p}", f"--zone={z}",
                  f"--machine-type={b['machine_type']}", f"--accelerator={b['accelerator']}",
                  "--provisioning-model=SPOT", "--instance-termination-action=DELETE",
                  f"--max-run-duration={cfg['max_run_duration']}", "--maintenance-policy=TERMINATE",
                  f"--image-project={b['image_project']}", f"--image-family={cfg['image_family']}",
                  f"--boot-disk-size={b['boot_disk_gb']}GB", "--scopes=cloud-platform",
                  "--metadata=install-nvidia-driver=True", f"--metadata-from-file=startup-script={startup_path}"]
        teardown = ["gcloud", "compute", "instances", "delete", n, f"--project={p}", f"--zone={z}", "--quiet"]
        status = ["gcloud", "compute", "instances", "describe", n, f"--project={p}", f"--zone={z}",
                  "--format=value(status)"]
    else:
        b = BACKENDS["tpu"]
        create = ["gcloud", "compute", "tpus", "tpu-vm", "create", n, f"--project={p}", f"--zone={z}",
                  f"--accelerator-type={b['accelerator_type']}", f"--version={cfg['tpu_version']}", "--spot",
                  "--scopes=https://www.googleapis.com/auth/cloud-platform",
                  f"--metadata-from-file=startup-script={startup_path}"]
        teardown = ["gcloud", "compute", "tpus", "tpu-vm", "delete", n, f"--project={p}", f"--zone={z}", "--quiet"]
        status = ["gcloud", "compute", "tpus", "tpu-vm", "describe", n, f"--project={p}", f"--zone={z}",
                  "--format=value(state)"]
    return {"stage": stage, "create": [create], "status": [status], "teardown": [teardown]}


def export_commands(cfg: dict[str, Any], local_dir: str) -> dict[str, list[str]]:
    run = cfg["gcs_run_dir"]
    return {
        "pull_merged": ["gsutil", "-m", "rsync", "-r", f"{run}/merged", f"{local_dir}/merged"],
        "pull_gguf": ["gsutil", "-m", "rsync", "-r", f"{run}/export", f"{local_dir}/export"],
        "mlx": ["mlx_lm.convert", "--hf-path", f"{local_dir}/merged", "--mlx-path", f"{local_dir}/mlx-q4", "-q"],
    }


def plan(args: argparse.Namespace) -> dict[str, Any]:
    cfg = resolve(args)
    startup_path = f"~/.z0int/orchestrator_slm/runs/{cfg['run_id']}/startup.sh"
    cmds = gcloud_commands(cfg, startup_path)
    local_dir = f"~/.z0int/orchestrator_slm/runs/{cfg['run_id']}"
    return {
        "schema": "z0int.orchestrator_slm.train_plan.v1",
        "config": cfg,
        "checkpointing": {"every_s": cfg["checkpoint_every_s"], "to": f"{cfg['gcs_run_dir']}/ckpt",
                          "on_sigterm": True, "resume": "relaunch the same --run-id"},
        "commands": {k: [shlex.join(c) for c in v] for k, v in cmds.items()},
        "on_vm": shlex.join(on_vm_argv(cfg)),
        "export": {k: shlex.join(v) for k, v in export_commands(cfg, local_dir).items()},
        "startup_script": startup_script(cfg),
        "notes": ["Spot VMs and TPUs can be preempted at any time; checkpoints go to GCS every "
                  f"{cfg['checkpoint_every_s']}s and the run resumes on relaunch.",
                  "Check current Spot prices and quota for the zone before launching; none are assumed here."],
    }


def _run(cmd: Sequence[str]) -> None:
    print("+ " + shlex.join(cmd), file=sys.stderr)
    subprocess.run(list(cmd), check=True)


def launch(args: argparse.Namespace) -> int:
    from z0int.paths import home

    cfg = resolve(args)
    if cfg["project"].startswith("$") or cfg["bucket"].startswith("gs://$"):
        print("set --project/$GCP_PROJECT (and optionally --bucket/$Z0INT_SLM_BUCKET)", file=sys.stderr)
        return 2
    traces = args.traces_dir.expanduser() if args.traces_dir else home() / "orchestrator_slm" / "traces" / "v1"
    if not (traces / "sft.jsonl").exists():
        print(f"no traces at {traces}; run python -m z0int.orchestrator_slm.trace_extractor first", file=sys.stderr)
        return 2
    run_dir = home() / "orchestrator_slm" / "runs" / cfg["run_id"]
    bundle = run_dir / "bundle"
    (bundle / "z0int" / "orchestrator_slm").mkdir(parents=True, exist_ok=True)
    for rel in ("z0int/__init__.py", "z0int/orchestrator_slm/__init__.py"):
        (bundle / rel).write_text("")
    for rel, src in bundle_files(Path(__file__).resolve().parents[2]).items():
        (bundle / rel).write_text(src.read_text())
    startup = run_dir / "startup.sh"
    startup.write_text(startup_script(cfg))
    cmds = gcloud_commands(cfg, str(startup))
    _run(["gsutil", "-m", "rsync", "-r", str(bundle), f"{cfg['gcs_run_dir']}/bundle"])
    _run(["gsutil", "-m", "rsync", "-r", str(traces), f"{cfg['gcs_run_dir']}/bundle/traces"])
    _run(cmds["create"][0])
    print(json.dumps({"launched": cfg["name"], "run": cfg["gcs_run_dir"], "status": shlex.join(cmds["status"][0]),
                      "teardown": shlex.join(cmds["teardown"][0])}, indent=2))
    return 0


# ============================================================================================ on the VM
class CheckpointSync:
    """Mirror a local directory to GCS every ``every_s`` seconds, on SIGTERM, and on ``stop()``."""

    def __init__(self, local: Path, remote: str, every_s: int = CHECKPOINT_EVERY_S,
                 runner: Callable[[list[str]], Any] | None = None):
        self.local, self.remote, self.every_s = local, remote.rstrip("/"), every_s
        self._runner = runner or (lambda cmd: subprocess.run(cmd, check=False))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self.syncs = 0

    def sync(self) -> None:
        self._runner(["gsutil", "-m", "rsync", "-r", str(self.local), self.remote])
        self.syncs += 1

    def _loop(self) -> None:
        while not self._stop.wait(self.every_s):
            self.sync()

    def start(self, install_sigterm: bool = True) -> "CheckpointSync":
        if install_sigterm:
            def _on_term(signum, frame):  # Spot preemption: ~30s to flush
                self.sync()
                sys.exit(143)
            signal.signal(signal.SIGTERM, _on_term)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self.sync()


def make_trl_reward() -> Callable[..., list[float]]:
    """GRPO reward for TRL: dataset columns arrive as kwargs lists aligned with ``completions``."""
    from z0int.orchestrator_slm.contract import compute_rlvr_reward

    def orchestrator_contract_reward(completions: list[Any], **kwargs: Any) -> list[float]:
        out = []
        for i, c in enumerate(completions):
            text = c[-1]["content"] if isinstance(c, list) and c and isinstance(c[-1], dict) else str(c)
            case = {k: kwargs[k][i] for k in CASE_KEYS if k in kwargs}
            out.append(float(compute_rlvr_reward(case, text)))
        return out

    return orchestrator_contract_reward


def _stage_done(ckpt: Path, stage: str) -> bool:
    return (ckpt / stage / "DONE").exists()


def _train_a100(args: argparse.Namespace, work: Path, ckpt: Path, traces: Path) -> Path:
    import torch  # noqa: F401  (fail fast if the image lacks CUDA torch)
    from datasets import load_dataset
    from peft import AutoPeftModelForCausalLM, LoraConfig
    from transformers import AutoTokenizer
    from transformers.trainer_utils import get_last_checkpoint

    lora = LoraConfig(r=args.lora_r, lora_alpha=2 * args.lora_r, lora_dropout=0.05, task_type="CAUSAL_LM",
                      target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"])
    model_path = args.base_model
    for stage in parse_stages(args.stage, "a100"):
        out = ckpt / stage
        merged = ckpt / f"{stage}-merged"
        if _stage_done(ckpt, stage):
            model_path = str(merged)
            continue
        out.mkdir(parents=True, exist_ok=True)
        common = dict(output_dir=str(out), save_strategy="steps", save_steps=25, save_total_limit=2, logging_steps=5,
                      bf16=True, gradient_checkpointing=True, report_to=[])
        resume = get_last_checkpoint(str(out))
        if stage == "sft":
            from trl import SFTConfig, SFTTrainer
            ds = load_dataset("json", data_files=str(traces / "sft.jsonl"), split="train")
            trainer = SFTTrainer(model=model_path, train_dataset=ds, peft_config=lora,
                                 args=SFTConfig(num_train_epochs=3, learning_rate=2e-4,
                                                per_device_train_batch_size=4, gradient_accumulation_steps=4,
                                                **common))
        elif stage == "dpo":
            from trl import DPOConfig, DPOTrainer
            ds = load_dataset("json", data_files=str(traces / "dpo.jsonl"), split="train")
            trainer = DPOTrainer(model=model_path, train_dataset=ds, peft_config=lora,
                                 args=DPOConfig(num_train_epochs=2, learning_rate=5e-6, beta=0.1,
                                                per_device_train_batch_size=2, gradient_accumulation_steps=8,
                                                **common))
        else:
            from trl import GRPOConfig, GRPOTrainer
            ds = load_dataset("json", data_files=str(traces / "rlvr.jsonl"), split="train")
            trainer = GRPOTrainer(model=model_path, reward_funcs=[make_trl_reward()], train_dataset=ds,
                                  peft_config=lora,
                                  args=GRPOConfig(num_train_epochs=4, learning_rate=1e-5,
                                                  max_completion_length=256, temperature=0.9, beta=0.04,
                                                  **grpo_batch_args(), **common))
        trainer.train(resume_from_checkpoint=resume)
        trainer.save_model(str(out / "adapter"))
        model = AutoPeftModelForCausalLM.from_pretrained(str(out / "adapter"), torch_dtype="auto")
        model.merge_and_unload().save_pretrained(str(merged), safe_serialization=True)
        AutoTokenizer.from_pretrained(model_path).save_pretrained(str(merged))
        (out / "DONE").write_text(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        model_path = str(merged)
    return Path(model_path)


def _train_tpu(args: argparse.Namespace, work: Path, ckpt: Path, traces: Path) -> Path:
    """JAX/Tunix path: LoRA (qwix) SFT via ``PeftTrainer``, then GRPO via ``GrpoLearner``, orbax checkpoints.

    UNVERIFIED ON HARDWARE. Tunix's API is young and moves between releases; treat this as a starting point,
    not a tested recipe. Its model registry decides which architectures load from HF safetensors, so an
    unsupported base model raises before any training step runs. Prefer the A100 path for the first bake.
    """
    import jax
    import optax
    import orbax.checkpoint as ocp
    import qwix
    from huggingface_hub import snapshot_download
    from tunix.models import qwen3 as family  # Qwen3-family loader; extend here for other bases
    from tunix.rl import rl_cluster as rl_cluster_lib
    from tunix.rl.grpo.grpo_learner import GrpoConfig, GrpoLearner
    from tunix.rl.rollout import base_rollout
    from tunix.sft import peft_trainer
    from transformers import AutoTokenizer

    from z0int.orchestrator_slm.contract import compute_rlvr_reward

    local = Path(snapshot_download(args.base_model, local_dir=str(work / "base")))
    tok = AutoTokenizer.from_pretrained(str(local))
    mesh = jax.make_mesh((1, len(jax.devices())), ("fsdp", "tp"))
    cfg = family.model.ModelConfig.from_hf_config(str(local)) if hasattr(
        family.model.ModelConfig, "from_hf_config") else family.model.ModelConfig.qwen3_4b()
    base = family.params.create_model_from_safe_tensors(str(local), cfg, mesh)
    provider = qwix.LoraProvider(module_path=".*(q_proj|k_proj|v_proj|o_proj|gate_proj|up_proj|down_proj)",
                                 rank=args.lora_r, alpha=2.0 * args.lora_r)
    policy = qwix.apply_lora_to_model(base, provider, **base.get_model_input())
    ckpt_opts = ocp.CheckpointManagerOptions(save_interval_steps=25, max_to_keep=2)
    stages = parse_stages(args.stage, "tpu")

    def rows(name: str) -> list[dict[str, Any]]:
        return [json.loads(x) for x in (traces / f"{name}.jsonl").read_text().splitlines() if x.strip()]

    if "sft" in stages and not _stage_done(ckpt, "sft"):
        texts = [tok.apply_chat_template(r["messages"], tokenize=False) for r in rows("sft")]
        trainer = peft_trainer.PeftTrainer(policy, optax.adamw(2e-4), peft_trainer.TrainingConfig(
            max_steps=3 * max(1, len(texts) // 8), eval_every_n_steps=10_000,
            checkpoint_root_directory=str(ckpt / "sft"), checkpointing_options=ckpt_opts))
        trainer.train([tok(t, return_tensors="np") for t in texts])
        (ckpt / "sft" / "DONE").write_text("ok")

    if "grpo" in stages and not _stage_done(ckpt, "grpo"):
        data = rows("rlvr")
        by_prompt = {tok.apply_chat_template(r["prompt"], tokenize=False, add_generation_prompt=True): r
                     for r in data}

        def reward(prompts: list[str], completions: list[str], **_: Any) -> list[float]:
            return [float(compute_rlvr_reward({k: by_prompt.get(p, {}).get(k) for k in CASE_KEYS}, c))
                    for p, c in zip(prompts, completions)]

        cluster = rl_cluster_lib.RLCluster(
            actor=policy, reference=base, tokenizer=tok,
            cluster_config=rl_cluster_lib.ClusterConfig(
                role_to_mesh={r: mesh for r in (rl_cluster_lib.Role.ACTOR, rl_cluster_lib.Role.REFERENCE,
                                                 rl_cluster_lib.Role.ROLLOUT)},
                rollout_engine="vanilla", offload_to_cpu=False,
                training_config=rl_cluster_lib.RLTrainingConfig(
                    actor_optimizer=optax.adamw(1e-5), max_steps=4 * max(1, len(data) // 8),
                    eval_every_n_steps=10_000, checkpoint_root_directory=str(ckpt / "grpo"),
                    checkpointing_options=ckpt_opts),
                rollout_config=base_rollout.RolloutConfig(max_tokens_to_generate=256, temperature=0.9)))
        GrpoLearner(rl_cluster=cluster, reward_fns=[reward],
                    grpo_config=GrpoConfig(num_generations=8, num_iterations=1, beta=0.04, epsilon=0.2)
                    ).train([{"prompts": p} for p in by_prompt])
        (ckpt / "grpo" / "DONE").write_text("ok")

    # LoRA-merge back to HF safetensors so GGUF/MLX export is shared with the A100 path. Not every Tunix release
    # ships this helper; without it the orbax checkpoints in GCS are the deliverable and export fails loudly.
    merged = ckpt / "final-merged"
    save = getattr(family.params, "save_lora_merged_model_as_safetensors", None)
    if save is None:
        raise NotImplementedError("this Tunix release has no LoRA-merged safetensors export; the orbax checkpoints "
                                  "are in <run>/ckpt. Export them to HF format before GGUF/MLX conversion.")
    save(policy, str(local), str(merged))
    tok.save_pretrained(str(merged))
    return merged


def export_gguf(merged: Path, out: Path, llama_dir: Path, quant: str = "Q4_K_M",
                runner: Callable[[list[str]], Any] | None = None) -> list[list[str]]:
    run = runner or (lambda cmd: subprocess.run(cmd, check=True))
    out.mkdir(parents=True, exist_ok=True)
    f16 = out / "model-f16.gguf"
    cmds = [["python3", str(llama_dir / "convert_hf_to_gguf.py"), str(merged), "--outfile", str(f16),
             "--outtype", "f16"],
            [str(llama_dir / "build" / "bin" / "llama-quantize"), str(f16), str(out / f"model-{quant}.gguf"), quant]]
    for c in cmds:
        run(c)
    return cmds


def on_vm(args: argparse.Namespace) -> int:
    work = Path(os.environ.get("WORK", "/opt/z0int-slm"))
    ckpt = work / "ckpt"
    traces = Path("traces")
    ckpt.mkdir(parents=True, exist_ok=True)
    sync = CheckpointSync(ckpt, f"{args.gcs_run_dir}/ckpt", args.checkpoint_every_s).start()
    try:
        merged = (_train_a100 if args.backend == "a100" else _train_tpu)(args, work, ckpt, traces)
        subprocess.run(["gsutil", "-m", "rsync", "-r", str(merged), f"{args.gcs_run_dir}/merged"], check=True)
        if (work / "llama.cpp").exists():
            export_gguf(merged, work / "export", work / "llama.cpp")
            subprocess.run(["gsutil", "-m", "rsync", "-r", str(work / "export"), f"{args.gcs_run_dir}/export"],
                           check=True)
    finally:
        sync.stop()
    return 0


# ============================================================================================ CLI
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--backend", choices=sorted(BACKENDS), default="a100")
    ap.add_argument("--stage", default="sft+grpo", help="stages joined by '+': sft, dpo (a100 only), grpo")
    ap.add_argument("--base-model", default=DEFAULT_BASE_MODEL)
    ap.add_argument("--project", default=None, help="GCP project id (default $GCP_PROJECT)")
    ap.add_argument("--bucket", default=None, help="gs:// bucket (default $Z0INT_SLM_BUCKET or gs://<project>-z0int-slm)")
    ap.add_argument("--zone", default=None)
    ap.add_argument("--run-id", default=time.strftime("%Y%m%d-%H%M%S"))
    ap.add_argument("--traces-dir", type=Path, default=None)
    ap.add_argument("--lora-r", type=int, default=16)
    ap.add_argument("--max-run-duration", default="8h", help="hard stop for the Spot A100 VM")
    ap.add_argument("--image-family", default=None, help="Deep Learning VM image family (a100)")
    ap.add_argument("--tpu-version", default=None, help="TPU VM runtime version (tpu)")
    ap.add_argument("--checkpoint-every-s", type=int, default=CHECKPOINT_EVERY_S)
    ap.add_argument("--dry-run", action="store_true", help="print the plan; call nothing")
    ap.add_argument("--teardown", action="store_true", help="delete the VM/TPU for --run-id")
    ap.add_argument("--on-vm", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--gcs-run-dir", default=None, help=argparse.SUPPRESS)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        parse_stages(args.stage, args.backend)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.on_vm:
        return on_vm(args)
    if args.dry_run:
        print(json.dumps(plan(args), indent=2))
        return 0
    if args.teardown:
        cfg = resolve(args)
        if cfg["project"].startswith("$"):
            print("set --project/$GCP_PROJECT", file=sys.stderr)
            return 2
        _run(gcloud_commands(cfg, "-")["teardown"][0])
        return 0
    return launch(args)


if __name__ == "__main__":
    sys.exit(main())
