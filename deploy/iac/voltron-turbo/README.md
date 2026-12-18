# Voltron Turbo Swarm — Reproducible IaC & Multi-Mirror Artifact Spec

Single source of truth for spinning up **Voltron-1.3-mini** Turbo Swarms both **locally** (Apple Silicon M5 Max MLX, `$0/hr`, up to `6,146 tok/s`) and on **GCP GPU clusters** (`L4 6.4K tok/s`, `A100 24.1K tok/s`, `H200/B200`) and **Spot Cloud TPUs** (`v6e`, `v5e`, `v5p`) with **zero semantic router (`vllm-sr`) bloat**.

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

# Spot TPU (Queued Resource by default): plan is free; `up --yes` is the only thing that spends
z0int turbo gcp plan --accel tpu_v6e_4
z0int turbo gcp up --accel tpu_v6e_4 --xla-cache-uri gs://<your-bucket>/voltron-xla --yes
z0int turbo gcp down --all            # deletes queued resources (--force), TPU VMs and GCE VMs

# Rebuild the golden GPU image from scratch on ANY GCP project
./deploy/iac/voltron-turbo/build_golden_image.sh --dry-run
./deploy/iac/voltron-turbo/build_golden_image.sh --project <project> --image-name voltron-turbo-v1 --bake-weights

# Audit GH / HF / GCS / Google Drive mirror durability
z0int turbo mirrors
```

## Spot TPUs (queued vLLM-TPU)

TPU presets live in `manifest.json` next to the GPU ones (`"kind": "tpu"`). All are Spot.

| Preset | Type | Chips / topology | Spot $/hr | Zones | Measured peak tok/s |
|---|---|---|---|---|---|
| `tpu_v6e_1` | `v6e-1` | 1 / 1x1 | 0.46 | us-south1-a, us-east1-d, us-central1-a | 56,322 |
| `tpu_v6e_4` | `v6e-4` | 4 / 2x2 | 1.839 | same | 216,014 |
| `tpu_v6e_8` | `v6e-8` | 8 / 2x4 | 3.678 | same | not measured |
| `tpu_v5e_4` | `v5litepod-4` | 4 / 2x2 | 1.509 | us-central1-a, us-west1-c | not measured |
| `tpu_v5p_8` | `v5p-8` | 8 / 2x2x1 | 3.485 | us-central1-a | not measured |

Rates are the live Cloud Billing Catalog Spot prices (service `6F81-5844-456A`, effective 2026-12-15T08:00Z), per chip-hour:
v6e us-south1 $0.459758 (cheapest; `spot_usd_hr` is the us-south1-a rate, 1 chip = 0.46), us-east1 / us-central1 / us-west1
$0.604165; v5e us-central1 / us-west1 / us-east1 $0.377295, but us-south1 is $0.831151 (2.20x) so Dallas is no longer a
`tpu_v5e_4` zone; v5p us-central1 $0.871233 for 4 chips = $3.485/hr. A preset's `spot_usd_hr` is the cheapest listed zone, so
`us-east1-d` / `us-central1-a` v6e runs cost 1.31x that figure (v6e-4 $2.417/hr). Trap regions (refused fail-closed):
`europe-west4` (v6e $1.782, v5e $0.750), `us-east5` (v6e $1.62) and `asia-northeast1` (v6e $1.944; v5e is cheap at $0.139 but
queueing is unsupported and egress is high).

`v5p-8` keeps the manifest's `chips: 8`; a v5p chip has two TensorCores, so confirm the tensor-parallel width on real
hardware before trusting that number.

### How `gcp up` provisions a TPU
1. Reuse a READY `voltron-turbo-*` TPU node over an SSH tunnel (`127.0.0.1:18000`).
2. Refuse to create a duplicate if a live queued resource already exists.
3. Without `--yes`, print the plan and the worst-case cost and stop.
4. `gcloud compute tpus queued-resources create ... --spot --internal-ips --valid-until-duration=<max_min>m --async`.
   A queued resource can wait (and exist) before any node does, so `gcp status` and `gcp down` list and delete queued
   resources as well as nodes. Because the create is asynchronous, zone failover is not meaningful: the first zone that
   accepts the request owns it. Use `--no-queued` for a direct `tpu-vm create` that fails over across zones.
5. The startup script (see `render_tpu_startup_script`) runs, in order: a guest `shutdown -h +<max_min>` fuse, the XLA
   cache exports, a self-deleting idle reaper, SHA-256 verified weights (GCS mirror, then HuggingFace), and the engine
   bound to `127.0.0.1` only.

Fail-closed guards (raise before any command is built): `europe-west4`, `us-east5` and `asia-northeast1` (capacity/quota/cost traps), `v5litepod`
in `us-east1-d`, `--packing` other than `single`, and `--max-min` outside 5..240.

Engines (`--tpu-engine`): `vllm_tpu` (default, `uv pip install --prerelease=allow vllm-tpu`), `sglang_jax`, and
`jax_voltron` (bring your own: set instance metadata `jax-voltron-pip-spec`).

**Idle reaper and IAM.** A halted TPU VM still bills, so the reaper deletes the TPU through the API rather than
halting it. That needs the node's service account to hold TPU delete permission (for example `roles/tpu.admin`). Without it
the reaper falls back to `shutdown -h now`, which stops the guest but does not stop billing: the `--valid-until-duration`
window and `gcp down --all` are then the backstops.

**XLA compile cache.** A cold compile on v6e takes minutes. `VLLM_XLA_CACHE_PATH` must be a local directory, so with
`--xla-cache-uri gs://...` the script rsyncs `<uri>/vllm` down at boot and back up periodically and on self-delete, while
`JAX_COMPILATION_CACHE_DIR` points straight at `<uri>/jax`. Without a URI the cache dies with the TPU.

### Blueprints (`tpu/`)
Generated by `z0int turbo gcp export --format <terraform|skypilot|gke-lws> [--accel tpu_v6e_8] [--model <hf-id>]
[--xla-cache-uri gs://...] [--out-dir DIR]` and kept in sync by a drift test. They are parameterized: no project, bucket
or personal IDs.

| Path | What |
|---|---|
| `tpu/terraform/` | `provisioning_mode = "queued"` (default): `terraform_data` plan guard + exact Spot `gcloud compute tpus queued-resources create` output (`google_tpu_v2_queued_resource` in `hashicorp/google-beta` lacks `spot`/`queueing_policy`/`labels`/`metadata`); `provisioning_mode = "vm"`: direct Spot `google_tpu_v2_vm` with `enable_external_ips = false`, `service_account.scope`, trap-region and v5e/us-east1-d `precondition`s, and metadata-driven `startup.sh` |
| `tpu/skypilot/vllm_tpu_v6e.yaml` | SkyPilot task: `tpu-v6e-8`, `runtime_version: v2-alpha-tpuv6e`, persistent `VLLM_XLA_CACHE_PATH` |
| `tpu/gke-lws/vllm_tpu_lws.yaml` | `LeaderWorkerSet` (Ray multi-host) for `vllm/vllm-tpu` |
| `tpu/gke-lws/cluster_toolkit_v6e.yaml` | Cluster Toolkit (`gcluster`) blueprint: `gke-tpu-v6e`, `ct6e-standard-4t`, `enable_queued_provisioning` |

Neither Terraform, kubectl, SkyPilot nor `gcluster` were available when these were written, so they are covered by
offline string and drift tests only. Run `terraform validate` / `sky launch --dry-run` before first real use.
