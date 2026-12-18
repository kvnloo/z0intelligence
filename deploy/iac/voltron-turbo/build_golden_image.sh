#!/usr/bin/env bash
# Reproducible IaC image builder for `gpu-slm-golden` / `voltron-turbo` GCP images.
# Recreates the exact `/opt/slm-venv` + `/opt/vllm-venv` + optional pre-baked Voltron-1.3-mini
# snapshot from pinned public sources (base DLVM + uv + pinned wheels + SHA-256 verified HF/GCS weights).
#
# Usage (from operator workstation):
#   ./build_golden_image.sh --dry-run
#   ./build_golden_image.sh --project kraj-gpu-credits --zone us-central1-a --image-name voltron-turbo-v1 --bake-weights
set -euo pipefail

PROJECT="${GCP_PROJECT:-kraj-gpu-credits}"
ZONE="${GCP_ZONE:-us-central1-a}"
FAMILY="${IMAGE_FAMILY:-gpu-slm-golden}"
IMAGE_NAME="${IMAGE_NAME:-voltron-turbo-v1}"
BASE_IMAGE="${BASE_IMAGE:-projects/deeplearning-platform-release/global/images/pytorch-2-9-cu129-ubuntu-2204-nvidia-580-v20261208}"
MACHINE_TYPE="${BUILDER_MACHINE_TYPE:-e2-standard-16}"
DISK_GB="${DISK_GB:-200}"
GCS_MIRROR="${GCS_MIRROR:-gs://kraj-gpu-credits-phase0/mirrors/hf/Akahsizrr/voltron-1.3-mini/e764b6c240fceba808c7e6226441f7cc52b5c047}"
HF_REPO="Akahsizrr/voltron-1.3-mini"
HF_REV="e764b6c240fceba808c7e6226441f7cc52b5c047"
SAFETENSORS_SHA256="a2d761d0e205f9914100973b7318428be98768faba7fc85db25901560005f63b"
BAKE_WEIGHTS=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT="$2"; shift 2 ;;
    --zone) ZONE="$2"; shift 2 ;;
    --family) FAMILY="$2"; shift 2 ;;
    --image-name) IMAGE_NAME="$2"; shift 2 ;;
    --base-image) BASE_IMAGE="$2"; shift 2 ;;
    --disk-gb) DISK_GB="$2"; shift 2 ;;
    --gcs-mirror) GCS_MIRROR="$2"; shift 2 ;;
    --bake-weights) BAKE_WEIGHTS=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help)
      sed -n '1,10p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

BUILDER="voltron-imgbuild-$(date -u +%Y%m%d%H%M%S)"
STARTUP="$(mktemp)"
trap 'rm -f "$STARTUP"' EXIT

cat > "$STARTUP" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/local/bin:\$PATH UV_PYTHON_INSTALL_DIR=/opt/uv-python UV_CACHE_DIR=/var/tmp/uv-cache HOME=/root
LOG=/var/log/voltron_image_build.log
exec > >(tee -a "\$LOG") 2>&1

echo "[build] installing build tools (g++) + uv"
apt-get update && apt-get install -y --no-install-recommends g++ || true
curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh

echo "[build] creating /opt/slm-venv (pinned torch==2.9.1 transformers==5.27.1)"
uv venv /opt/slm-venv --python 3.11
uv pip install --python /opt/slm-venv/bin/python \\
  torch==2.9.1 transformers==5.27.1 \\
  accelerate peft bitsandbytes safetensors datasets numpy scipy pytest \\
  huggingface_hub hf_transfer sentencepiece pyarrow jinja2 sympy

echo "[build] creating /opt/vllm-venv (isolated serving env)"
uv venv /opt/vllm-venv --python 3.11
uv pip install --python /opt/vllm-venv/bin/python vllm hf_transfer
/opt/vllm-venv/bin/python -c "import vllm, torch; print('vllm', vllm.__version__, 'torch', torch.__version__)"

if [ "${BAKE_WEIGHTS}" = "1" ]; then
  echo "[build] baking SHA-256 verified ${HF_REPO}@${HF_REV} into /opt/models/voltron-1.3-mini"
  mkdir -p /opt/models/voltron-1.3-mini
  export CLOUDSDK_STORAGE_SLICED_OBJECT_DOWNLOAD_THRESHOLD=64MiB
  export CLOUDSDK_STORAGE_SLICED_OBJECT_DOWNLOAD_MAX_COMPONENTS=16
  export CLOUDSDK_STORAGE_THREAD_COUNT=16
  if ! gcloud storage rsync -r -q "${GCS_MIRROR}" /opt/models/voltron-1.3-mini; then
    HF_HUB_ENABLE_HF_TRANSFER=1 /opt/slm-venv/bin/python -c \\
      "from huggingface_hub import snapshot_download; snapshot_download('${HF_REPO}', revision='${HF_REV}', local_dir='/opt/models/voltron-1.3-mini')"
  fi
  echo "${SAFETENSORS_SHA256}  /opt/models/voltron-1.3-mini/model.safetensors" | sha256sum -c -
fi

/opt/slm-venv/bin/python - <<'PY'
import json, os, subprocess, time
def freeze(venv):
    r = subprocess.run(["uv", "pip", "freeze", "--python", f"{venv}/bin/python"], capture_output=True, text=True)
    return dict(l.split("==", 1) for l in r.stdout.splitlines() if "==" in l)
manifest = {
    "image": "${IMAGE_NAME}",
    "family": "${FAMILY}",
    "base_image": "${BASE_IMAGE}",
    "build_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "weights_baked": bool(${BAKE_WEIGHTS}),
    "hf_repo": "${HF_REPO}",
    "hf_revision": "${HF_REV}",
    "safetensors_sha256": "${SAFETENSORS_SHA256}",
    "slm_venv": freeze("/opt/slm-venv"),
    "vllm_venv": freeze("/opt/vllm-venv"),
}
with open("/opt/slm-venv/IMAGE_MANIFEST.json", "w") as f:
    json.dump(manifest, f, indent=2, sort_keys=True)
PY

rm -rf /var/tmp/uv-cache /root/.cache/pip /root/.cache/uv
apt-get clean || true
rm -rf /var/lib/apt/lists/* || true
sync
echo "VOLTRON_IMAGE_BUILD_DONE"
poweroff
EOF

if [[ "$DRY_RUN" = "1" ]]; then
  echo "[dry-run] builder=$BUILDER project=$PROJECT zone=$ZONE family=$FAMILY image=$IMAGE_NAME bake_weights=$BAKE_WEIGHTS"
  echo "[dry-run] step 1: gcloud compute instances create $BUILDER --project=$PROJECT --zone=$ZONE --machine-type=$MACHINE_TYPE --image=$BASE_IMAGE --boot-disk-size=${DISK_GB}GB --boot-disk-type=pd-balanced --max-run-duration=5400s --instance-termination-action=STOP --no-restart-on-failure --scopes=storage-ro --metadata-from-file=startup-script=$STARTUP"
  echo "[dry-run] step 2: wait for TERMINATED, then gcloud compute images create $IMAGE_NAME --project=$PROJECT --family=$FAMILY --source-disk=$BUILDER --source-disk-zone=$ZONE"
  echo "[dry-run] step 3: gcloud compute instances delete $BUILDER --project=$PROJECT --zone=$ZONE --delete-disks=all --quiet"
  exit 0
fi

gcloud compute instances create "$BUILDER" \
  --project="$PROJECT" \
  --zone="$ZONE" \
  --machine-type="$MACHINE_TYPE" \
  --image="$BASE_IMAGE" \
  --boot-disk-size="${DISK_GB}GB" \
  --boot-disk-type=pd-balanced \
  --max-run-duration=5400s \
  --instance-termination-action=STOP \
  --no-restart-on-failure \
  --scopes=storage-ro \
  --metadata-from-file="startup-script=$STARTUP"

echo "[builder] waiting for $BUILDER to finish and poweroff cleanly..."
for _ in $(seq 1 180); do
  st="$(gcloud compute instances describe "$BUILDER" --project="$PROJECT" --zone="$ZONE" --format='value(status)')"
  [[ "$st" == "TERMINATED" ]] && break
  sleep 15
done

if [[ "$(gcloud compute instances describe "$BUILDER" --project="$PROJECT" --zone="$ZONE" --format='value(status)')" != "TERMINATED" ]]; then
  echo "[builder] ERROR: $BUILDER did not reach TERMINATED cleanly" >&2
  exit 1
fi

gcloud compute images create "$IMAGE_NAME" \
  --project="$PROJECT" \
  --family="$FAMILY" \
  --source-disk="$BUILDER" \
  --source-disk-zone="$ZONE" \
  --description="Reproducible IaC build (${HF_REPO}@${HF_REV}, bake_weights=${BAKE_WEIGHTS})"

gcloud compute instances delete "$BUILDER" --project="$PROJECT" --zone="$ZONE" --delete-disks=all --quiet
echo "[builder] DONE: image=$IMAGE_NAME family=$FAMILY project=$PROJECT"
