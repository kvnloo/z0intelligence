---
name: voltron-turbo
description: Launch a 60-second direct Voltron Turbo Swarm on GPU/TPU/MLX (zero semantic router).
---

# Voltron Turbo Swarm

Thin skill wrapping `z0int turbo` / `python3 -m z0int.turbo` / `hermes turbo` / `/turbo`.

## When to Use
- Kevin asks for a fast ~60-second swarm pass for quick research, codebase exploration, math/code best-of-K, or rapid hypothesis triage.
- Do **not** route Voltron GPU/TPU/MLX swarms through `vllm-sr` (`mbp :30899`) — semantic router breaks batching, breaks shared-prefix KV reuse, adds Tailscale latency, and is T0-only.

## Commands
```bash
# Inspect direct backends without loading weights
python3 -m z0int.turbo status

# 60s parallel grounded research swarm (auto-picks warm GPU/TPU cluster -> local lfm3-mlx -> local :11530)
python3 -m z0int.turbo --budget 60 --dir . -f README.md "Compare options and risks for X"

# Point directly at a warm GCP A100 / H200 / B200 / TPU v6e OpenAI-compatible server
VOLTRON_TURBO_ENDPOINT=http://<host>:8000/v1 python3 -m z0int.turbo --lanes 32 --budget 60 "..."

# Declarative GCP GPU IaC (reuses warm VM in <1s; Spot + auto-idle-reap + SSH tunnel)
python3 -m z0int.turbo gcp plan --accel l4
python3 -m z0int.turbo gcp up --accel a100 --yes
python3 -m z0int.turbo --gcp --lanes 32 --budget 60 "..."
python3 -m z0int.turbo gcp down --all

# Audit/sync reproducible artifacts across GitHub, HuggingFace, GCS, and Google Drive (rclone)
python3 -m z0int.turbo mirrors

# Verifiable code/math best-of-K with mechanical oracle + P1 vote-margin escalation
python3 -m z0int.turbo --mode code --lanes 16 --check-cmd "python3 {candidate}" "Write ..."

# Hermes chat / CLI
/turbo status
/turbo --budget 45 Summarize tradeoffs in z0intelligence
```

## Non-Negotiable Rules (from Dec 12–14 receipts)
1. **Zero semantic router (`router_bypassed: true`)** — direct batched execution only.
2. **Ground first** (`--files`, `--dir`, `--recall`) — puts Voltron in its 95.5% strict / 0% hallucination citation regime.
3. **Calm-close on** (`</think>\n` forced closure) so lanes never burn the 60s budget truncating.
4. **Mechanical verification + P1 escalation** — never trust unverified consensus; if `ESCALATE_RESIDUAL`, pass only the compact `residual_packet` to a mid-tier/frontier synthesizer.
5. **Respect Studio memguard & T0–T4 privacy** — T4 secrets refused before any call; external T0 Groq fallback is strictly opt-in (`--allow-t0-groq`) and T0-only.
