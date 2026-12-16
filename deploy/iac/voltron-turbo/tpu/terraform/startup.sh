#!/usr/bin/env bash
set -euo pipefail
exec > >(tee -a /var/log/voltron_turbo_boot.log) 2>&1

# 0. Runaway fuse FIRST (guest halt after 90 min). A halted TPU VM still bills, so step 2 also self-deletes.
shutdown -h +90 "voltron-turbo runaway fuse" || true
_md() { curl -fsS -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/$1" 2>/dev/null || true; }
VOLTRON_PROJECT="$(_md project/project-id)"
VOLTRON_ZONE="$(_md instance/zone)"; VOLTRON_ZONE="${VOLTRON_ZONE##*/}"
VOLTRON_NODE="$(_md instance/attributes/tpu-node-id)"; VOLTRON_NODE="${VOLTRON_NODE:-$(hostname)}"
VOLTRON_QR="$(_md instance/attributes/tpu-qr-name)"
VOLTRON_GCS_MIRROR="$(_md instance/attributes/model-gcs-mirror)"
XLA_CACHE_URI="$(_md instance/attributes/xla-cache-uri)"

export PATH=/opt/voltron-tpu-venv/bin:/usr/local/bin:$PATH
export HF_HUB_ENABLE_HF_TRANSFER=1
export CLOUDSDK_CORE_DISABLE_PROMPTS=1
export CLOUDSDK_STORAGE_THREAD_COUNT=16
export PJRT_DEVICE=TPU
mkdir -p /var/log/voltron-turbo "/var/cache/voltron-xla" "/var/cache/voltron-xla/jax" /opt/models/voltron-1.3-mini
MODEL_DIR=/opt/models/voltron-1.3-mini

# 1. Persistent XLA compile cache (cold v6e compile is minutes; a warm cache makes respawns cheap).
if [ -n "$XLA_CACHE_URI" ]; then
  export JAX_COMPILATION_CACHE_DIR="${XLA_CACHE_URI%/}/jax"
  gcloud storage rsync -r -q "${XLA_CACHE_URI%/}/vllm" "/var/cache/voltron-xla" || echo "[turbo-boot] no warm XLA cache yet"
else
  export JAX_COMPILATION_CACHE_DIR="/var/cache/voltron-xla/jax"
fi
export VLLM_XLA_CACHE_PATH="/var/cache/voltron-xla"

# 2. Self-deleting dead-man reaper (armed BEFORE the long install/download): idle >= 20 min once serving, or ceiling 90 min => delete the TPU via API.
cat > /usr/local/bin/voltron-xla-sync.sh <<'SYNCEOF'
#!/usr/bin/env bash
_md() { curl -fsS -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/$1" 2>/dev/null || true; }
VOLTRON_PROJECT="$(_md project/project-id)"
VOLTRON_ZONE="$(_md instance/zone)"; VOLTRON_ZONE="${VOLTRON_ZONE##*/}"
VOLTRON_NODE="$(_md instance/attributes/tpu-node-id)"; VOLTRON_NODE="${VOLTRON_NODE:-$(hostname)}"
VOLTRON_QR="$(_md instance/attributes/tpu-qr-name)"
VOLTRON_GCS_MIRROR="$(_md instance/attributes/model-gcs-mirror)"
XLA_CACHE_URI="$(_md instance/attributes/xla-cache-uri)"
[ -n "$XLA_CACHE_URI" ] && gcloud storage rsync -r -q "/var/cache/voltron-xla" "${XLA_CACHE_URI%/}/vllm" || true
SYNCEOF
cat > /usr/local/bin/voltron-self-delete.sh <<'DELEOF'
#!/usr/bin/env bash
set +e
bash /usr/local/bin/voltron-xla-sync.sh
_md() { curl -fsS -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/$1" 2>/dev/null || true; }
VOLTRON_PROJECT="$(_md project/project-id)"
VOLTRON_ZONE="$(_md instance/zone)"; VOLTRON_ZONE="${VOLTRON_ZONE##*/}"
VOLTRON_NODE="$(_md instance/attributes/tpu-node-id)"; VOLTRON_NODE="${VOLTRON_NODE:-$(hostname)}"
VOLTRON_QR="$(_md instance/attributes/tpu-qr-name)"
VOLTRON_GCS_MIRROR="$(_md instance/attributes/model-gcs-mirror)"
XLA_CACHE_URI="$(_md instance/attributes/xla-cache-uri)"
[ -n "$VOLTRON_QR" ] && gcloud compute tpus queued-resources delete "$VOLTRON_QR" --project="$VOLTRON_PROJECT" --zone="$VOLTRON_ZONE" --force --quiet
gcloud compute tpus tpu-vm delete "$VOLTRON_NODE" --project="$VOLTRON_PROJECT" --zone="$VOLTRON_ZONE" --quiet
shutdown -h now
DELEOF
chmod +x /usr/local/bin/voltron-xla-sync.sh /usr/local/bin/voltron-self-delete.sh
cat > /usr/local/bin/voltron-tpu-reaper.py <<'PYEOF'
import os, subprocess, time, urllib.request
IDLE_S = max(300, int(os.environ.get("TURBO_IDLE_S", "1200")))
MAX_S = int(os.environ.get("TURBO_MAX_S", "5400"))
PORT = int(os.environ.get("TURBO_PORT", "8000"))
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
PYEOF
nohup python3 /usr/local/bin/voltron-tpu-reaper.py >/var/log/voltron-turbo/reaper.log 2>&1 &

# 3. Python env + engine (vllm_tpu) on the TPU runtime image.
VENV=/opt/voltron-tpu-venv
if [ ! -x "$VENV/bin/python" ]; then
  echo "[turbo-boot] bootstrapping $VENV with uv"
  command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
  uv venv "$VENV" --python 3.11
  source "$VENV/bin/activate"
  uv pip install huggingface_hub hf_transfer
  uv pip install --prerelease=allow vllm-tpu
fi
source "$VENV/bin/activate"

# 4. SHA-256 verified weights: regional GCS mirror (fast) -> HuggingFace Hub fallback.
if [ ! -f "$MODEL_DIR/model.safetensors" ]; then
  echo "[turbo-boot] fetching Akahsizrr/voltron-1.3-mini@e764b6c240fceba808c7e6226441f7cc52b5c047"
  if [ -z "${VOLTRON_GCS_MIRROR}" ] || ! gcloud storage rsync -r -q "${VOLTRON_GCS_MIRROR}" "$MODEL_DIR"; then
    echo "[turbo-boot] GCS mirror unavailable; falling back to HuggingFace Hub"
    python -c "from huggingface_hub import snapshot_download; snapshot_download('Akahsizrr/voltron-1.3-mini', revision='e764b6c240fceba808c7e6226441f7cc52b5c047', local_dir='$MODEL_DIR')"
  fi
fi
echo "a2d761d0e205f9914100973b7318428be98768faba7fc85db25901560005f63b  $MODEL_DIR/model.safetensors" | sha256sum -c -

# 5. Launch vllm_tpu bound ONLY to loopback 127.0.0.1:8000 (reach it over the private SSH tunnel).
echo "[turbo-boot] starting vllm_tpu on 127.0.0.1:8000 (accel=tpu_v6e_8 chips=8)"
nohup vllm serve "$MODEL_DIR" \
  --served-model-name voltron-1.3-mini \
  --trust-remote-code \
  --dtype bfloat16 \
  --enable-prefix-caching \
  --tensor-parallel-size 8 \
  --max-model-len 16384 \
  --max-num-seqs 256 \
  --host 127.0.0.1 \
  --port 8000 \
  >/var/log/voltron-turbo/engine.log 2>&1 &
