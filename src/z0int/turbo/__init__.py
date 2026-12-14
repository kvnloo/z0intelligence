"""Voltron Turbo Swarm — direct GPU/TPU/MLX parallel swarm engine (zero semantic router).

Implements the empirically verified Voltron best practices (Dec 12–14 receipts):
  - Direct native accelerator dispatch (warm GPU/TPU cluster or local M5 Max lfm3-mlx Q4,
    with :11530 local fallback) — bypasses vllm-sr / semantic-router completely.
  - Deterministic grounding pre-pass before swarm fan-out (95.5% strict / 0% hallucinated
    citations regime vs 13.5% bare parametric recall).
  - State-preserving `</think>\\n` calm-close so no branch wastes budget on truncation.
  - Native Python/JSON mechanical verification (zero unverified consensus corruption).
  - P1 vote-margin & closed-fraction escalation (+5.0 pp over router, -53.6% vs cascade).
  - Strict wall-clock budget (default 60s), fail-closed T0-T4 privacy gate, and Studio
    memguard/swap protection.
"""
from __future__ import annotations

from .backends import (
    BackendSpec,
    DirectBackend,
    DirectClusterBackend,
    DirectMlxBackend,
    GenerationRequest,
    GenerationResult,
    probe_backends,
    probe_llm_gate,
    resolve_backend,
)
from .gcp_iac import (
    GcpTurboPlan,
    audit_mirrors,
    build_gcp_plan,
    gcp_down,
    gcp_status,
    gcp_up,
    load_iac_manifest,
)
from .swarm import (
    LaneOutput,
    P1Decision,
    TurboConfig,
    TurboResult,
    classify_privacy,
    evaluate_p1_gate,
    gather_grounding,
    run_turbo,
)

__all__ = [
    "BackendSpec",
    "DirectBackend",
    "DirectClusterBackend",
    "DirectMlxBackend",
    "GcpTurboPlan",
    "GenerationRequest",
    "GenerationResult",
    "LaneOutput",
    "P1Decision",
    "TurboConfig",
    "TurboResult",
    "audit_mirrors",
    "build_gcp_plan",
    "classify_privacy",
    "evaluate_p1_gate",
    "gather_grounding",
    "gcp_down",
    "gcp_status",
    "gcp_up",
    "load_iac_manifest",
    "probe_backends",
    "probe_llm_gate",
    "resolve_backend",
    "run_turbo",
]
