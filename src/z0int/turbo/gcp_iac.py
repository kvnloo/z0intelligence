"""Declarative GCP IaC lifecycle + artifact mirror durability for Voltron Turbo Swarm.

Zero external dependencies (pure Python stdlib + `gcloud`/`rclone` CLIs):
  - Reuses any warm RUNNING `voltron-turbo-*` Spot VM in <1s (zero duplicate spend).
  - Spins up a Spot GPU VM from the baked `gpu-slm-golden` image family (multi-zone failover),
    pulls SHA-256 verified `Akahsizrr/voltron-1.3-mini` from the regional GCS mirror first (~5s)
    with automatic HuggingFace Hub fallback (post-Dec-20 portable!).
  - Enforces A100 parity (`VLLM_ATTENTION_BACKEND=TRITON_ATTN` per VOLTRON_GCP_GPU_REPORT.md),
    prefix caching (`--enable-prefix-caching`), loopback-only bind (`127.0.0.1:8000`, accessed
    via private SSH tunnel `127.0.0.1:18000`), and a server-side dead-man idle watchdog +
    GCP `--max-run-duration` hard ceiling so no VM can ever orphan or leak spend.
  - Audits & syncs reproducible IaC artifacts across GitHub, HuggingFace, GCS, and Google Drive.
  - First-class Spot TPU presets (v6e / v5e / v5p): Queued Resources (default) or direct TPU VMs,
    fail-closed trap-region guards, a SELF-DELETING idle reaper (a halted TPU VM still bills),
    and Terraform / SkyPilot / GKE LeaderWorkerSet exports (`export_tpu_iac`).
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

DEFAULT_IAC_DIR = Path(__file__).resolve().parents[3] / "deploy/iac/voltron-turbo"
DEFAULT_MANIFEST_PATH = DEFAULT_IAC_DIR / "manifest.json"
DEFAULT_LOCAL_TUNNEL_PORT = 18000
DEFAULT_REMOTE_PORT = 8000
VM_PREFIX = "voltron-turbo-"
PACKING_SINGLE = "single"
PACKING_2X_MPS = "2x_mps_apc_multilora"
PACKING_MODES = (PACKING_SINGLE, PACKING_2X_MPS)
PACKING_ACCELS = ("a100", "h200", "b200")
# Fallback preset (mirrors manifest a100.packing_presets; voltron_a100_packing_microbench Arm C).
GPU_ACCELS = ("l4", "a100", "h200", "b200")
TPU_ACCELS = ("tpu_v6e_1", "tpu_v6e_4", "tpu_v6e_8", "tpu_v5e_4", "tpu_v5p_8")
ACCEL_CHOICES = GPU_ACCELS + TPU_ACCELS
TPU_ENGINES = ("vllm_tpu", "sglang_jax", "jax_voltron")
TPU_MIN_MAX_MIN, TPU_MAX_MAX_MIN = 5, 240
TPU_DEFAULT_MAX_MODEL_LEN = 16384
TPU_DEFAULT_MAX_NUM_SEQS = 256
TPU_FUSE_LABEL = "managed-by=z0int-turbo-iac"
TPU_XLA_LOCAL_DIR = "/var/cache/voltron-xla"
# QueuedResource states that mean "a request is still alive and may bill / provision".
TPU_QR_LIVE_STATES = ("ACCEPTED", "WAITING_FOR_RESOURCES", "PROVISIONING", "ACTIVE", "CREATING")
DEFAULT_2X_PRESET: dict[str, Any] = {
    "replicas": 2, "gpu_memory_utilization": 0.44, "enable_lora": True,
    "max_loras": 4, "max_lora_rank": 16, "ports": [18000, 18001],
}


@dataclass(frozen=True)
class GcpTurboPlan:
    vm_name: str
    project: str
    zone: str
    zones_tried: tuple[str, ...]
    accel: str
    machine_type: str
    image_family: str
    image_project: str
    boot_disk_gb: int
    spot_usd_hr: float
    idle_min: int
    max_min: int
    local_port: int
    remote_port: int
    model_hf_repo: str
    model_hf_rev: str
    safetensors_sha256: str
    gcs_mirror_uri: str
    vllm_env: dict[str, str]
    startup_script: str
    create_argv: list[str]
    ssh_tunnel_argv: list[str]
    packing_mode: str = PACKING_SINGLE
    replicas: int = 1
    enable_lora: bool = False
    max_loras: int = 4
    max_lora_rank: int = 16
    remote_ports: tuple[int, ...] = (DEFAULT_REMOTE_PORT,)
    # TPU fields (defaults keep every GPU caller/test unchanged).
    kind: str = "gpu"
    queued: bool = False
    tpu_engine: str | None = None
    xla_cache_uri: str | None = None
    internal_ips: bool = True
    accelerator_type: str | None = None
    runtime_version: str | None = None
    chips: int = 0
    topology: str | None = None
    qr_name: str | None = None


def is_tpu_accel(accel: str, manifest: Mapping[str, Any] | None = None) -> bool:
    man = manifest or load_iac_manifest()
    cfg = man["gcp"]["accelerators"].get(accel.strip().lower())
    return bool(cfg) and cfg.get("kind", "gpu") == "tpu"


def load_iac_manifest(path: Path | None = None) -> dict[str, Any]:
    p = path or DEFAULT_MANIFEST_PATH
    return json.loads(p.read_text(encoding="utf-8"))


def render_startup_script(
    manifest: Mapping[str, Any],
    *,
    accel: str,
    idle_min: int = 20,
    remote_port: int = DEFAULT_REMOTE_PORT,
    packing_mode: str = PACKING_SINGLE,
    remote_ports: Sequence[int] | None = None,
    gpu_memory_utilization: float | None = None,
    enable_lora: bool | None = None,
    max_loras: int = 4,
    max_lora_rank: int = 16,
) -> str:
    """Render deterministic, idempotent VM startup script (GCS fast mirror -> HF fallback + SHA-256 + idle reap)."""
    if packing_mode == PACKING_2X_MPS:
        return _render_packed_startup_script(
            manifest, accel=accel, idle_min=idle_min, remote_ports=remote_ports,
            gpu_memory_utilization=gpu_memory_utilization, enable_lora=enable_lora,
            max_loras=max_loras, max_lora_rank=max_lora_rank)
    if packing_mode != PACKING_SINGLE:
        raise ValueError(f"unknown packing_mode {packing_mode!r}; choose from {list(PACKING_MODES)}")
    model = manifest["model"]
    acc_cfg = manifest["gcp"]["accelerators"][accel]
    if acc_cfg.get("kind", "gpu") == "tpu":
        raise ValueError(f"{accel!r} is a TPU preset; use render_tpu_startup_script()")
    env_map = {"VLLM_USE_FLASHINFER_SAMPLER": "0", **(acc_cfg.get("vllm_env") or {})}
    env_lines = "\n".join(f"export {k}={v}" for k, v in env_map.items())
    return f"""#!/usr/bin/env bash
set -euo pipefail
exec > >(tee -a /var/log/voltron_turbo_boot.log) 2>&1
export PATH=/opt/vllm-venv/bin:/opt/slm-venv/bin:/usr/local/bin:$PATH
export HF_HUB_ENABLE_HF_TRANSFER=1
export CLOUDSDK_STORAGE_SLICED_OBJECT_DOWNLOAD_THRESHOLD=64MiB
export CLOUDSDK_STORAGE_SLICED_OBJECT_DOWNLOAD_MAX_COMPONENTS=16
export CLOUDSDK_STORAGE_THREAD_COUNT=16
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
{env_lines}

MODEL_DIR=/opt/models/voltron-1.3-mini
mkdir -p "$MODEL_DIR" /var/log/voltron-turbo

# 1. Ensure /opt/vllm-venv exists (instant on gpu-slm-golden-v2; self-heals on vanilla DLVM).
if [ ! -x /opt/vllm-venv/bin/vllm ]; then
  echo "[turbo-boot] /opt/vllm-venv missing; bootstrapping with uv"
  command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
  uv venv /opt/vllm-venv --python 3.11
  uv pip install --python /opt/vllm-venv/bin/python vllm huggingface_hub hf_transfer
fi

# 2. Materialize SHA-256 verified weights: baked local -> regional GCS mirror (~5s) -> HuggingFace Hub fallback.
if [ ! -f "$MODEL_DIR/model.safetensors" ]; then
  echo "[turbo-boot] fetching {model['hf_repo']}@{model['hf_revision']}"
  if ! gcloud storage rsync -r -q "{model['gcs_mirror_uri']}" "$MODEL_DIR"; then
    echo "[turbo-boot] GCS mirror unavailable; falling back to HuggingFace Hub"
    /opt/vllm-venv/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download('{model['hf_repo']}', revision='{model['hf_revision']}', local_dir='$MODEL_DIR')"
  fi
fi
echo "{model['safetensors_sha256']}  $MODEL_DIR/model.safetensors" | sha256sum -c -

# 3. Server-side dead-man idle watchdog (self-powers-off after {idle_min} min idle so Spot VM auto-deletes).
cat > /usr/local/bin/voltron-idle-reaper.py <<'PYEOF'
import time, urllib.request, os, subprocess
IDLE_S = max(300, int(os.environ.get("TURBO_IDLE_S", "{idle_min * 60}")))
PORT = int(os.environ.get("TURBO_PORT", "{remote_port}"))
last_active = time.monotonic()
last_reqs = -1
while True:
    time.sleep(30)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{{PORT}}/metrics", timeout=3) as r:
            body = r.read().decode("utf-8", errors="ignore")
        if not served:
            served, last_active = True, time.monotonic()
        cur = 0
        for ln in body.splitlines():
            if ln.startswith("vllm:num_requests_running") or ln.startswith("vllm:num_requests_waiting"):
                try:
                    if float(ln.rsplit(" ", 1)[-1]) > 0:
                        last_active = time.monotonic()
                except ValueError:
                    pass
            if ln.startswith("vllm:request_success_total"):
                try:
                    cur += int(float(ln.rsplit(" ", 1)[-1]))
                except ValueError:
                    pass
        if cur != last_reqs and last_reqs >= 0:
            last_active = time.monotonic()
        last_reqs = cur
    except Exception:
        pass
    if time.monotonic() - last_active >= IDLE_S:
        print("[voltron-idle-reaper] idle limit reached; powering off for auto-delete", flush=True)
        subprocess.run(["poweroff"], check=False)
        break
PYEOF
nohup python3 /usr/local/bin/voltron-idle-reaper.py >/var/log/voltron-turbo/reaper.log 2>&1 &

# 4. Launch native vLLM bound ONLY to loopback 127.0.0.1:{remote_port} (accessed over private SSH tunnel).
echo "[turbo-boot] starting vLLM on 127.0.0.1:{remote_port} (accel={accel}, max_num_seqs={acc_cfg['max_num_seqs']})"
nohup /opt/vllm-venv/bin/vllm serve "$MODEL_DIR" \\
  --served-model-name voltron-1.3-mini \\
  --trust-remote-code \\
  --dtype bfloat16 \\
  --enable-prefix-caching \\
  --gpu-memory-utilization {acc_cfg['gpu_mem_util']} \\
  --max-num-seqs {acc_cfg['max_num_seqs']} \\
  --max-model-len {acc_cfg['max_model_len']} \\
  --host 127.0.0.1 \\
  --port {remote_port} \\
  >/var/log/voltron-turbo/vllm.log 2>&1 &
"""


def _render_packed_startup_script(
    manifest: Mapping[str, Any],
    *,
    accel: str,
    idle_min: int,
    remote_ports: Sequence[int] | None,
    gpu_memory_utilization: float | None,
    enable_lora: bool | None,
    max_loras: int,
    max_lora_rank: int,
) -> str:
    """2x CUDA MPS replicas on one GPU (vllm, APC, optional Multi-LoRA). Idle reap needs ALL replicas idle."""
    model = manifest["model"]
    acc_cfg = manifest["gcp"]["accelerators"][accel]
    ports = tuple(int(p) for p in (remote_ports or DEFAULT_2X_PRESET["ports"]))
    util = DEFAULT_2X_PRESET["gpu_memory_utilization"] if gpu_memory_utilization is None else gpu_memory_utilization
    env_map = {"VLLM_USE_FLASHINFER_SAMPLER": "0", **(acc_cfg.get("vllm_env") or {})}
    env_map.setdefault("VLLM_ATTENTION_BACKEND", "TRITON_ATTN")
    env_lines = "\n".join(f"export {k}={v}" for k, v in env_map.items())
    if enable_lora is None:
        enable_lora = bool(DEFAULT_2X_PRESET["enable_lora"])
    lora = f"  --enable-lora --max-loras {int(max_loras)} --max-lora-rank {int(max_lora_rank)} \\\n" if enable_lora else ""
    launches = "\n".join(f"""echo "[turbo-boot] starting vLLM replica {i} on 127.0.0.1:{port}"
nohup /opt/vllm-venv/bin/vllm serve "$MODEL_DIR" \\
  --served-model-name voltron-1.3-mini \\
  --trust-remote-code \\
  --dtype bfloat16 \\
  --enable-prefix-caching \\
  --gpu-memory-utilization {util} \\
  --max-num-seqs {acc_cfg['max_num_seqs']} \\
  --max-model-len {acc_cfg['max_model_len']} \\
{lora}  --host 127.0.0.1 \\
  --port {port} \\
  >/var/log/voltron-turbo/vllm-{i}.log 2>&1 &""" for i, port in enumerate(ports))
    ports_csv = ",".join(str(p) for p in ports)
    return f"""#!/usr/bin/env bash
set -euo pipefail
exec > >(tee -a /var/log/voltron_turbo_boot.log) 2>&1
export PATH=/opt/vllm-venv/bin:/opt/slm-venv/bin:/usr/local/bin:$PATH
export HF_HUB_ENABLE_HF_TRANSFER=1
export CLOUDSDK_STORAGE_SLICED_OBJECT_DOWNLOAD_THRESHOLD=64MiB
export CLOUDSDK_STORAGE_SLICED_OBJECT_DOWNLOAD_MAX_COMPONENTS=16
export CLOUDSDK_STORAGE_THREAD_COUNT=16
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
{env_lines}

MODEL_DIR=/opt/models/voltron-1.3-mini
mkdir -p "$MODEL_DIR" /var/log/voltron-turbo

# 1. Ensure /opt/vllm-venv exists.
if [ ! -x /opt/vllm-venv/bin/vllm ]; then
  echo "[turbo-boot] /opt/vllm-venv missing; bootstrapping with uv"
  command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
  uv venv /opt/vllm-venv --python 3.11
  uv pip install --python /opt/vllm-venv/bin/python vllm huggingface_hub hf_transfer
fi

# 2. Materialize SHA-256 verified weights.
if [ ! -f "$MODEL_DIR/model.safetensors" ]; then
  echo "[turbo-boot] fetching {model['hf_repo']}@{model['hf_revision']}"
  if ! gcloud storage rsync -r -q "{model['gcs_mirror_uri']}" "$MODEL_DIR"; then
    echo "[turbo-boot] GCS mirror unavailable; falling back to HuggingFace Hub"
    /opt/vllm-venv/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download('{model['hf_repo']}', revision='{model['hf_revision']}', local_dir='$MODEL_DIR')"
  fi
fi
echo "{model['safetensors_sha256']}  $MODEL_DIR/model.safetensors" | sha256sum -c -

# 3. Dead-man idle watchdog: the VM powers off only when ALL replica ports ({ports_csv}) are idle for {idle_min} min.
cat > /usr/local/bin/voltron-idle-reaper.py <<'PYEOF'
import time, urllib.request, os, subprocess
IDLE_S = max(300, int(os.environ.get("TURBO_IDLE_S", "{idle_min * 60}")))
PORTS = [int(p) for p in os.environ.get("TURBO_PORTS", "{ports_csv}").split(",")]
last_active = time.monotonic()
last_reqs = {{}}
while True:
    time.sleep(30)
    for port in PORTS:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{{port}}/metrics", timeout=3) as r:
                body = r.read().decode("utf-8", errors="ignore")
            cur = 0
            for ln in body.splitlines():
                if ln.startswith("vllm:num_requests_running") or ln.startswith("vllm:num_requests_waiting"):
                    try:
                        if float(ln.rsplit(" ", 1)[-1]) > 0:
                            last_active = time.monotonic()
                    except ValueError:
                        pass
                if ln.startswith("vllm:request_success_total"):
                    try:
                        cur += int(float(ln.rsplit(" ", 1)[-1]))
                    except ValueError:
                        pass
            if port in last_reqs and cur != last_reqs[port]:
                last_active = time.monotonic()
            last_reqs[port] = cur
        except Exception:
            pass
    if time.monotonic() - last_active >= IDLE_S:
        print("[voltron-idle-reaper] all replicas idle; powering off for auto-delete", flush=True)
        subprocess.run(["poweroff"], check=False)
        break
PYEOF
nohup python3 /usr/local/bin/voltron-idle-reaper.py >/var/log/voltron-turbo/reaper.log 2>&1 &

# 4. CUDA MPS daemon so {len(ports)} vLLM replicas share one GPU concurrently.
export CUDA_MPS_PIPE_DIRECTORY=/tmp/nvidia-mps
export CUDA_MPS_LOG_DIRECTORY=/tmp/nvidia-mps-log
mkdir -p "$CUDA_MPS_PIPE_DIRECTORY" "$CUDA_MPS_LOG_DIRECTORY"
nvidia-cuda-mps-control -d || echo "[turbo-boot] MPS daemon already running"

# 5. Launch {len(ports)} vLLM replicas bound ONLY to loopback (accessed over private SSH tunnel).
echo "[turbo-boot] packing=2x_mps_apc_multilora accel={accel} ports={ports_csv}"
{launches}
"""


def build_gcp_plan(
    *,
    accel: str = "l4",
    project: str | None = None,
    zone: str | None = None,
    image_family: str | None = None,
    idle_min: int = 20,
    max_min: int = 90,
    local_port: int = DEFAULT_LOCAL_TUNNEL_PORT,
    remote_port: int = DEFAULT_REMOTE_PORT,
    vm_name: str | None = None,
    manifest_path: Path | None = None,
    packing_mode: str = PACKING_SINGLE,
    replicas: int | None = None,
    enable_lora: bool | None = None,
    max_loras: int | None = None,
    max_lora_rank: int | None = None,
    remote_ports: Sequence[int] | None = None,
    gpu_memory_utilization: float | None = None,
    queued: bool = True,
    tpu_engine: str = "vllm_tpu",
    xla_cache_uri: str | None = None,
    internal_ips: bool = True,
) -> GcpTurboPlan:
    """Build a declarative, reproducible GCP Spot GPU/TPU spin-up plan (zero side effects)."""
    if packing_mode not in PACKING_MODES:
        raise ValueError(f"unknown packing_mode {packing_mode!r}; choose from {list(PACKING_MODES)}")
    man = load_iac_manifest(manifest_path)
    gcp = man["gcp"]
    acc = accel.strip().lower()
    if acc not in gcp["accelerators"]:
        raise ValueError(f"unknown accelerator {acc!r}; choose from {sorted(gcp['accelerators'])}")
    acc_cfg = gcp["accelerators"][acc]
    proj = project or os.environ.get("VOLTRON_GCP_PROJECT") or gcp["default_project"]
    fam = image_family or gcp["image_family"]
    acc_zones = tuple(acc_cfg.get("zones") or gcp["default_zones"])
    zones = (zone,) if zone else acc_zones
    chosen_zone = zones[0]
    if acc_cfg.get("kind", "gpu") == "tpu":
        return _build_tpu_plan(
            man, acc, acc_cfg, proj=proj, zones=zones, idle_min=idle_min, max_min=max_min,
            local_port=local_port, remote_port=remote_port, vm_name=vm_name, packing_mode=packing_mode,
            queued=queued, tpu_engine=tpu_engine, xla_cache_uri=xla_cache_uri, internal_ips=internal_ips)
    name = vm_name or f"{VM_PREFIX}{acc}-{time.strftime('%m%d%H%M', time.gmtime())}"
    packed = packing_mode == PACKING_2X_MPS
    if packed:
        if acc not in PACKING_ACCELS:
            raise ValueError(f"packing_mode {packing_mode!r} requires accel in {list(PACKING_ACCELS)}, got {acc!r}")
        preset = {**DEFAULT_2X_PRESET, **((acc_cfg.get("packing_presets") or {}).get(packing_mode) or {})}
        replicas = int(preset["replicas"] if replicas is None else replicas)
        if replicas != 2:
            raise ValueError(f"packing_mode {packing_mode!r} supports exactly replicas=2, got {replicas}")
        ports = tuple(int(p) for p in (remote_ports if remote_ports is not None else preset["ports"]))
        if len(ports) != replicas or len(set(ports)) != replicas:
            raise ValueError(f"remote_ports must be {replicas} distinct ports, got {list(ports)}")
        if int(local_port) + replicas - 1 > 65535:
            raise ValueError("local_port range exceeds 65535")
        util = float(preset["gpu_memory_utilization"] if gpu_memory_utilization is None else gpu_memory_utilization)
        if not 0.0 < util <= 0.5:
            raise ValueError(f"gpu_memory_utilization {util} x {replicas} replicas must fit one GPU (<=0.5 each)")
        lora = bool(preset["enable_lora"] if enable_lora is None else enable_lora)
        n_loras = int(preset["max_loras"] if max_loras is None else max_loras)
        rank = int(preset["max_lora_rank"] if max_lora_rank is None else max_lora_rank)
        script = render_startup_script(
            man, accel=acc, idle_min=idle_min, packing_mode=packing_mode, remote_ports=ports,
            gpu_memory_utilization=util, enable_lora=lora, max_loras=n_loras, max_lora_rank=rank)
    else:
        replicas, ports, lora = 1, (int(remote_port),), bool(enable_lora)
        n_loras = 4 if max_loras is None else int(max_loras)
        rank = 16 if max_lora_rank is None else int(max_lora_rank)
        script = render_startup_script(man, accel=acc, idle_min=idle_min, remote_port=remote_port)

    create_argv = [
        "gcloud", "compute", "instances", "create", name,
        f"--project={proj}",
        f"--zone={chosen_zone}",
        f"--machine-type={acc_cfg['machine_type']}",
        f"--image-family={fam}",
        f"--image-project={proj}",
        f"--boot-disk-size={acc_cfg['boot_disk_gb']}GB",
        "--boot-disk-type=pd-balanced",
        "--boot-disk-auto-delete",
        "--provisioning-model=SPOT",
        "--instance-termination-action=DELETE",
        "--maintenance-policy=TERMINATE",
        f"--max-run-duration={int(max_min) * 60}s",
        "--no-restart-on-failure",
        "--scopes=storage-ro",
        f"--labels=role=voltron-turbo,accel={acc},managed-by=z0int-turbo-iac",
    ]
    ssh_tunnel_argv = [
        "gcloud", "compute", "ssh", name,
        f"--project={proj}",
        f"--zone={chosen_zone}",
        "--quiet",
        "--",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=30",
        *_forward_args(int(local_port), ports),
    ]
    model = man["model"]
    return GcpTurboPlan(
        vm_name=name,
        project=proj,
        zone=chosen_zone,
        zones_tried=zones,
        accel=acc,
        machine_type=acc_cfg["machine_type"],
        image_family=fam,
        image_project=proj,
        boot_disk_gb=int(acc_cfg["boot_disk_gb"]),
        spot_usd_hr=float(acc_cfg["spot_usd_hr"]),
        idle_min=int(idle_min),
        max_min=int(max_min),
        local_port=int(local_port),
        remote_port=int(ports[0]) if packed else int(remote_port),
        model_hf_repo=model["hf_repo"],
        model_hf_rev=model["hf_revision"],
        safetensors_sha256=model["safetensors_sha256"],
        gcs_mirror_uri=model["gcs_mirror_uri"],
        vllm_env=dict(acc_cfg.get("vllm_env") or {}),
        startup_script=script,
        create_argv=create_argv,
        ssh_tunnel_argv=ssh_tunnel_argv,
        packing_mode=packing_mode,
        replicas=replicas,
        enable_lora=lora,
        max_loras=n_loras,
        max_lora_rank=rank,
        remote_ports=ports,
    )


# --------------------------------------------------------------------------------------
# TPU (Spot, Queued Resources by default)
# --------------------------------------------------------------------------------------

def _tpu_region(zone: str) -> str:
    return zone.rsplit("-", 1)[0]


def _check_tpu_guards(
    manifest: Mapping[str, Any], acc: str, acc_cfg: Mapping[str, Any], zones: Sequence[str], *,
    max_min: int, packing_mode: str, tpu_engine: str,
) -> None:
    """Fail closed BEFORE any argv is built: trap regions, v5e in us-east1-d, packing, runtime ceiling."""
    if packing_mode != PACKING_SINGLE:
        raise ValueError(f"packing_mode {packing_mode!r} is GPU-only (MPS); TPU preset {acc!r} requires 'single'")
    if not TPU_MIN_MAX_MIN <= int(max_min) <= TPU_MAX_MAX_MIN:
        raise ValueError(f"TPU max_min must be {TPU_MIN_MAX_MIN}..{TPU_MAX_MAX_MIN} minutes, got {max_min}")
    if tpu_engine not in TPU_ENGINES:
        raise ValueError(f"unknown tpu_engine {tpu_engine!r}; choose from {list(TPU_ENGINES)}")
    traps = tuple(manifest["gcp"].get("tpu_trap_regions") or ())
    for z in zones:
        if _tpu_region(z) in traps:
            raise ValueError(f"zone {z!r} is in TPU trap region {_tpu_region(z)!r} (quota/capacity trap); refusing")
        if str(acc_cfg["accelerator_type"]).startswith("v5litepod") and z == "us-east1-d":
            raise ValueError("v5litepod (v5e) in us-east1-d is a known trap; refusing")


def _tpu_labels(acc: str, max_min: int) -> str:
    return f"role=voltron-turbo,accel={acc},{TPU_FUSE_LABEL},ttl-min={int(max_min)}"


def _tpu_ssh_argv(vm_name: str, zone: str, project: str, *, internal_ips: bool, forward: Sequence[str]) -> list[str]:
    return [
        "gcloud", "compute", "tpus", "tpu-vm", "ssh", vm_name,
        f"--project={project}",
        f"--zone={zone}",
        *(["--internal-ip"] if internal_ips else []),
        "--quiet",
        "--",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=30",
        *forward,
    ]


def _tpu_create_argv(
    acc: str, acc_cfg: Mapping[str, Any], *, name: str, qr_name: str, project: str, zone: str,
    max_min: int, queued: bool, internal_ips: bool,
) -> list[str]:
    labels = f"--labels={_tpu_labels(acc, max_min)}"
    if queued:
        return [
            "gcloud", "compute", "tpus", "queued-resources", "create", qr_name,
            f"--project={project}",
            f"--zone={zone}",
            f"--node-id={name}",
            f"--accelerator-type={acc_cfg['accelerator_type']}",
            f"--runtime-version={acc_cfg['runtime_version']}",
            "--spot",
            *(["--internal-ips"] if internal_ips else []),
            f"--valid-until-duration={int(max_min)}m",
            labels,
            "--async",
        ]
    return [
        "gcloud", "compute", "tpus", "tpu-vm", "create", name,
        f"--project={project}",
        f"--zone={zone}",
        f"--accelerator-type={acc_cfg['accelerator_type']}",
        f"--version={acc_cfg['runtime_version']}",
        "--spot",
        *(["--internal-ips"] if internal_ips else []),
        labels,
    ]


def _build_tpu_plan(
    man: Mapping[str, Any], acc: str, acc_cfg: Mapping[str, Any], *, proj: str, zones: tuple[str, ...],
    idle_min: int, max_min: int, local_port: int, remote_port: int, vm_name: str | None,
    packing_mode: str, queued: bool, tpu_engine: str, xla_cache_uri: str | None, internal_ips: bool,
) -> GcpTurboPlan:
    _check_tpu_guards(man, acc, acc_cfg, zones, max_min=max_min, packing_mode=packing_mode, tpu_engine=tpu_engine)
    zone = zones[0]
    name = vm_name or f"{VM_PREFIX}{acc.replace('_', '-')}-{time.strftime('%m%d%H%M', time.gmtime())}"
    qr_name = f"{name}-qr" if queued else None
    script = render_tpu_startup_script(
        man, accel=acc, vm_name=name, qr_name=qr_name, project=proj, zone=zone, idle_min=idle_min,
        max_min=max_min, remote_port=remote_port, tpu_engine=tpu_engine, xla_cache_uri=xla_cache_uri)
    model = man["model"]
    return GcpTurboPlan(
        vm_name=name, project=proj, zone=zone, zones_tried=zones, accel=acc,
        machine_type=str(acc_cfg["accelerator_type"]), image_family=str(acc_cfg["runtime_version"]),
        image_project="", boot_disk_gb=0,  # TPU VMs use the runtime's default boot disk
        spot_usd_hr=float(acc_cfg["spot_usd_hr"]), idle_min=int(idle_min), max_min=int(max_min),
        local_port=int(local_port), remote_port=int(remote_port),
        model_hf_repo=model["hf_repo"], model_hf_rev=model["hf_revision"],
        safetensors_sha256=model["safetensors_sha256"], gcs_mirror_uri=model["gcs_mirror_uri"],
        vllm_env={}, startup_script=script,
        create_argv=_tpu_create_argv(acc, acc_cfg, name=name, qr_name=qr_name or "", project=proj, zone=zone,
                                     max_min=max_min, queued=queued, internal_ips=internal_ips),
        ssh_tunnel_argv=_tpu_ssh_argv(
            name, zone, proj, internal_ips=internal_ips,
            forward=_forward_args(int(local_port), (int(remote_port),))),
        remote_ports=(int(remote_port),),
        kind="tpu", queued=queued, tpu_engine=tpu_engine, xla_cache_uri=xla_cache_uri,
        internal_ips=internal_ips, accelerator_type=str(acc_cfg["accelerator_type"]),
        runtime_version=str(acc_cfg["runtime_version"]), chips=int(acc_cfg["chips"]),
        topology=str(acc_cfg["topology"]), qr_name=qr_name,
    )


_TPU_REAPER_PY = '''import os, subprocess, time, urllib.request
IDLE_S = max(300, int(os.environ.get("TURBO_IDLE_S", "@@IDLE_S@@")))
MAX_S = int(os.environ.get("TURBO_MAX_S", "@@MAX_S@@"))
PORT = int(os.environ.get("TURBO_PORT", "@@PORT@@"))
ACTIVE = ("vllm:num_requests_running", "vllm:num_requests_waiting", "sglang:num_running_reqs", "sglang:num_queue_reqs")
COUNTERS = ("vllm:request_success_total", "sglang:num_requests_total")
t0 = last_active = time.monotonic()
last_reqs = -1
ticks = 0
served = False  # idle clock starts when the engine first answers; boot (install, weights, XLA compile) is bounded by MAX_S
while True:
    time.sleep(30)
    ticks += 1
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/metrics", timeout=3) as r:
            body = r.read().decode("utf-8", errors="ignore")
        cur = 0
        for ln in body.splitlines():
            val = ln.rsplit(" ", 1)[-1]
            try:
                if ln.startswith(ACTIVE) and float(val) > 0:
                    last_active = time.monotonic()
                if ln.startswith(COUNTERS):
                    cur += int(float(val))
            except ValueError:
                pass
        if last_reqs >= 0 and cur != last_reqs:
            last_active = time.monotonic()
        last_reqs = cur
    except Exception:
        pass
    if ticks % 20 == 0:
        subprocess.run(["bash", "/usr/local/bin/voltron-xla-sync.sh"], check=False)
    now = time.monotonic()
    why = "idle limit" if served and now - last_active >= IDLE_S else "max-run ceiling" if now - t0 >= MAX_S else None
    if why:
        print(f"[voltron-tpu-reaper] {why} reached; self-deleting TPU (halted TPU VMs still bill)", flush=True)
        subprocess.run(["bash", "/usr/local/bin/voltron-self-delete.sh"], check=False)
        break
'''

_TPU_PORTABLE_IDS = (
    '_md() { curl -fsS -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/$1" 2>/dev/null || true; }\n'
    'VOLTRON_PROJECT="$(_md project/project-id)"\n'
    'VOLTRON_ZONE="$(_md instance/zone)"; VOLTRON_ZONE="${VOLTRON_ZONE##*/}"\n'
    'VOLTRON_NODE="$(_md instance/attributes/tpu-node-id)"; VOLTRON_NODE="${VOLTRON_NODE:-$(hostname)}"\n'
    'VOLTRON_QR="$(_md instance/attributes/tpu-qr-name)"\n'
    'VOLTRON_GCS_MIRROR="$(_md instance/attributes/model-gcs-mirror)"\n'
    'XLA_CACHE_URI="$(_md instance/attributes/xla-cache-uri)"')

_TPU_STARTUP_TEMPLATE = '''#!/usr/bin/env bash
set -euo pipefail
exec > >(tee -a /var/log/voltron_turbo_boot.log) 2>&1

# 0. Runaway fuse FIRST (guest halt after @@MAX_MIN@@ min). A halted TPU VM still bills, so step 2 also self-deletes.
shutdown -h +@@MAX_MIN@@ "voltron-turbo runaway fuse" || true
@@IDS_BLOCK@@

export PATH=/opt/voltron-tpu-venv/bin:/usr/local/bin:$PATH
export HF_HUB_ENABLE_HF_TRANSFER=1
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
export CLOUDSDK_STORAGE_THREAD_COUNT=16
export PJRT_DEVICE=TPU
mkdir -p /var/log/voltron-turbo "@@XLA_LOCAL@@" "@@XLA_LOCAL@@/jax" /opt/models/voltron-1.3-mini
MODEL_DIR=/opt/models/voltron-1.3-mini

# 1. Persistent XLA compile cache (cold v6e compile is minutes; a warm cache makes respawns cheap).
@@XLA_BLOCK@@

# 2. Self-deleting dead-man reaper (armed BEFORE the long install/download): idle >= @@IDLE_MIN@@ min once serving, or ceiling @@MAX_MIN@@ min => delete the TPU via API.
cat > /usr/local/bin/voltron-xla-sync.sh <<'SYNCEOF'
#!/usr/bin/env bash
@@XLA_PUSH@@
SYNCEOF
cat > /usr/local/bin/voltron-self-delete.sh <<'DELEOF'
#!/usr/bin/env bash
set +e
bash /usr/local/bin/voltron-xla-sync.sh
@@DELETE_CMDS@@
shutdown -h now
DELEOF
chmod +x /usr/local/bin/voltron-xla-sync.sh /usr/local/bin/voltron-self-delete.sh
cat > /usr/local/bin/voltron-tpu-reaper.py <<'PYEOF'
@@REAPER@@PYEOF
nohup python3 /usr/local/bin/voltron-tpu-reaper.py >/var/log/voltron-turbo/reaper.log 2>&1 &

# 3. Python env + engine (@@ENGINE@@) on the TPU runtime image.
VENV=/opt/voltron-tpu-venv
if [ ! -x "$VENV/bin/python" ]; then
  echo "[turbo-boot] bootstrapping $VENV with uv"
  command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
  uv venv "$VENV" --python 3.11
  source "$VENV/bin/activate"
  uv pip install huggingface_hub hf_transfer
  @@ENGINE_INSTALL@@
fi
source "$VENV/bin/activate"

# 4. SHA-256 verified weights: regional GCS mirror (fast) -> HuggingFace Hub fallback.
if [ ! -f "$MODEL_DIR/model.safetensors" ]; then
  echo "[turbo-boot] fetching @@HF_REPO@@@@@HF_REV@@"
  if [ -z "@@GCS_MIRROR@@" ] || ! gcloud storage rsync -r -q "@@GCS_MIRROR@@" "$MODEL_DIR"; then
    echo "[turbo-boot] GCS mirror unavailable; falling back to HuggingFace Hub"
    python -c "from huggingface_hub import snapshot_download; snapshot_download('@@HF_REPO@@', revision='@@HF_REV@@', local_dir='$MODEL_DIR')"
  fi
fi
echo "@@SHA@@  $MODEL_DIR/model.safetensors" | sha256sum -c -

# 5. Launch @@ENGINE@@ bound ONLY to loopback 127.0.0.1:@@PORT@@ (reach it over the private SSH tunnel).
echo "[turbo-boot] starting @@ENGINE@@ on 127.0.0.1:@@PORT@@ (accel=@@ACCEL@@ chips=@@CHIPS@@)"
@@LAUNCH@@
'''


def _tpu_engine_launch(engine: str, *, chips: int, port: int, max_model_len: int, max_num_seqs: int) -> str:
    if engine == "vllm_tpu":
        return (
            'nohup vllm serve "$MODEL_DIR" \\\n'
            "  --served-model-name voltron-1.3-mini \\\n  --trust-remote-code \\\n  --dtype bfloat16 \\\n"
            "  --enable-prefix-caching \\\n"
            f"  --tensor-parallel-size {chips} \\\n"
            f"  --max-model-len {max_model_len} \\\n  --max-num-seqs {max_num_seqs} \\\n"
            f"  --host 127.0.0.1 \\\n  --port {port} \\\n"
            "  >/var/log/voltron-turbo/engine.log 2>&1 &")
    if engine == "sglang_jax":
        return (
            'nohup python3 -m sgl_jax.launch_server --model-path "$MODEL_DIR" \\\n'
            "  --served-model-name voltron-1.3-mini \\\n  --trust-remote-code \\\n  --dtype bfloat16 \\\n"
            f"  --device tpu \\\n  --tp-size {chips} \\\n"
            f"  --host 127.0.0.1 \\\n  --port {port} \\\n"
            "  >/var/log/voltron-turbo/engine.log 2>&1 &")
    if engine == "jax_voltron":
        return (
            'nohup python3 -m voltron_jax.serve --model-dir "$MODEL_DIR" \\\n'
            "  --served-model-name voltron-1.3-mini \\\n"
            f"  --tensor-parallel-size {chips} \\\n"
            f"  --host 127.0.0.1 \\\n  --port {port} \\\n"
            "  >/var/log/voltron-turbo/engine.log 2>&1 &")
    raise ValueError(f"unknown tpu_engine {engine!r}; choose from {list(TPU_ENGINES)}")


def _tpu_engine_install(manifest: Mapping[str, Any], engine: str) -> str:
    if engine == "jax_voltron":
        return (
            'SPEC="$(curl -fsS -H Metadata-Flavor:Google http://metadata.google.internal/computeMetadata/v1/instance/attributes/jax-voltron-pip-spec || true)"\n'
            '  [ -n "$SPEC" ] && uv pip install $SPEC\n'
            "  python -c 'import voltron_jax' || { echo '[turbo-boot] jax_voltron engine missing (set instance metadata jax-voltron-pip-spec)'; exit 1; }")
    return manifest["gcp"]["tpu_engines"][engine]["install"]


def render_tpu_startup_script(
    manifest: Mapping[str, Any],
    *,
    accel: str,
    vm_name: str,
    project: str,
    zone: str,
    qr_name: str | None = None,
    idle_min: int = 20,
    max_min: int = 90,
    remote_port: int = DEFAULT_REMOTE_PORT,
    tpu_engine: str = "vllm_tpu",
    xla_cache_uri: str | None = None,
    portable: bool = False,
) -> str:
    """Deterministic TPU VM startup script: fuse -> XLA cache -> engine -> verified weights -> self-deleting reaper -> serve.

    `portable=True` (used by the Terraform export) embeds no project/zone/bucket: the guest reads them from the
    instance metadata server (`model-gcs-mirror`, `xla-cache-uri`, `tpu-node-id`, `tpu-qr-name`).
    """
    model = manifest["model"]
    acc_cfg = manifest["gcp"]["accelerators"][accel]
    if acc_cfg.get("kind", "gpu") != "tpu":
        raise ValueError(f"{accel!r} is not a TPU preset")
    if tpu_engine not in TPU_ENGINES:
        raise ValueError(f"unknown tpu_engine {tpu_engine!r}; choose from {list(TPU_ENGINES)}")
    local = TPU_XLA_LOCAL_DIR
    if portable:
        ids_block = _TPU_PORTABLE_IDS
        xla_block = (
            'if [ -n "$XLA_CACHE_URI" ]; then\n'
            '  export JAX_COMPILATION_CACHE_DIR="${XLA_CACHE_URI%/}/jax"\n'
            f'  gcloud storage rsync -r -q "${{XLA_CACHE_URI%/}}/vllm" "{local}" || echo "[turbo-boot] no warm XLA cache yet"\n'
            'else\n'
            f'  export JAX_COMPILATION_CACHE_DIR="{local}/jax"\n'
            'fi\n'
            f'export VLLM_XLA_CACHE_PATH="{local}"')
        xla_push = (_TPU_PORTABLE_IDS + "\n"
                    f'[ -n "$XLA_CACHE_URI" ] && gcloud storage rsync -r -q "{local}" "${{XLA_CACHE_URI%/}}/vllm" || true')
        base = '--project="$VOLTRON_PROJECT" --zone="$VOLTRON_ZONE"'
        delete_cmds = [_TPU_PORTABLE_IDS,
                       f'[ -n "$VOLTRON_QR" ] && gcloud compute tpus queued-resources delete "$VOLTRON_QR" {base} --force --quiet',
                       f'gcloud compute tpus tpu-vm delete "$VOLTRON_NODE" {base} --quiet']
        gcs_mirror = "${VOLTRON_GCS_MIRROR}"
    else:
        ids_block = ""
        gcs_mirror = model["gcs_mirror_uri"]
        if xla_cache_uri:
            uri = xla_cache_uri.rstrip("/")
            xla_block = (
                f'export JAX_COMPILATION_CACHE_DIR="{uri}/jax"\n'
                f'export VLLM_XLA_CACHE_PATH="{local}"\n'
                f'gcloud storage rsync -r -q "{uri}/vllm" "{local}" || echo "[turbo-boot] no warm XLA cache at {uri}/vllm yet"')
            xla_push = f'gcloud storage rsync -r -q "{local}" "{uri}/vllm" || true'
        else:
            xla_block = f'export JAX_COMPILATION_CACHE_DIR="{local}/jax"\nexport VLLM_XLA_CACHE_PATH="{local}"'
            xla_push = "true  # no --xla-cache-uri: compile cache is VM-local and dies with the TPU"
        base = f"--project={project} --zone={zone}"
        delete_cmds = []
        if qr_name:
            delete_cmds.append(f"gcloud compute tpus queued-resources delete {qr_name} {base} --force --quiet")
        delete_cmds.append(f"gcloud compute tpus tpu-vm delete {vm_name} {base} --quiet")
    launch = _tpu_engine_launch(
        tpu_engine, chips=int(acc_cfg["chips"]), port=int(remote_port),
        max_model_len=int(acc_cfg.get("max_model_len", TPU_DEFAULT_MAX_MODEL_LEN)),
        max_num_seqs=int(acc_cfg.get("max_num_seqs", TPU_DEFAULT_MAX_NUM_SEQS)))
    reaper = (_TPU_REAPER_PY.replace("@@IDLE_S@@", str(int(idle_min) * 60))
              .replace("@@MAX_S@@", str(int(max_min) * 60)).replace("@@PORT@@", str(int(remote_port))))
    subs = {
        "MAX_MIN": str(int(max_min)), "IDLE_MIN": str(int(idle_min)), "XLA_LOCAL": local, "XLA_BLOCK": xla_block,
        "XLA_PUSH": xla_push, "ENGINE": tpu_engine, "ENGINE_INSTALL": _tpu_engine_install(manifest, tpu_engine),
        "HF_REPO": model["hf_repo"], "HF_REV": model["hf_revision"], "GCS_MIRROR": gcs_mirror, "IDS_BLOCK": ids_block,
        "SHA": model["safetensors_sha256"], "DELETE_CMDS": "\n".join(delete_cmds), "REAPER": reaper,
        "PORT": str(int(remote_port)), "ACCEL": accel, "CHIPS": str(int(acc_cfg["chips"])), "LAUNCH": launch,
    }
    out = _TPU_STARTUP_TEMPLATE
    for k, v in subs.items():
        out = out.replace(f"@@{k}@@", v)
    return out


def _forward_args(local_port: int, remote_ports: Sequence[int]) -> list[str]:
    """`-fNL` for the primary port, `-L` for every extra replica (local_port+idx -> remote_ports[idx])."""
    out = ["-fNL", f"127.0.0.1:{local_port}:127.0.0.1:{remote_ports[0]}"]
    for idx, rp in enumerate(remote_ports[1:], start=1):
        out += ["-L", f"127.0.0.1:{local_port + idx}:127.0.0.1:{rp}"]
    return out


def _run_cmd(argv: Sequence[str], *, timeout_s: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout_s)


def list_turbo_vms(project: str | None = None, *, manifest_path: Path | None = None) -> list[dict[str, Any]]:
    man = load_iac_manifest(manifest_path)
    proj = project or os.environ.get("VOLTRON_GCP_PROJECT") or man["gcp"]["default_project"]
    if not shutil.which("gcloud"):
        return []
    proc = _run_cmd(
        [
            "gcloud", "compute", "instances", "list",
            f"--project={proj}",
            f"--filter=name~^{VM_PREFIX}",
            "--format=json(name,zone,machineType,status,creationTimestamp,labels)",
        ],
        timeout_s=20.0,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    rows = json.loads(proc.stdout)
    out = []
    for r in rows:
        out.append({
            "name": r.get("name"),
            "zone": str(r.get("zone") or "").rsplit("/", 1)[-1],
            "machine_type": str(r.get("machineType") or "").rsplit("/", 1)[-1],
            "status": r.get("status"),
            "created": r.get("creationTimestamp"),
            "labels": r.get("labels") or {},
            "project": proj,
        })
    return out


def _tpu_scan_zones(man: Mapping[str, Any], extra: Sequence[str] = ()) -> list[str]:
    seen: dict[str, None] = {}
    for cfg in man["gcp"]["accelerators"].values():
        if cfg.get("kind", "gpu") == "tpu":
            for z in cfg.get("zones") or ():
                seen.setdefault(z)
    for z in extra:
        seen.setdefault(z)
    return list(seen)


def _list_tpu_rows(
    sub: Sequence[str], project: str | None, manifest_path: Path | None, zones: Sequence[str] | None,
) -> list[dict[str, Any]]:
    man = load_iac_manifest(manifest_path)
    proj = project or os.environ.get("VOLTRON_GCP_PROJECT") or man["gcp"]["default_project"]
    if not shutil.which("gcloud"):
        return []
    out: list[dict[str, Any]] = []
    for z in (zones or _tpu_scan_zones(man)):
        proc = _run_cmd(
            ["gcloud", "compute", "tpus", *sub, "list", f"--project={proj}", f"--zone={z}",
             f"--filter=name~{VM_PREFIX}", "--format=json"],
            timeout_s=20.0,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            continue
        try:
            rows = json.loads(proc.stdout)
        except ValueError:
            continue
        for r in rows:
            state = r.get("state")
            if isinstance(state, dict):  # queued resources report {"state": "ACTIVE"}
                state = state.get("state")
            out.append({
                "name": str(r.get("name") or "").rsplit("/", 1)[-1],
                "zone": z,
                "state": state,
                "accelerator_type": r.get("acceleratorType"),
                "created": r.get("createTime"),
                "labels": r.get("labels") or {},
                "project": proj,
            })
    return out


def list_turbo_tpus(project: str | None = None, *, manifest_path: Path | None = None,
                    zones: Sequence[str] | None = None) -> list[dict[str, Any]]:
    """`voltron-turbo-*` TPU VM nodes across every zone the manifest's TPU presets use."""
    return _list_tpu_rows(["tpu-vm"], project, manifest_path, zones)


def list_turbo_queued_resources(project: str | None = None, *, manifest_path: Path | None = None,
                                zones: Sequence[str] | None = None) -> list[dict[str, Any]]:
    """`voltron-turbo-*` TPU Queued Resources (a QR can bill/provision with no node yet)."""
    return _list_tpu_rows(["queued-resources"], project, manifest_path, zones)


def _local_endpoint_alive(port: int) -> tuple[bool, list[str]]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return True, [str(m["id"]) for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]
    except Exception:
        return False, []


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def ensure_ssh_tunnel(vm_name: str, zone: str, project: str, *, local_port: int = DEFAULT_LOCAL_TUNNEL_PORT,
                      remote_port: int = DEFAULT_REMOTE_PORT, remote_ports: Sequence[int] | None = None,
                      tpu: bool = False, internal_ips: bool = True) -> str:
    """Forward one or more replica ports; returns the primary URL (local_port)."""
    rports = tuple(int(p) for p in remote_ports) if remote_ports else (int(remote_port),)
    ok, _ = _local_endpoint_alive(local_port)
    if ok and all(_port_open(local_port + i) for i in range(1, len(rports))):
        return f"http://127.0.0.1:{local_port}/v1"
    if not any(_port_open(local_port + i) for i in range(len(rports))):
        if tpu:
            argv = _tpu_ssh_argv(vm_name, zone, project, internal_ips=internal_ips,
                                 forward=_forward_args(local_port, rports))
        else:
            argv = [
                "gcloud", "compute", "ssh", vm_name,
                f"--project={project}",
                f"--zone={zone}",
                "--quiet",
                "--",
                "-o", "BatchMode=yes",
                "-o", "ExitOnForwardFailure=yes",
                "-o", "ServerAliveInterval=30",
                *_forward_args(local_port, rports),
            ]
        proc = _run_cmd(argv, timeout_s=30.0)
        if proc.returncode != 0:
            raise RuntimeError(f"SSH tunnel failed ({vm_name}/{zone}): {proc.stderr.strip()[:250]}")
    return f"http://127.0.0.1:{local_port}/v1"


def gcp_up(
    *,
    accel: str = "l4",
    project: str | None = None,
    zone: str | None = None,
    idle_min: int = 20,
    max_min: int = 90,
    local_port: int = DEFAULT_LOCAL_TUNNEL_PORT,
    wait_ready_s: int = 240,
    yes: bool = False,
    manifest_path: Path | None = None,
    packing_mode: str = PACKING_SINGLE,
    enable_lora: bool | None = None,
    queued: bool = True,
    tpu_engine: str = "vllm_tpu",
    xla_cache_uri: str | None = None,
) -> dict[str, Any]:
    """Reuse a warm `voltron-turbo-*` VM/TPU in <1s, or provision a Spot GPU VM / TPU via declarative IaC."""
    plan = build_gcp_plan(
        accel=accel,
        project=project,
        zone=zone,
        idle_min=idle_min,
        max_min=max_min,
        local_port=local_port,
        manifest_path=manifest_path,
        packing_mode=packing_mode,
        enable_lora=enable_lora,
        queued=queued,
        tpu_engine=tpu_engine,
        xla_cache_uri=xla_cache_uri,
    )
    if plan.kind == "tpu":
        return _gcp_up_tpu(plan, wait_ready_s=wait_ready_s, yes=yes, manifest_path=manifest_path)
    tun_kw = {"remote_ports": plan.remote_ports} if len(plan.remote_ports) > 1 else {}
    extra_eps = [f"http://127.0.0.1:{local_port + i}/v1" for i in range(len(plan.remote_ports))]

    # 0. Instant warm reuse (<1s)!
    running = [v for v in list_turbo_vms(plan.project, manifest_path=manifest_path) if v.get("status") == "RUNNING"]
    if running:
        vm = running[0]
        endpoint = ensure_ssh_tunnel(vm["name"], vm["zone"], plan.project, local_port=local_port, **tun_kw)
        ok, models = _local_endpoint_alive(local_port)
        return {
            "ok": ok,
            "action": "reused_warm_vm",
            "vm": vm,
            "endpoint": endpoint,
            "models": models,
            "router_bypassed": True,
            **({"endpoints": extra_eps} if tun_kw else {}),
        }

    if not yes:
        return {
            "ok": False,
            "action": "spend_confirmation_required",
            "message": (
                f"No warm {VM_PREFIX}* VM is running. Pass --yes to provision Spot {plan.accel} "
                f"({plan.machine_type}, ~${plan.spot_usd_hr:.2f}/hr, idle reap {plan.idle_min}m, "
                f"hard cap {plan.max_min}m) via IaC."
            ),
            "plan": {
                "vm_name": plan.vm_name,
                "project": plan.project,
                "zones": list(plan.zones_tried),
                "machine_type": plan.machine_type,
                "image_family": plan.image_family,
                "spot_usd_hr": plan.spot_usd_hr,
                "max_cost_usd": round(plan.spot_usd_hr * (plan.max_min / 60.0), 2),
                "create_cmd": " ".join(plan.create_argv),
            },
        }

    if not shutil.which("gcloud"):
        raise RuntimeError("gcloud CLI not found on PATH")

    # 1. Multi-zone Spot failover provisioning
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, encoding="utf-8") as tf:
        tf.write(plan.startup_script)
        script_path = tf.name

    created_zone = None
    errors: list[str] = []
    try:
        for z in plan.zones_tried:
            argv = [
                a if not a.startswith("--zone=") else f"--zone={z}"
                for a in plan.create_argv
            ] + [f"--metadata-from-file=startup-script={script_path}"]
            proc = _run_cmd(argv, timeout_s=90.0)
            if proc.returncode == 0:
                created_zone = z
                break
            errors.append(f"{z}: {(proc.stderr or proc.stdout).strip()[:160]}")
    finally:
        try:
            os.unlink(script_path)
        except OSError:
            pass

    if not created_zone:
        raise RuntimeError(f"Spot create failed across zones {plan.zones_tried}: " + " | ".join(errors))

    # 2. Establish private SSH tunnel and wait for /v1/models health (bounded!)
    t0 = time.monotonic()
    endpoint = f"http://127.0.0.1:{local_port}/v1"
    models: list[str] = []
    ready = False
    while time.monotonic() - t0 < wait_ready_s:
        try:
            endpoint = ensure_ssh_tunnel(plan.vm_name, created_zone, plan.project, local_port=local_port, **tun_kw)
            ok, models = _local_endpoint_alive(local_port)
            if ok and models:
                ready = True
                break
        except Exception:
            pass
        time.sleep(5)

    return {
        "ok": ready,
        "action": "provisioned_spot_vm",
        "vm_name": plan.vm_name,
        "zone": created_zone,
        "project": plan.project,
        "machine_type": plan.machine_type,
        "spot_usd_hr": plan.spot_usd_hr,
        "boot_s": round(time.monotonic() - t0, 1),
        "endpoint": endpoint,
        "models": models,
        "router_bypassed": True,
        **({"endpoints": extra_eps} if tun_kw else {}),
    }


def _gcp_up_tpu(plan: GcpTurboPlan, *, wait_ready_s: int, yes: bool, manifest_path: Path | None) -> dict[str, Any]:
    """TPU lifecycle: reuse READY node -> refuse duplicate live QR -> confirm spend -> create -> bounded wait."""
    tun_kw = {"tpu": True, "internal_ips": plan.internal_ips}
    ready_nodes = [n for n in list_turbo_tpus(plan.project, manifest_path=manifest_path) if n.get("state") == "READY"]
    if ready_nodes:
        node = ready_nodes[0]
        endpoint = ensure_ssh_tunnel(node["name"], node["zone"], plan.project, local_port=plan.local_port,
                                     remote_port=plan.remote_port, **tun_kw)
        ok, models = _local_endpoint_alive(plan.local_port)
        return {"ok": ok, "action": "reused_warm_tpu", "tpu": node, "endpoint": endpoint,
                "models": models, "router_bypassed": True}
    live_qrs = [q for q in list_turbo_queued_resources(plan.project, manifest_path=manifest_path)
                if q.get("state") in TPU_QR_LIVE_STATES]
    if live_qrs:
        return {"ok": False, "action": "queued_resource_pending", "queued_resources": live_qrs,
                "message": "A live voltron-turbo queued resource already exists; not creating a duplicate. "
                           "Check `z0int turbo gcp status` or remove it with `z0int turbo gcp down --all`."}
    max_cost = round(plan.spot_usd_hr * (plan.max_min / 60.0), 2)
    if not yes:
        return {
            "ok": False,
            "action": "spend_confirmation_required",
            "message": (
                f"No warm TPU is READY. Pass --yes to provision Spot {plan.accel} ({plan.accelerator_type}, "
                f"~${plan.spot_usd_hr:.2f}/hr, {'queued' if plan.queued else 'direct'}, "
                f"idle self-delete {plan.idle_min}m, hard cap {plan.max_min}m) via IaC."
            ),
            "plan": {
                "vm_name": plan.vm_name, "qr_name": plan.qr_name, "project": plan.project,
                "zones": list(plan.zones_tried), "accelerator_type": plan.accelerator_type,
                "runtime_version": plan.runtime_version, "tpu_engine": plan.tpu_engine,
                "spot_usd_hr": plan.spot_usd_hr, "max_cost_usd": max_cost,
                "create_cmd": " ".join(plan.create_argv),
            },
        }
    if not shutil.which("gcloud"):
        raise RuntimeError("gcloud CLI not found on PATH")
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False, encoding="utf-8") as tf:
        tf.write(plan.startup_script)
        script_path = tf.name
    created_zone = None
    errors: list[str] = []
    try:
        for z in plan.zones_tried:
            argv = [f"--zone={z}" if a.startswith("--zone=") else a for a in plan.create_argv]
            argv.append(f"--metadata-from-file=startup-script={script_path}")
            proc = _run_cmd(argv, timeout_s=90.0)
            if proc.returncode == 0:
                created_zone = z
                break
            errors.append(f"{z}: {(proc.stderr or proc.stdout).strip()[:160]}")
    finally:
        try:
            os.unlink(script_path)
        except OSError:
            pass
    if not created_zone:
        raise RuntimeError(f"Spot TPU create failed across zones {plan.zones_tried}: " + " | ".join(errors))

    t0 = time.monotonic()
    endpoint = f"http://127.0.0.1:{plan.local_port}/v1"
    models: list[str] = []
    ready = False
    while time.monotonic() - t0 < wait_ready_s:
        try:
            nodes = [n for n in list_turbo_tpus(plan.project, manifest_path=manifest_path, zones=[created_zone])
                     if n.get("name") == plan.vm_name and n.get("state") == "READY"]
            if nodes:
                endpoint = ensure_ssh_tunnel(plan.vm_name, created_zone, plan.project, local_port=plan.local_port,
                                             remote_port=plan.remote_port, **tun_kw)
                ok, models = _local_endpoint_alive(plan.local_port)
                if ok and models:
                    ready = True
                    break
        except Exception:
            pass
        time.sleep(5)
    return {
        "ok": ready,
        "action": "queued_spot_tpu" if plan.queued else "provisioned_spot_tpu",
        "vm_name": plan.vm_name,
        "qr_name": plan.qr_name,
        "zone": created_zone,
        "project": plan.project,
        "accelerator_type": plan.accelerator_type,
        "spot_usd_hr": plan.spot_usd_hr,
        "max_cost_usd": max_cost,
        "boot_s": round(time.monotonic() - t0, 1),
        "endpoint": endpoint,
        "models": models,
        "router_bypassed": True,
        **({} if ready else {"hint": "Not ready yet (queued Spot capacity can take a while). Re-run `gcp up` to reuse, or `gcp down --all`."}),
    }


def gcp_down(
    *,
    project: str | None = None,
    vm_name: str | None = None,
    local_port: int = DEFAULT_LOCAL_TUNNEL_PORT,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Delete `voltron-turbo-*` TPU queued resources (--force), TPU VMs and GCE VMs; close the local SSH tunnel.

    Queued resources go first: a QR with `--force` also removes its node, and deleting only the node would let
    the QR re-provision.
    """
    man = load_iac_manifest(manifest_path)
    proj = project or os.environ.get("VOLTRON_GCP_PROJECT") or man["gcp"]["default_project"]

    def _match(row: Mapping[str, Any]) -> bool:
        return not vm_name or row["name"] in (vm_name, f"{vm_name}-qr")

    deleted_qrs: list[dict[str, Any]] = []
    for q in (r for r in list_turbo_queued_resources(proj, manifest_path=manifest_path) if _match(r)):
        proc = _run_cmd(
            ["gcloud", "compute", "tpus", "queued-resources", "delete", q["name"],
             f"--project={proj}", f"--zone={q['zone']}", "--force", "--quiet"],
            timeout_s=180.0,
        )
        deleted_qrs.append({"name": q["name"], "zone": q["zone"], "ok": proc.returncode == 0, "err": proc.stderr.strip()[:160] or None})

    deleted_tpus: list[dict[str, Any]] = []
    for t in (r for r in list_turbo_tpus(proj, manifest_path=manifest_path) if _match(r)):
        proc = _run_cmd(
            ["gcloud", "compute", "tpus", "tpu-vm", "delete", t["name"],
             f"--project={proj}", f"--zone={t['zone']}", "--quiet"],
            timeout_s=180.0,
        )
        deleted_tpus.append({"name": t["name"], "zone": t["zone"], "ok": proc.returncode == 0, "err": proc.stderr.strip()[:160] or None})

    vms = list_turbo_vms(proj, manifest_path=manifest_path)
    targets = [v for v in vms if (not vm_name or v["name"] == vm_name)]
    deleted: list[dict[str, Any]] = []
    for v in targets:
        proc = _run_cmd(
            [
                "gcloud", "compute", "instances", "delete", v["name"],
                f"--project={proj}",
                f"--zone={v['zone']}",
                "--delete-disks=all",
                "--quiet",
            ],
            timeout_s=90.0,
        )
        deleted.append({"name": v["name"], "zone": v["zone"], "ok": proc.returncode == 0, "err": proc.stderr.strip()[:160] or None})

    # Clean up local tunnel process if listening on local_port
    if shutil.which("pkill"):
        subprocess.run(["pkill", "-f", f"127.0.0.1:{local_port}:127.0.0.1:"], check=False, capture_output=True)

    remaining = list_turbo_vms(proj, manifest_path=manifest_path)
    remaining_tpus = list_turbo_tpus(proj, manifest_path=manifest_path)
    remaining_qrs = list_turbo_queued_resources(proj, manifest_path=manifest_path)
    return {
        "ok": not (remaining or remaining_tpus or remaining_qrs),
        "deleted": deleted,
        "deleted_tpus": deleted_tpus,
        "deleted_queued_resources": deleted_qrs,
        "remaining": remaining,
        "remaining_tpus": remaining_tpus,
        "remaining_queued_resources": remaining_qrs,
    }


def gcp_status(
    *,
    project: str | None = None,
    local_port: int = DEFAULT_LOCAL_TUNNEL_PORT,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    man = load_iac_manifest(manifest_path)
    proj = project or os.environ.get("VOLTRON_GCP_PROJECT") or man["gcp"]["default_project"]
    vms = list_turbo_vms(proj, manifest_path=manifest_path)
    tun_ok, tun_models = _local_endpoint_alive(local_port)
    golden_ok = False
    if shutil.which("gcloud"):
        p = _run_cmd(
            [
                "gcloud", "compute", "images", "describe-from-family", man["gcp"]["image_family"],
                f"--project={proj}",
                "--format=value(name,status)",
            ],
            timeout_s=15.0,
        )
        golden_ok = p.returncode == 0 and "READY" in p.stdout
        golden_info = p.stdout.strip() if p.returncode == 0 else p.stderr.strip()[:160]
    else:
        golden_info = "gcloud not installed"

    return {
        "project": proj,
        "image_family": man["gcp"]["image_family"],
        "golden_image_ready": golden_ok,
        "golden_image_info": golden_info,
        "running_vms": vms,
        "running_tpus": list_turbo_tpus(proj, manifest_path=manifest_path),
        "queued_resources": list_turbo_queued_resources(proj, manifest_path=manifest_path),
        "local_tunnel": {
            "endpoint": f"http://127.0.0.1:{local_port}/v1",
            "alive": tun_ok,
            "models": tun_models,
        },
        "iac_manifest": str(manifest_path or DEFAULT_MANIFEST_PATH),
    }


def audit_mirrors(*, manifest_path: Path | None = None, sync_gdrive: str | None = None) -> dict[str, Any]:
    """Audit artifact durability across GitHub, HuggingFace, GCS, and Google Drive (rclone)."""
    man = load_iac_manifest(manifest_path)
    iac_dir = (manifest_path or DEFAULT_MANIFEST_PATH).parent
    mirrors = man["mirrors"]

    # Check rclone remotes (Google Drive / external cloud backup)
    rclone_bin = shutil.which("rclone")
    remotes: list[str] = []
    if rclone_bin:
        p = _run_cmd([rclone_bin, "listremotes"], timeout_s=5.0)
        if p.returncode == 0:
            remotes = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]

    sync_result = None
    if sync_gdrive:
        if not rclone_bin:
            sync_result = {"ok": False, "error": "rclone not installed"}
        else:
            p = _run_cmd([rclone_bin, "copy", str(iac_dir), sync_gdrive], timeout_s=60.0)
            sync_result = {
                "ok": p.returncode == 0,
                "dest": sync_gdrive,
                "stderr": p.stderr.strip()[:200] or None,
            }

    # Check GCS mirror existence cleanly if gcloud is available
    gcs_ok = None
    if shutil.which("gcloud"):
        p = _run_cmd(["gcloud", "storage", "ls", mirrors["gcs_primary_mirror"] + "/model.safetensors"], timeout_s=15.0)
        gcs_ok = p.returncode == 0

    return {
        "manifest": str(manifest_path or DEFAULT_MANIFEST_PATH),
        "model_pin": {
            "hf_repo": man["model"]["hf_repo"],
            "hf_revision": man["model"]["hf_revision"],
            "safetensors_sha256": man["model"]["safetensors_sha256"],
        },
        "github": {
            "iac_repo": mirrors["github_iac"],
            "mlx_engine_repo": mirrors["github_mlx_engine"],
            "iac_files_present": sorted(f.name for f in iac_dir.iterdir() if f.is_file()),
        },
        "huggingface": {
            "weights_url": mirrors["huggingface_weights"],
            "pinned": True,
        },
        "gcs": {
            "primary_mirror": mirrors["gcs_primary_mirror"],
            "verified_present": gcs_ok,
            "regional_buckets": mirrors["gcs_regional_buckets"],
        },
        "gdrive_rclone": {
            "rclone_installed": bool(rclone_bin),
            "configured_remotes": remotes,
            "sync_result": sync_result,
            "setup_hint": None if remotes else "Run `rclone config` to add a `gdrive:` remote, then `z0int turbo mirrors --sync-gdrive gdrive:z0-voltron-turbo`",
        },
    }


# --------------------------------------------------------------------------------------
# TPU blueprint export (Terraform / SkyPilot / GKE LeaderWorkerSet + Cluster Toolkit)
# --------------------------------------------------------------------------------------

EXPORT_FORMATS = ("terraform", "skypilot", "gke-lws")


def _tpu_family(acc_cfg: Mapping[str, Any]) -> str:
    at = str(acc_cfg["accelerator_type"])
    return "v5e" if at.startswith("v5litepod") else at.split("-", 1)[0]


def _fill(template: str, subs: Mapping[str, str]) -> str:
    for k, v in subs.items():
        template = template.replace(f"@@{k}@@", v)
    return template


_EXPORT_HEADER = (
    "# Generated by `z0int turbo gcp export` from deploy/iac/voltron-turbo/manifest.json. Do not hand-edit:\n"
    "# regenerate instead (a test fails on drift). Parameterized: no project, bucket or personal IDs live here.\n")

_TF_MAIN = _EXPORT_HEADER + '''
terraform {
  required_version = ">= 1.4"
  required_providers {
    google-beta = {
      source  = "hashicorp/google-beta"
      version = ">= 6.0.0"
    }
  }
}

provider "google-beta" {
  project = var.project_id
  region  = local.region
}

locals {
  region    = join("-", slice(split("-", var.zone), 0, 2))
  qr_id     = "${var.node_id}-qr"
  is_queued = var.provisioning_mode == "queued"
  labels = {
    role         = "voltron-turbo"
    accel        = var.accel_label
    "managed-by" = "z0int-turbo-iac"
    "ttl-min"    = tostring(var.max_minutes)
  }
  labels_csv = join(",", [for k, v in local.labels : "${k}=${v}"])
  metadata_pairs = concat(
    ["tpu-node-id=${var.node_id}", "tpu-qr-name=${local.qr_id}"],
    var.model_gcs_mirror_uri == "" ? [] : ["model-gcs-mirror=${var.model_gcs_mirror_uri}"],
    var.xla_cache_uri == "" ? [] : ["xla-cache-uri=${var.xla_cache_uri}"],
  )
  # Fail-closed capacity traps (see manifest gcp.tpu_trap_regions).
  tpu_trap_regions = @@TRAP_REGIONS@@
  # Exact guardrail-complete Spot Queued Resource argv (no --valid-until-time alongside --valid-until-duration).
  queued_create_argv = concat(
    [
      "gcloud", "compute", "tpus", "queued-resources", "create", local.qr_id,
      "--project=${var.project_id}",
      "--zone=${var.zone}",
      "--node-id=${var.node_id}",
      "--accelerator-type=${var.accelerator_type}",
      "--runtime-version=${var.runtime_version}",
      "--spot",
      "--internal-ips",
      "--valid-until-duration=${var.max_minutes}m",
      "--labels=${local.labels_csv}",
      "--metadata=${join(",", local.metadata_pairs)}",
      "--metadata-from-file=startup-script=startup.sh",
    ],
    var.network == "default" ? [] : ["--network=${var.network}"],
    var.subnetwork == "" ? [] : ["--subnetwork=${var.subnetwork}"],
    var.service_account_email == "" ? [] : [
      "--service-account=${var.service_account_email}",
      "--service-account-scopes=https://www.googleapis.com/auth/cloud-platform",
    ],
    ["--async"],
  )
  queued_create_command = join(" ", local.queued_create_argv)
}

# Default queued mode (provisioning_mode = "queued").
# hashicorp/google-beta's `google_tpu_v2_queued_resource` schema exposes only name/zone/project/tpu.node_spec
# (no spot, queueing_policy, labels, scheduling_config, service_account, or metadata), so instantiating it
# would create an unlabelled, TTL-less on-demand TPU. Built-in `terraform_data` enforces all fail-closed
# preconditions at plan time and emits the exact Spot `gcloud compute tpus queued-resources create` command.
resource "terraform_data" "voltron_turbo_queued_plan" {
  count = local.is_queued ? 1 : 0

  input = {
    queued_resource_id = local.qr_id
    node_id            = var.node_id
    zone               = var.zone
    accelerator_type   = var.accelerator_type
    runtime_version    = var.runtime_version
    max_minutes        = var.max_minutes
    labels             = local.labels
    create_command     = local.queued_create_command
  }

  lifecycle {
    precondition {
      condition     = !contains(local.tpu_trap_regions, local.region)
      error_message = "Zone is in a TPU trap region (${join(", ", local.tpu_trap_regions)}); refusing."
    }
    precondition {
      condition     = !(startswith(var.accelerator_type, "v5litepod") && var.zone == "us-east1-d")
      error_message = "v5litepod (v5e) in us-east1-d is a known trap; refusing."
    }
  }
}

# Direct Spot TPU VM mode (provisioning_mode = "vm"). `google_tpu_v2_vm` supports Spot, internal IPs, labels,
# service_account, and startup-script metadata directly in hashicorp/google-beta.
resource "google_tpu_v2_vm" "voltron_turbo" {
  provider         = google-beta
  count            = local.is_queued ? 0 : 1
  project          = var.project_id
  name             = var.node_id
  zone             = var.zone
  accelerator_type = var.accelerator_type
  runtime_version  = var.runtime_version
  labels           = local.labels

  # Spot capacity; the guest self-deletes the node when idle (a halted TPU VM still bills).
  scheduling_config {
    spot = true
  }

  # Private by default: no external IPs. Reach the engine over `gcloud compute tpus tpu-vm ssh --internal-ip`.
  network_config {
    network             = var.network
    subnetwork          = var.subnetwork != "" ? var.subnetwork : null
    enable_external_ips = false
  }

  # The reaper calls the TPU delete API; give the node SA tpu.nodes.delete (e.g. roles/tpu.admin),
  # otherwise it can only halt (which still bills).
  dynamic "service_account" {
    for_each = var.service_account_email == "" ? [] : [var.service_account_email]
    content {
      email = service_account.value
      scope = ["https://www.googleapis.com/auth/cloud-platform"]
    }
  }

  metadata = {
    "startup-script"   = file("${path.module}/startup.sh")
    "tpu-node-id"      = var.node_id
    "tpu-qr-name"      = ""
    "model-gcs-mirror" = var.model_gcs_mirror_uri
    "xla-cache-uri"    = var.xla_cache_uri
  }

  lifecycle {
    precondition {
      condition     = !contains(local.tpu_trap_regions, local.region)
      error_message = "Zone is in a TPU trap region (${join(", ", local.tpu_trap_regions)}); refusing."
    }
    precondition {
      condition     = !(startswith(var.accelerator_type, "v5litepod") && var.zone == "us-east1-d")
      error_message = "v5litepod (v5e) in us-east1-d is a known trap; refusing."
    }
  }
}
'''

_TF_VARIABLES = _EXPORT_HEADER + '''
variable "project_id" {
  description = "GCP project that owns the TPU quota (no default: set it in terraform.tfvars)."
  type        = string
}

variable "provisioning_mode" {
  description = "\"queued\" (default): fail-closed terraform_data plan emitting a Spot `gcloud compute tpus queued-resources create` command (google_tpu_v2_queued_resource lacks spot/labels/metadata/queueing_policy). \"vm\": direct Spot `google_tpu_v2_vm`."
  type        = string
  default     = "queued"

  validation {
    condition     = contains(["queued", "vm"], var.provisioning_mode)
    error_message = "provisioning_mode must be \"queued\" or \"vm\"."
  }
}

variable "zone" {
  description = "TPU zone. Capacity-proven zones for this preset: @@ZONES@@."
  type        = string
  default     = "@@ZONE@@"

  validation {
    condition     = !contains(@@TRAP_REGIONS@@, join("-", slice(split("-", var.zone), 0, 2)))
    error_message = "Zone is in a TPU trap region; refusing."
  }
}

variable "accel_label" {
  description = "Preset name recorded in the accel label."
  type        = string
  default     = "@@ACCEL@@"
}

variable "accelerator_type" {
  description = "TPU accelerator type (@@ACCEL@@ = @@ACCELERATOR_TYPE@@, topology @@TOPOLOGY@@, ~$@@SPOT@@/hr Spot)."
  type        = string
  default     = "@@ACCELERATOR_TYPE@@"
}

variable "runtime_version" {
  description = "TPU runtime (software) version."
  type        = string
  default     = "@@RUNTIME@@"
}

variable "node_id" {
  description = "TPU node id; must start with voltron-turbo- so `z0int turbo gcp down --all` can find it."
  type        = string
  default     = "voltron-turbo-@@ACCEL_DASH@@"

  validation {
    condition     = startswith(var.node_id, "voltron-turbo-")
    error_message = "node_id must start with voltron-turbo-."
  }
}

variable "max_minutes" {
  description = "Hard ceiling: queue validity window, guest shutdown fuse and reaper ceiling (5..240)."
  type        = number
  default     = 90

  validation {
    condition     = var.max_minutes >= 5 && var.max_minutes <= 240
    error_message = "max_minutes must be within 5..240."
  }
}

variable "network" {
  description = "VPC network for the TPU VM."
  type        = string
  default     = "default"
}

variable "subnetwork" {
  description = "Subnetwork for the TPU VM (empty = the network's default subnet in the zone's region)."
  type        = string
  default     = ""
}

variable "service_account_email" {
  description = "Optional node service account (needs TPU delete + storage access for the self-delete reaper and GCS caches)."
  type        = string
  default     = ""
}

variable "xla_cache_uri" {
  description = "Optional gs://bucket/prefix that persists the XLA compile cache across respawns (VLLM_XLA_CACHE_PATH is synced to <uri>/vllm)."
  type        = string
  default     = "@@XLA_URI@@"
}

variable "model_gcs_mirror_uri" {
  description = "Optional gs:// mirror of the pinned weights (falls back to the HuggingFace Hub when empty)."
  type        = string
  default     = ""
}
'''

_TF_OUTPUTS = _EXPORT_HEADER + '''
output "provisioning_mode" {
  value = var.provisioning_mode
}

output "queued_resource_id" {
  value = local.is_queued ? local.qr_id : null
}

output "queued_create_command" {
  description = "Exact Spot Queued Resource create command (queued mode only; null in vm mode)."
  value       = try(terraform_data.voltron_turbo_queued_plan[0].input.create_command, null)
}

output "node_id" {
  value = try(google_tpu_v2_vm.voltron_turbo[0].name, var.node_id)
}

output "zone" {
  value = var.zone
}

output "xla_cache_uri" {
  description = "Persistent XLA compile cache location (empty = VM-local cache that dies with the TPU)."
  value       = var.xla_cache_uri
}

output "ssh_tunnel_command" {
  description = "Loopback-only access to the engine (127.0.0.1:18000 -> TPU 127.0.0.1:8000)."
  value       = "gcloud compute tpus tpu-vm ssh ${var.node_id} --project=${var.project_id} --zone=${var.zone} --internal-ip --quiet -- -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -fNL 127.0.0.1:18000:127.0.0.1:8000"
}

output "teardown_command" {
  value = local.is_queued ? "gcloud compute tpus queued-resources delete ${local.qr_id} --project=${var.project_id} --zone=${var.zone} --force --quiet" : "gcloud compute tpus tpu-vm delete ${var.node_id} --project=${var.project_id} --zone=${var.zone} --quiet"
}
'''

_TF_TFVARS = '''# Copy to terraform.tfvars. Nothing here is a real ID.
project_id = "my-gcp-project"            # REQUIRED: your project
zone       = "@@ZONE@@"                  # one of: @@ZONES@@ (never europe-west4 / us-east5)
# provisioning_mode    = "queued"        # "queued" (terraform_data -> gcloud QR) or "vm" (google_tpu_v2_vm)
# max_minutes          = 90              # 5..240 hard ceiling
# xla_cache_uri        = "gs://my-bucket/voltron-xla"   # persist the XLA compile cache
# model_gcs_mirror_uri = "gs://my-bucket/path/to/weights"
# service_account_email = "tpu-node@my-gcp-project.iam.gserviceaccount.com"
'''

_SKY_YAML = _EXPORT_HEADER + '''#
# Usage:  sky launch -c voltron-turbo-tpu @@FILE@@ --env XLA_CACHE_URI=gs://<bucket>/voltron-xla -i 20 --down
# Spot TPU @@ACCEL_TYPE@@ (~$@@SPOT@@/hr). `-i 20 --down` autostops + tears the cluster down after 20 idle minutes.
# The engine binds 127.0.0.1 only: reach it with `ssh -L 18000:127.0.0.1:8000 voltron-turbo-tpu`.
name: voltron-turbo-vllm-tpu-@@FAMILY@@

resources:
  accelerators: tpu-@@ACCEL_TYPE@@
  accelerator_args:
    runtime_version: @@RUNTIME@@
  use_spot: true
  any_of:
@@ZONES_YAML@@

envs:
  MODEL_NAME: "@@MODEL@@"
  MODEL_REVISION: "@@REVISION@@"
  XLA_CACHE_URI: "@@XLA_URI@@"          # optional gs://bucket/prefix; empty = VM-local cache
  VLLM_XLA_CACHE_PATH: /var/cache/voltron-xla
  MAX_MODEL_LEN: "@@MAX_LEN@@"
  PORT: "8000"

setup: |
  set -euo pipefail
  mkdir -p "$VLLM_XLA_CACHE_PATH"
  uv pip install --prerelease=allow vllm-tpu
  if [ -n "$XLA_CACHE_URI" ]; then
    gcloud storage rsync -r -q "${XLA_CACHE_URI%/}/vllm" "$VLLM_XLA_CACHE_PATH" || echo "no warm XLA cache yet"
  fi

run: |
  set -euo pipefail
  export PJRT_DEVICE=TPU
  export VLLM_XLA_CACHE_PATH
  if [ -n "$XLA_CACHE_URI" ]; then
    export JAX_COMPILATION_CACHE_DIR="${XLA_CACHE_URI%/}/jax"
    ( while sleep 600; do gcloud storage rsync -r -q "$VLLM_XLA_CACHE_PATH" "${XLA_CACHE_URI%/}/vllm" || true; done ) &
  else
    export JAX_COMPILATION_CACHE_DIR="$VLLM_XLA_CACHE_PATH/jax"
  fi
  vllm serve "$MODEL_NAME" \\
    --revision "$MODEL_REVISION" \\
    --served-model-name voltron-1.3-mini \\
    --trust-remote-code \\
    --dtype bfloat16 \\
    --enable-prefix-caching \\
    --tensor-parallel-size @@CHIPS@@ \\
    --max-model-len "$MAX_MODEL_LEN" \\
    --host 127.0.0.1 --port "$PORT"
'''

_LWS_YAML = _EXPORT_HEADER + '''#
# vLLM on GKE TPU (@@ACCELERATOR_TYPE@@, topology @@TOPOLOGY@@, @@HOSTS@@ host(s) x @@CHIPS_PER_HOST@@ chips) via LeaderWorkerSet + Ray.
# Pair with cluster_toolkit_@@FAMILY@@.yaml (Spot + queued provisioning node pool). Requires the LeaderWorkerSet controller.
# The engine binds 127.0.0.1 inside the leader pod and is reached with `kubectl port-forward pod/<leader> 18000:8000`.
# Pin the image by digest before real use. XLA cache: @@XLA_NOTE@@
apiVersion: leaderworkerset.x-k8s.io/v1
kind: LeaderWorkerSet
metadata:
  name: voltron-turbo-vllm-tpu
  labels:
    role: voltron-turbo
    managed-by: z0int-turbo-iac
spec:
  replicas: 1
  leaderWorkerTemplate:
    size: @@HOSTS@@
    restartPolicy: RecreateGroupOnPodRestart
    leaderTemplate:
      metadata:
        labels:
          role: voltron-turbo-leader
      spec:
        nodeSelector:
          cloud.google.com/gke-tpu-accelerator: @@GKE_ACCEL@@
          cloud.google.com/gke-tpu-topology: @@TOPOLOGY@@
          cloud.google.com/gke-spot: "true"
        containers:
          - name: vllm-leader
            image: vllm/vllm-tpu:latest
            command: ["/bin/bash", "-c"]
            args:
              - |
                set -euo pipefail
                ray start --head --port=6379
                if [ -n "${XLA_CACHE_URI:-}" ]; then
                  gcloud storage rsync -r -q "${XLA_CACHE_URI%/}/vllm" "$VLLM_XLA_CACHE_PATH" || true
                  ( while sleep 600; do gcloud storage rsync -r -q "$VLLM_XLA_CACHE_PATH" "${XLA_CACHE_URI%/}/vllm" || true; done ) &
                fi
                exec vllm serve "$MODEL_NAME" \\
                  --revision "$MODEL_REVISION" \\
                  --served-model-name voltron-1.3-mini \\
                  --trust-remote-code --dtype bfloat16 --enable-prefix-caching \\
                  --tensor-parallel-size @@CHIPS@@ \\
                  --distributed-executor-backend ray \\
                  --max-model-len @@MAX_LEN@@ \\
                  --host 127.0.0.1 --port 8000
            env:
              - {name: MODEL_NAME, value: "@@MODEL@@"}
              - {name: MODEL_REVISION, value: "@@REVISION@@"}
              - {name: VLLM_XLA_CACHE_PATH, value: /var/cache/voltron-xla}
              - {name: JAX_COMPILATION_CACHE_DIR, value: /var/cache/voltron-xla/jax}
              - {name: XLA_CACHE_URI, value: "@@XLA_URI@@"}
              - {name: PJRT_DEVICE, value: TPU}
            resources:
              requests:
                google.com/tpu: "@@CHIPS_PER_HOST@@"
              limits:
                google.com/tpu: "@@CHIPS_PER_HOST@@"
            volumeMounts:
              - {name: xla-cache, mountPath: /var/cache/voltron-xla}
              - {name: dshm, mountPath: /dev/shm}
        volumes:
          - name: xla-cache
            emptyDir: {}
          - name: dshm
            emptyDir: {medium: Memory}
    workerTemplate:
      spec:
        nodeSelector:
          cloud.google.com/gke-tpu-accelerator: @@GKE_ACCEL@@
          cloud.google.com/gke-tpu-topology: @@TOPOLOGY@@
          cloud.google.com/gke-spot: "true"
        containers:
          - name: vllm-worker
            image: vllm/vllm-tpu:latest
            command: ["/bin/bash", "-c"]
            args:
              - ray start --address="$LWS_LEADER_ADDRESS:6379" --block
            env:
              - {name: PJRT_DEVICE, value: TPU}
            resources:
              requests:
                google.com/tpu: "@@CHIPS_PER_HOST@@"
              limits:
                google.com/tpu: "@@CHIPS_PER_HOST@@"
            volumeMounts:
              - {name: dshm, mountPath: /dev/shm}
        volumes:
          - name: dshm
            emptyDir: {medium: Memory}
'''

_CT_YAML = _EXPORT_HEADER + '''#
# Cluster Toolkit (`gcluster`) blueprint: private GKE cluster + Spot TPU @@FAMILY@@ node pool with queued provisioning.
#   gcluster create cluster_toolkit_@@FAMILY@@.yaml --vars project_id=<project>[,zone=<zone>]
#   gcluster deploy voltron-turbo-@@FAMILY@@
# Accelerator: @@ACCELERATOR_TYPE@@ = @@GKE_MACHINE@@, topology @@TOPOLOGY@@. Never use europe-west4 / us-east5.
blueprint_name: voltron-turbo-@@FAMILY@@

vars:
  project_id: ""            # REQUIRED: pass with --vars project_id=...
  deployment_name: voltron-turbo-@@FAMILY@@
  region: @@REGION@@
  zone: @@ZONE@@            # capacity-proven zones: @@ZONES@@
  tpu_topology: "@@TOPOLOGY@@"

deployment_groups:
  - group: primary
    modules:
      - id: network
        source: modules/network/vpc

      - id: gke_cluster
        source: modules/scheduler/gke-cluster
        use: [network]
        settings:
          enable_private_endpoint: false
          enable_private_nodes: true
          release_channel: RAPID

      - id: tpu_pool
        source: modules/compute/gke-node-pool
        use: [gke_cluster]
        settings:
          machine_type: @@GKE_MACHINE@@
          zones: [$(vars.zone)]
          spot: true
          enable_queued_provisioning: true
          autoscaling_total_min_nodes: 0
          autoscaling_total_max_nodes: @@HOSTS@@
          placement_policy:
            type: COMPACT
            tpu_topology: $(vars.tpu_topology)
          # GKE TPU accelerator label: @@GKE_ACCEL@@
'''


def export_tpu_iac(
    fmt: str,
    *,
    accel: str = "tpu_v6e_8",
    model_name: str | None = None,
    xla_cache_uri: str | None = None,
    manifest_path: Path | None = None,
) -> dict[str, str]:
    """Render a TPU blueprint as `{relative_filename: content}` (pure; the CLI writes it to `--out-dir`)."""
    if fmt not in EXPORT_FORMATS:
        raise ValueError(f"unknown export format {fmt!r}; choose from {list(EXPORT_FORMATS)}")
    man = load_iac_manifest(manifest_path)
    acc = accel.strip().lower()
    cfg = man["gcp"]["accelerators"].get(acc) or {}
    if cfg.get("kind", "gpu") != "tpu":
        raise ValueError(f"{accel!r} is not a TPU preset; choose from {list(TPU_ACCELS)}")
    family = _tpu_family(cfg)
    zones = list(cfg["zones"])
    traps = list(man["gcp"].get("tpu_trap_regions") or ())
    chips = int(cfg["chips"])
    per_host = int(cfg.get("chips_per_host", chips))
    hosts = max(1, chips // max(1, per_host))
    model = man["model"]
    uri = (xla_cache_uri or "").rstrip("/")
    subs = {
        "ACCEL": acc, "ACCEL_DASH": acc.replace("_", "-"), "ACCEL_TYPE": str(cfg["accelerator_type"]),
        "ACCELERATOR_TYPE": str(cfg["accelerator_type"]), "RUNTIME": str(cfg["runtime_version"]),
        "TOPOLOGY": str(cfg["topology"]), "SPOT": f"{float(cfg['spot_usd_hr']):.3f}".rstrip("0").rstrip("."),
        "ZONE": zones[0], "ZONES": ", ".join(zones), "REGION": _tpu_region(zones[0]),
        "TRAP_REGIONS": json.dumps(traps), "FAMILY": family, "CHIPS": str(chips),
        "CHIPS_PER_HOST": str(per_host), "HOSTS": str(hosts),
        "GKE_ACCEL": str(cfg.get("gke_tpu_accelerator", "")), "GKE_MACHINE": str(cfg.get("gke_machine_type", "")),
        "MODEL": model_name or model["hf_repo"], "REVISION": "main" if model_name else model["hf_revision"],
        "MAX_LEN": str(int(cfg.get("max_model_len", TPU_DEFAULT_MAX_MODEL_LEN))), "XLA_URI": uri,
        "XLA_NOTE": (f"persisted to {uri}/vllm" if uri else "pod-local emptyDir (set XLA_CACHE_URI to persist to GCS)"),
        "ZONES_YAML": "\n".join(f"    - zone: {z}" for z in zones),
    }
    if fmt == "terraform":
        startup = render_tpu_startup_script(
            man, accel=acc, vm_name="unused", project="unused", zone="unused", qr_name=None,
            tpu_engine="vllm_tpu", xla_cache_uri=None, portable=True)
        return {
            "main.tf": _fill(_TF_MAIN, subs),
            "variables.tf": _fill(_TF_VARIABLES, subs),
            "outputs.tf": _fill(_TF_OUTPUTS, subs),
            "terraform.tfvars.example": _fill(_TF_TFVARS, subs),
            "startup.sh": startup,
        }
    if fmt == "skypilot":
        fname = f"vllm_tpu_{family}.yaml"
        return {fname: _fill(_SKY_YAML, {**subs, "FILE": fname})}
    return {
        "vllm_tpu_lws.yaml": _fill(_LWS_YAML, subs),
        f"cluster_toolkit_{family}.yaml": _fill(_CT_YAML, subs),
    }
