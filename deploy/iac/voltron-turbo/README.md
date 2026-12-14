# Voltron Turbo Swarm — Reproducible IaC & Multi-Mirror Artifact Spec

Single source of truth for spinning up **Voltron-1.3-mini** Turbo Swarms both **locally** (Apple Silicon M5 Max MLX, `$0/hr`, up to `6,146 tok/s`) and on **GCP GPU clusters** (`L4 6.4K tok/s`, `A100 24.1K tok/s`, `H200/B200`) with **zero semantic router (`vllm-sr`) bloat**.

## Reproducibility & Where Everything Lives
| Asset | Canonical Mirror(s) | Pin |
|---|---|---|
| Turbo Swarm Engine + GCP IaC + Image Builder + Dockerfile | GitHub: `kvnloo/z0intelligence` (`src/z0int/turbo/`, `deploy/iac/voltron-turbo/`) | Git SHA + `manifest.json` |
| Apple Silicon Metal 4 Fused MLX Engine | GitHub: `kvnloo/lfm3-mlx` | Git SHA |
| Voltron-1.3-mini BF16 Weights (`3.98 GB`) | HuggingFace: `Akahsizrr/voltron-1.3-mini` + GCS: `gs://kraj-gpu-credits-phase0/mirrors/hf/Akahsizrr/voltron-1.3-mini/e764b6c2...` | rev `e764b6c240fceba808c7e6226441f7cc52b5c047`, SHA-256 `a2d761d0...5f63b` |
| GCP Golden GPU Image (`gpu-slm-golden-v2`) | Rebuilt from scratch via `build_golden_image.sh` (or portable `Dockerfile` on any CUDA host) | `torch==2.9.1`, `transformers==5.27.1`, `/opt/vllm-venv` |
| Optional Google Drive Backup | `z0int turbo mirrors --sync-gdrive <rclone-remote:path>` | `rclone` sync of `manifest.json` + IaC scripts |

## Quick Commands
```bash
# Local (Mac Studio MLX Q4 / :11530 fallback, $0/hr, zero cloud spin-up)
z0int turbo "Research question"
z0int turbo status

# Inspect GCP IaC plan (zero spend, prints exact gcloud command + startup script + $/hr)
z0int turbo gcp plan --accel l4
z0int turbo gcp plan --accel a100

# Spin up (or reuse warm in <1s) a Spot GCP GPU Voltron server over private SSH tunnel (127.0.0.1:18000)
# Auto-deletes after --idle-min 20 idle or --max-min 90 hard ceiling
z0int turbo gcp up --accel l4 --yes
z0int turbo --gcp --lanes 32 --budget 60 "Research question"
z0int turbo gcp down --all

# Rebuild the golden GPU image from scratch on ANY GCP project
./deploy/iac/voltron-turbo/build_golden_image.sh --dry-run
./deploy/iac/voltron-turbo/build_golden_image.sh --project <project> --image-name voltron-turbo-v1 --bake-weights

# Audit GH / HF / GCS / Google Drive mirror durability
z0int turbo mirrors
```
