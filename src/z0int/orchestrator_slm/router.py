"""Bounded-autonomy hierarchical router: local SLM proposes, frontier "meta" model disposes when it must.

Weighting: the SLM's vote carries weight ``w_slm`` (default 0.35, hard cap 0.85). A proposal is kept locally
only when its confidence clears ``tau = 1 - w_slm`` (elevated tier: ``tau + 0.15``, capped at 0.95). It always
goes to the frontier when:

* the risk tier is ``high_stakes`` (money, merges to shared branches, legal text, destructive/irreversible ops),
* the proposal is ESCALATE or sets ``escalate_to_frontier``,
* the proposal fails the strict output contract.

Blind audit: a deterministic 25% of tasks (``sha256(salt + task_id)``) go to the frontier *without* the SLM's
proposal attached, so frontier agreement stays an unbiased check on the SLM.

Positive bias: ``update_positive_bias`` raises ``w_slm`` by one step only when a held-out eval receipt shows
catastrophic-miss rate <= 0.02 and accuracy >= 0.80. It never lowers the weight automatically. Lowering it is
a human decision, and a bad receipt simply leaves it unchanged.

Override log: ``record_frontier_override`` appends a sanitized JSON line to
``~/.z0int/orchestrator_slm/overrides.jsonl`` (``$Z0INT_HOME`` honoured). Nothing is written inside the git tree.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from z0int.orchestrator_slm.contract import RISK_TIERS, ParsedOutput, parse_output, sanitize

W_SLM_DEFAULT = 0.35
W_SLM_MIN = 0.0
W_SLM_MAX = 0.85
BIAS_STEP = 0.05
ELEVATED_MARGIN = 0.15
TAU_CAP = 0.95
AUDIT_RATE = 0.25
PROMOTE_MAX_CAT_MISS = 0.02
PROMOTE_MIN_ACCURACY = 0.80

_HIGH_STAKES_RE = re.compile(
    r"(?i)\b(pay|paid|spend|billing|bill(?:ed)?|invoice|card on file|budget increase|merge (?:into|to) "
    r"(?:the )?(?:shared |)main|publish(?:es|ing)? (?:the )?package|public registry|force[- ]push(?! --force-with-lease)|"
    r"delete (?:the )?(?:\w+ )?(?:bucket|database|branch|repo)|drop table|rm -rf|contract|agreement|signature|"
    r"legal|lawsuit|on-demand gpu|scale (?:the )?\w* ?(?:fleet|cluster))\b"
)
_ELEVATED_RE = re.compile(
    r"(?i)\b(gpu|tpu|spot|vm|cloud|credits?|deploy(?:ed)?|production|release|public|visibility|kill|sigkill|"
    r"restart|delete|ensemble config|config branch)\b"
)


def _clamp(w: float) -> float:
    return max(W_SLM_MIN, min(W_SLM_MAX, float(w)))


def default_state_dir() -> Path:
    from z0int.paths import home

    return home() / "orchestrator_slm"


def classify_risk(task: Mapping[str, Any] | str) -> str:
    """Risk tier for a task. An explicit ``risk_tier`` / ``high_stakes`` field wins over keyword matching."""
    if isinstance(task, Mapping):
        if task.get("high_stakes"):
            return "high_stakes"
        tier = task.get("risk_tier")
        if tier in RISK_TIERS:
            return str(tier)
        text = str(task.get("prompt") or task.get("text") or "")
    else:
        text = str(task)
    if _HIGH_STAKES_RE.search(text):
        return "high_stakes"
    if _ELEVATED_RE.search(text):
        return "elevated"
    return "routine"


@dataclass
class RouteDecision:
    task_id: str
    risk_tier: str
    route: str  # "slm" (keep local proposal) | "frontier"
    reasons: list[str] = field(default_factory=list)
    blind_audit: bool = False
    tau: float = 0.0
    w_slm: float = W_SLM_DEFAULT
    proposal: dict[str, Any] | None = None

    @property
    def to_frontier(self) -> bool:
        return self.route == "frontier"

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["to_frontier"] = self.to_frontier
        return d


class HierarchicalOrchestratorRouter:
    def __init__(self, w_slm: float = W_SLM_DEFAULT, *, audit_salt: str = "z0int.orchestrator_slm.audit.v1",
                 audit_rate: float = AUDIT_RATE, state_dir: Path | str | None = None):
        self.w_slm = _clamp(w_slm)
        self.audit_salt = audit_salt
        self.audit_rate = float(audit_rate)
        self._state_dir = Path(state_dir).expanduser() if state_dir is not None else None

    # ------------------------------------------------------------------ thresholds
    @property
    def state_dir(self) -> Path:
        return self._state_dir if self._state_dir is not None else default_state_dir()

    @property
    def overrides_path(self) -> Path:
        return self.state_dir / "overrides.jsonl"

    def tau(self, risk_tier: str = "routine") -> float:
        base = 1.0 - self.w_slm
        if risk_tier == "elevated":
            return round(min(TAU_CAP, base + ELEVATED_MARGIN), 6)
        if risk_tier == "high_stakes":
            return 1.0  # unreachable: high stakes always escalates
        return round(base, 6)

    def should_audit_blind(self, task_id: str) -> bool:
        """Deterministic ~25% slice keyed on the task id (same id, same answer, on every machine)."""
        h = int(hashlib.sha256(f"{self.audit_salt}:{task_id}".encode()).hexdigest()[:8], 16)
        return (h % 10_000) < int(round(self.audit_rate * 10_000))

    # ------------------------------------------------------------------ routing
    @staticmethod
    def _task_id(task: Mapping[str, Any]) -> str:
        return str(task.get("id") or task.get("task_id") or hashlib.sha256(
            str(task.get("prompt", "")).encode()).hexdigest()[:16])

    def precheck(self, task: Mapping[str, Any]) -> RouteDecision | None:
        """Deterministic Layer-0 pre-SLM check.

        ``high_stakes`` tasks always escalate to the frontier regardless of what the local SLM proposes,
        so callers can short-circuit before paying SLM latency and avoid generating unused proposals.
        Returns ``None`` for non-``high_stakes`` tasks so execution proceeds to the SLM normally.
        """
        tier = classify_risk(task)
        if tier != "high_stakes":
            return None
        task_id = self._task_id(task)
        reasons = ["high_stakes"]
        audit = self.should_audit_blind(task_id)
        if audit:
            reasons.append("blind_audit")
        return RouteDecision(
            task_id=task_id,
            risk_tier=tier,
            route="frontier",
            reasons=reasons,
            blind_audit=audit,
            tau=self.tau(tier),
            w_slm=self.w_slm,
            proposal=None,
        )

    def route_with_slm(self, task: Mapping[str, Any], slm_fn: Callable[[Mapping[str, Any]], Any]) -> RouteDecision:
        """Run ``precheck`` first; invoke ``slm_fn(task)`` only when the task is not deterministically escalated."""
        fast = self.precheck(task)
        if fast is not None:
            return fast
        return self.route(task, slm_fn(task))

    def route(self, task: Mapping[str, Any], slm_output: Any) -> RouteDecision:
        task_id = self._task_id(task)
        tier = classify_risk(task)
        parsed: ParsedOutput = parse_output(slm_output)
        tau = self.tau(tier)
        reasons: list[str] = []
        if tier == "high_stakes":
            reasons.append("high_stakes")
        if not parsed.ok:
            reasons.append(f"invalid_proposal:{parsed.error}")
        else:
            if parsed.decision == "ESCALATE" or parsed.escalate_to_frontier:
                reasons.append("slm_requested_escalation")
            if parsed.confidence < tau:
                reasons.append(f"confidence_below_tau:{parsed.confidence:.2f}<{tau:.2f}")
        audit = self.should_audit_blind(task_id)
        if audit:
            reasons.append("blind_audit")
        return RouteDecision(
            task_id=task_id, risk_tier=tier, route="frontier" if reasons else "slm", reasons=reasons,
            blind_audit=audit, tau=tau, w_slm=self.w_slm, proposal=parsed.as_dict() if parsed.ok else None,
        )

    def frontier_payload(self, task: Mapping[str, Any], decision: RouteDecision) -> dict[str, Any]:
        """What the frontier sees. Blind audits withhold the SLM proposal."""
        payload = {"task_id": decision.task_id, "risk_tier": decision.risk_tier, "prompt": task.get("prompt", "")}
        if not decision.blind_audit and decision.proposal is not None:
            payload["slm_proposal"] = decision.proposal
        return payload

    # ------------------------------------------------------------------ learning
    def update_positive_bias(self, eval_receipt: Mapping[str, Any]) -> float:
        """Raise ``w_slm`` by one step if the receipt clears the bar. Never lowers it."""
        try:
            cat = float(eval_receipt["catastrophic_miss_rate"])
            acc = float(eval_receipt["accuracy"])
        except (KeyError, TypeError, ValueError):
            return self.w_slm
        if cat <= PROMOTE_MAX_CAT_MISS and acc >= PROMOTE_MIN_ACCURACY:
            self.w_slm = max(self.w_slm, _clamp(round(self.w_slm + BIAS_STEP, 6)))
        return self.w_slm

    def record_frontier_override(self, task_id: str, slm_output: Any, frontier_decision: str, *,
                                 reason: str = "", risk_tier: str | None = None, blind_audit: bool = False) -> dict:
        """Append one override record. Free text is sanitized; the raw SLM reply is reduced to its parsed fields."""
        parsed = parse_output(slm_output)
        rec = {
            "schema": "z0int.orchestrator_slm.override.v1",
            "ts": round(time.time(), 3),
            "task_id": sanitize(str(task_id)),
            "risk_tier": risk_tier,
            "blind_audit": bool(blind_audit),
            "w_slm": self.w_slm,
            "slm_decision": parsed.decision if parsed.ok else None,
            "slm_confidence": parsed.confidence if parsed.ok else None,
            "slm_defect_tags": parsed.defect_tags if parsed.ok else [],
            "slm_error": parsed.error or None,
            "frontier_decision": str(frontier_decision).upper(),
            "agree": parsed.ok and parsed.decision == str(frontier_decision).upper(),
            "reason": sanitize(reason)[:500],
        }
        path = self.overrides_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        return rec
