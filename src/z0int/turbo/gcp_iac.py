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
) -> GcpTurboPlan:
    """Build a declarative, reproducible GCP Spot GPU spin-up plan (zero side effects)."""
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
                      remote_port: int = DEFAULT_REMOTE_PORT, remote_ports: Sequence[int] | None = None) -> str:
    """Forward one or more replica ports; returns the primary URL (local_port)."""
    rports = tuple(int(p) for p in remote_ports) if remote_ports else (int(remote_port),)
    ok, _ = _local_endpoint_alive(local_port)
    if ok and all(_port_open(local_port + i) for i in range(1, len(rports))):
        return f"http://127.0.0.1:{local_port}/v1"
    if not any(_port_open(local_port + i) for i in range(len(rports))):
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
) -> dict[str, Any]:
    """Reuse a warm `voltron-turbo-*` VM in <1s, or provision a Spot GPU VM via declarative IaC."""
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
    )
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


def gcp_down(
    *,
    project: str | None = None,
    vm_name: str | None = None,
    local_port: int = DEFAULT_LOCAL_TUNNEL_PORT,
    manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Delete `voltron-turbo-*` VMs and close any local SSH tunnel cleanly."""
    man = load_iac_manifest(manifest_path)
    proj = project or os.environ.get("VOLTRON_GCP_PROJECT") or man["gcp"]["default_project"]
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
    return {"ok": len(remaining) == 0, "deleted": deleted, "remaining": remaining}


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
