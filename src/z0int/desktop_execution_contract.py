"""Four-layer local-first desktop execution contract (Transfer A).

Separates responsibilities across the four collaborating layers:
1. Local proposer (e.g. HobbyLM-1B): proposes a candidate action + pre-sampling ``min_tok_prob``.
2. Policy & escalation (z0intelligence): evaluates Prajhan's frozen ``tau = 0.84`` +
   ``UNKNOWN`` confirmatory arm and escalates BEFORE irreversible actions.
3. Execution & settling (trycua/cua): enforces fresh-snapshot proof and optional
   ``settle_ms`` dual-snapshot stability (declining ``state_unstable`` on async resets).
4. Session recovery (NousResearch/hermes-agent): reconnects closed/timed-out MCP
   transports while guaranteeing zero automatic replay of uncertain mutations.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any, Literal

FROZEN_CONFIRMATORY_TAU = 0.84
CONFIRMATORY_POLICY_ARM = "confirmatory_unk_tau_0_84"

DEFAULT_REPLAY_SAFE_TOOLS: frozenset[str] = frozenset(
    {
        "get_cursor_position",
        "get_displays",
        "get_screen_size",
        "get_window_state",
        "list_apps",
        "list_windows",
    }
)

EscalationRoute = Literal["dispatch_local", "escalate_frontier"]
CuaStatus = Literal["confirmed", "declined", "refused", "uncertain"]
TransportErrorKind = Literal["none", "timeout", "mcp_connection_closed", "transient_daemon"]


@dataclass(frozen=True)
class LocalActionProposal:
    action: str
    min_tok_prob: float
    irreversible: bool = False
    domain: str = "desktop"
    model_id: str = "HobbyLM-1B-Q8_0"
    model_sha: str | None = None


@dataclass(frozen=True)
class EscalationDecision:
    route: EscalationRoute
    reason: str
    policy_arm: str
    frozen_tau: float
    min_tok_prob: float
    irreversible: bool
    may_dispatch_locally: bool


@dataclass(frozen=True)
class CuaExecutionOutcome:
    status: CuaStatus
    settle_ms: int = 0
    settled_state_stable: bool = True
    reason: str | None = None
    fresh_ref: str | None = None

    def normalized(self) -> CuaExecutionOutcome:
        """Fail closed if settling was enabled and post-settle state was unstable."""
        if self.settle_ms < 0:
            return CuaExecutionOutcome(
                status="declined",
                settle_ms=self.settle_ms,
                settled_state_stable=False,
                reason="invalid_settle_ms",
                fresh_ref=None,
            )
        if self.settle_ms > 0 and not self.settled_state_stable and self.status == "confirmed":
            return CuaExecutionOutcome(
                status="declined",
                settle_ms=self.settle_ms,
                settled_state_stable=False,
                reason=self.reason or "state_unstable",
                fresh_ref=None,
            )
        return self


@dataclass(frozen=True)
class HermesTransportEvent:
    tool_name: str
    error_kind: TransportErrorKind = "none"
    replay_safe_tools: frozenset[str] = DEFAULT_REPLAY_SAFE_TOOLS


@dataclass(frozen=True)
class HermesRecoveryDecision:
    reconnect_session: bool
    mark_timeout_suspect: bool
    replay_allowed: bool
    outcome_code: str
    next_step: str


@dataclass(frozen=True)
class FourLayerContractReceipt:
    proposal: LocalActionProposal
    escalation: EscalationDecision
    cua_outcome: CuaExecutionOutcome | None
    hermes_recovery: HermesRecoveryDecision | None
    final_disposition: str
    replay_permitted: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal": asdict(self.proposal),
            "escalation": asdict(self.escalation),
            "cua_outcome": asdict(self.cua_outcome) if self.cua_outcome is not None else None,
            "hermes_recovery": (
                asdict(self.hermes_recovery) if self.hermes_recovery is not None else None
            ),
            "final_disposition": self.final_disposition,
            "replay_permitted": self.replay_permitted,
        }


def evaluate_desktop_escalation(
    proposal: LocalActionProposal,
    *,
    frozen_tau: float = FROZEN_CONFIRMATORY_TAU,
    allow_local_irreversible: bool = False,
) -> EscalationDecision:
    """Apply Prajhan's frozen tau=0.84 + UNKNOWN arm with pre-irreversible escalation."""
    action_norm = proposal.action.strip().upper()
    prob = proposal.min_tok_prob

    if not math.isfinite(frozen_tau) or not (0.0 <= frozen_tau <= 1.0):
        raise ValueError("frozen_tau must be finite and in [0.0, 1.0]")

    if proposal.irreversible and not allow_local_irreversible:
        return EscalationDecision(
            route="escalate_frontier",
            reason="irreversible_action_requires_frontier",
            policy_arm=CONFIRMATORY_POLICY_ARM,
            frozen_tau=frozen_tau,
            min_tok_prob=prob,
            irreversible=True,
            may_dispatch_locally=False,
        )

    if not action_norm or action_norm == "UNKNOWN":
        return EscalationDecision(
            route="escalate_frontier",
            reason="local_model_abstained_unknown",
            policy_arm=CONFIRMATORY_POLICY_ARM,
            frozen_tau=frozen_tau,
            min_tok_prob=prob,
            irreversible=proposal.irreversible,
            may_dispatch_locally=False,
        )

    if not math.isfinite(prob) or prob < 0.0 or prob > 1.0:
        return EscalationDecision(
            route="escalate_frontier",
            reason="invalid_min_tok_prob",
            policy_arm=CONFIRMATORY_POLICY_ARM,
            frozen_tau=frozen_tau,
            min_tok_prob=prob,
            irreversible=proposal.irreversible,
            may_dispatch_locally=False,
        )

    if prob < frozen_tau:
        return EscalationDecision(
            route="escalate_frontier",
            reason="below_frozen_tau",
            policy_arm=CONFIRMATORY_POLICY_ARM,
            frozen_tau=frozen_tau,
            min_tok_prob=prob,
            irreversible=proposal.irreversible,
            may_dispatch_locally=False,
        )

    return EscalationDecision(
        route="dispatch_local",
        reason="confirmatory_tau_passed",
        policy_arm=CONFIRMATORY_POLICY_ARM,
        frozen_tau=frozen_tau,
        min_tok_prob=prob,
        irreversible=proposal.irreversible,
        may_dispatch_locally=True,
    )


def resolve_transport_recovery(event: HermesTransportEvent) -> HermesRecoveryDecision:
    """Enforce fail-closed Hermes MCP recovery: never replay uncertain mutations."""
    is_replay_safe = event.tool_name in event.replay_safe_tools

    if event.error_kind == "none":
        return HermesRecoveryDecision(
            reconnect_session=False,
            mark_timeout_suspect=False,
            replay_allowed=False,
            outcome_code="ok",
            next_step="continue",
        )

    if event.error_kind == "timeout":
        return HermesRecoveryDecision(
            reconnect_session=False,
            mark_timeout_suspect=True,
            replay_allowed=False,
            outcome_code="timeout_outcome_unknown",
            next_step="fresh_state",
        )

    if event.error_kind == "mcp_connection_closed":
        if is_replay_safe:
            return HermesRecoveryDecision(
                reconnect_session=True,
                mark_timeout_suspect=False,
                replay_allowed=True,
                outcome_code="reconnected_replay_safe_read",
                next_step="return_replayed_read",
            )
        return HermesRecoveryDecision(
            reconnect_session=True,
            mark_timeout_suspect=False,
            replay_allowed=False,
            outcome_code="transport_outcome_unknown",
            next_step="fresh_state",
        )

    if event.error_kind == "transient_daemon":
        if is_replay_safe:
            return HermesRecoveryDecision(
                reconnect_session=False,
                mark_timeout_suspect=False,
                replay_allowed=True,
                outcome_code="cli_fallback_replay_safe_read",
                next_step="return_cli_read",
            )
        return HermesRecoveryDecision(
            reconnect_session=False,
            mark_timeout_suspect=False,
            replay_allowed=False,
            outcome_code="transport_outcome_unknown",
            next_step="fresh_state",
        )

    raise ValueError(f"Unsupported transport error_kind: {event.error_kind!r}")


def evaluate_four_layer_step(
    proposal: LocalActionProposal,
    *,
    cua_outcome: CuaExecutionOutcome | None = None,
    transport_event: HermesTransportEvent | None = None,
    frozen_tau: float = FROZEN_CONFIRMATORY_TAU,
    allow_local_irreversible: bool = False,
) -> FourLayerContractReceipt:
    """Evaluate one step across HobbyLM -> z0intelligence -> Cua -> Hermes."""
    escalation = evaluate_desktop_escalation(
        proposal,
        frozen_tau=frozen_tau,
        allow_local_irreversible=allow_local_irreversible,
    )
    if not escalation.may_dispatch_locally:
        return FourLayerContractReceipt(
            proposal=proposal,
            escalation=escalation,
            cua_outcome=None,
            hermes_recovery=None,
            final_disposition="escalated_before_dispatch",
            replay_permitted=False,
        )

    recovery = (
        resolve_transport_recovery(transport_event)
        if transport_event is not None
        else None
    )
    if recovery is not None and recovery.outcome_code in {
        "timeout_outcome_unknown",
        "transport_outcome_unknown",
    }:
        uncertain_cua = CuaExecutionOutcome(
            status="uncertain",
            settle_ms=cua_outcome.settle_ms if cua_outcome is not None else 0,
            settled_state_stable=False,
            reason=recovery.outcome_code,
            fresh_ref=None,
        )
        return FourLayerContractReceipt(
            proposal=proposal,
            escalation=escalation,
            cua_outcome=uncertain_cua,
            hermes_recovery=recovery,
            final_disposition=recovery.outcome_code,
            replay_permitted=False,
        )

    normalized_cua = cua_outcome.normalized() if cua_outcome is not None else None
    if normalized_cua is None:
        return FourLayerContractReceipt(
            proposal=proposal,
            escalation=escalation,
            cua_outcome=None,
            hermes_recovery=recovery,
            final_disposition="ready_for_cua_dispatch",
            replay_permitted=False,
        )

    if normalized_cua.status == "confirmed":
        disposition = "confirmed_settled" if normalized_cua.settle_ms > 0 else "confirmed"
    elif normalized_cua.status == "declined":
        disposition = f"cua_declined:{normalized_cua.reason or 'unspecified'}"
    elif normalized_cua.status == "refused":
        disposition = f"cua_refused:{normalized_cua.reason or 'unspecified'}"
    else:
        disposition = f"cua_uncertain:{normalized_cua.reason or 'unspecified'}"

    return FourLayerContractReceipt(
        proposal=proposal,
        escalation=escalation,
        cua_outcome=normalized_cua,
        hermes_recovery=recovery,
        final_disposition=disposition,
        replay_permitted=bool(recovery.replay_allowed) if recovery is not None else False,
    )
