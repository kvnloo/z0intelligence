"""Conformance tests for the Transfer A 4-layer desktop execution contract."""

from __future__ import annotations

import math

import pytest

from z0int import dispatch_authority, paths
from z0int.desktop_execution_contract import (
    CONFIRMATORY_POLICY_ARM,
    FROZEN_CONFIRMATORY_TAU,
    CuaExecutionOutcome,
    HermesTransportEvent,
    LocalActionProposal,
    evaluate_desktop_escalation,
    evaluate_four_layer_step,
    resolve_transport_recovery,
)


def test_confirmatory_frozen_tau_dispatches_high_confidence_reversible_action() -> None:
    proposal = LocalActionProposal(
        action="TYPE 600/4=",
        min_tok_prob=0.9929,
        irreversible=False,
    )
    decision = evaluate_desktop_escalation(proposal)
    assert decision.route == "dispatch_local"
    assert decision.may_dispatch_locally is True
    assert decision.policy_arm == CONFIRMATORY_POLICY_ARM
    assert decision.frozen_tau == FROZEN_CONFIRMATORY_TAU


def test_escalates_before_irreversible_action_even_at_high_confidence() -> None:
    proposal = LocalActionProposal(
        action="CLICK Submit Wire Transfer",
        min_tok_prob=0.999,
        irreversible=True,
    )
    receipt = evaluate_four_layer_step(proposal)
    assert receipt.escalation.route == "escalate_frontier"
    assert receipt.escalation.reason == "irreversible_action_requires_frontier"
    assert receipt.final_disposition == "escalated_before_dispatch"
    assert receipt.cua_outcome is None
    assert receipt.replay_permitted is False


@pytest.mark.parametrize(
    "action,prob,expected_reason",
    [
        ("UNKNOWN", 0.997, "local_model_abstained_unknown"),
        ("", 0.99, "local_model_abstained_unknown"),
        ("TYPE 4*=", 0.2975, "below_frozen_tau"),
        ("TIMER 7", 0.7677, "below_frozen_tau"),
        ("OPEN Calculator", math.nan, "invalid_min_tok_prob"),
        ("OPEN Calculator", 1.2, "invalid_min_tok_prob"),
    ],
)
def test_low_confidence_unknown_or_invalid_prob_escalates(
    action: str, prob: float, expected_reason: str
) -> None:
    decision = evaluate_desktop_escalation(
        LocalActionProposal(action=action, min_tok_prob=prob)
    )
    assert decision.route == "escalate_frontier"
    assert decision.reason == expected_reason
    assert decision.may_dispatch_locally is False


def test_cua_unstable_post_settle_state_downgrades_confirmed_to_declined() -> None:
    proposal = LocalActionProposal(action="CLICK Submit", min_tok_prob=0.95)
    receipt = evaluate_four_layer_step(
        proposal,
        cua_outcome=CuaExecutionOutcome(
            status="confirmed",
            settle_ms=50,
            settled_state_stable=False,
            reason="state_unstable",
            fresh_ref="p3:1",
        ),
        transport_event=HermesTransportEvent(tool_name="browser_click", error_kind="none"),
    )
    assert receipt.cua_outcome is not None
    assert receipt.cua_outcome.status == "declined"
    assert receipt.cua_outcome.reason == "state_unstable"
    assert receipt.final_disposition == "cua_declined:state_unstable"
    assert receipt.replay_permitted is False


def test_hermes_connection_closed_replays_reads_but_never_replays_mutations() -> None:
    read_rec = resolve_transport_recovery(
        HermesTransportEvent(tool_name="list_windows", error_kind="mcp_connection_closed")
    )
    assert read_rec.reconnect_session is True
    assert read_rec.replay_allowed is True
    assert read_rec.outcome_code == "reconnected_replay_safe_read"

    for mutating_tool in ("click", "type_text", "browser_click"):
        mut_rec = resolve_transport_recovery(
            HermesTransportEvent(tool_name=mutating_tool, error_kind="mcp_connection_closed")
        )
        assert mut_rec.reconnect_session is True
        assert mut_rec.replay_allowed is False
        assert mut_rec.outcome_code == "transport_outcome_unknown"
        assert mut_rec.next_step == "fresh_state"

    timeout_rec = resolve_transport_recovery(
        HermesTransportEvent(tool_name="type_text", error_kind="timeout")
    )
    assert timeout_rec.mark_timeout_suspect is True
    assert timeout_rec.replay_allowed is False
    assert timeout_rec.outcome_code == "timeout_outcome_unknown"


def test_uncertain_hermes_transport_loss_matches_dispatch_authority_no_replay(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(paths, "home", lambda: tmp_path)
    proposal = LocalActionProposal(action="TYPE wxy", min_tok_prob=0.98)
    receipt = evaluate_four_layer_step(
        proposal,
        transport_event=HermesTransportEvent(
            tool_name="type_text", error_kind="mcp_connection_closed"
        ),
    )
    assert receipt.final_disposition == "transport_outcome_unknown"
    assert receipt.replay_permitted is False
    assert receipt.cua_outcome is not None
    assert receipt.cua_outcome.status == "uncertain"

    # Durable dispatch_authority ledger refuses re-execution of the same interrupted claim.
    request = {
        "harness": "hermes",
        "trace_id": "transfer-a-op-001",
        "parent_agent": "desktop-session",
        "function": "type_text",
        "payload": {"text": "wxy"},
    }
    key = dispatch_authority.identity(request)
    dispatch_authority.started(request, key)
    prior = dispatch_authority.previous(request, key)
    assert prior is not None
    recheck = dispatch_authority.replay(prior)
    assert recheck["ok"] is False
    assert recheck["executed"] is False
    assert recheck["execution_status"] == "uncertain"
