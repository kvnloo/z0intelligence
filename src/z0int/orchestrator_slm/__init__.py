"""Orchestrator SLM: strict output contract, Arm A/B prompts, bounded-autonomy router, trace extractor.

The GCP training entrypoint (``train_gcp_slm.py``) imports torch/trl/jax lazily and is never run locally beyond
``--dry-run``. Runtime state (override logs, traces, raw eval replies) lives under ``~/.z0int/orchestrator_slm/``.
"""

from z0int.orchestrator_slm.contract import (  # noqa: F401
    DECISIONS,
    DEFECT_TAGS,
    OUTPUT_KEYS,
    compute_rlvr_reward,
    firewall_findings,
    parse_output,
    sanitize,
    score_case,
)
from z0int.orchestrator_slm.router import HierarchicalOrchestratorRouter, classify_risk  # noqa: F401
