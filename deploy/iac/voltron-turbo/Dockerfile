# Portable, reproducible Voltron-1.3-mini Turbo Swarm GPU server container.
# Works on GCP, RunPod, Lambda, Vast, Modal, or local CUDA boxes after Dec 20.
FROM nvidia/cuda:12.8.1-runtime-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive \
    HF_HUB_ENABLE_HF_TRANSFER=1 \
    PYTHONUNBUFFERED=1 \
    VOLTRON_HF_REPO=Akahsizrr/voltron-1.3-mini \
    VOLTRON_HF_REV=e764b6c240fceba808c7e6226441f7cc52b5c047 \
    VOLTRON_SAFETENSORS_SHA256=a2d761d0e205f9914100973b7318428be98768faba7fc85db25901560005f63b \
    VOLTRON_MODEL_DIR=/models/voltron-1.3-mini \
    VLLM_ATTENTION_BACKEND=TRITON_ATTN \
    VLLM_USE_FLASHINFER_SAMPLER=0

RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates git g++ && \
    rm -rf /var/lib/apt/lists/* && \
    curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh && \
    uv venv /opt/vllm-venv --python 3.11 && \
    uv pip install --python /opt/vllm-venv/bin/python vllm huggingface_hub hf_transfer && \
    rm -rf /root/.cache/uv /root/.cache/pip

ENV PATH="/opt/vllm-venv/bin:${PATH}"

RUN cat <<'EOF' > /usr/local/bin/voltron-serve.sh
#!/usr/bin/env bash
set -euo pipefail
mkdir -p "${VOLTRON_MODEL_DIR}"
if [ ! -f "${VOLTRON_MODEL_DIR}/model.safetensors" ]; then
  python -c "from huggingface_hub import snapshot_download; snapshot_download('${VOLTRON_HF_REPO}', revision='${VOLTRON_HF_REV}', local_dir='${VOLTRON_MODEL_DIR}')"
fi
echo "${VOLTRON_SAFETENSORS_SHA256}  ${VOLTRON_MODEL_DIR}/model.safetensors" | sha256sum -c -
exec vllm serve "${VOLTRON_MODEL_DIR}" \
  --served-model-name voltron-1.3-mini \
  --trust-remote-code \
  --dtype bfloat16 \
  --enable-prefix-caching \
  --gpu-memory-utilization "${GPU_MEM_UTIL:-0.92}" \
  --max-num-seqs "${MAX_NUM_SEQS:-256}" \
  --max-model-len "${MAX_MODEL_LEN:-16384}" \
  --host "${HOST:-127.0.0.1}" \
  --port "${PORT:-8000}"
EOF
RUN chmod +x /usr/local/bin/voltron-serve.sh

EXPOSE 8000
ENTRYPOINT ["/usr/local/bin/voltron-serve.sh"]
