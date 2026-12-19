"""CF-02: unified 5-layer CuaCascadePolicy (Tier 0/1a/1b/2 + settle + Hermes recovery)."""

from __future__ import annotations

import math

import pytest

from z0int import dispatch_authority, paths
from z0int.cua_cascade_policy import (
    CascadeStep,
    CompiledProcedure,
    CuaCascadePolicy,
    DexterAction,
    DexterObservation,
    FrontierProposal,
    match_number_word_task,
    parse_number_words,
)
from z0int.desktop_execution_contract import (
    FROZEN_CONFIRMATORY_TAU,
    CuaExecutionOutcome,
    HermesTransportEvent,
    LocalActionProposal,
)

POLICY = CuaCascadePolicy(
    procedures={
        "calc.example": CompiledProcedure(
            site="calc.example", procedure_id="calc-clear-v3", generation="g42",
            steps=("CLICK #clear", "TYPE 0"),
        ),
        "bank.example": CompiledProcedure(
            site="bank.example", procedure_id="wire-v1", generation="g7",
            steps=("CLICK #send",), irreversible=True,
        ),
    }
)


def hobby(action: str = "CLICK OK", prob: float = 0.95, **kw) -> LocalActionProposal:
    return LocalActionProposal(action=action, min_tok_prob=prob, **kw)


def dexter(action: DexterAction | None = DexterAction("click", 100, 200), *, stop: float = 0.1,
           sig: str = "s3", recent: tuple[str, ...] = ("s1", "s2"), **kw) -> DexterObservation:
    return DexterObservation(action=action, stop_prob=stop, screen_width=1280, screen_height=800,
                             progress_signature=sig, recent_signatures=recent, **kw)


def path(receipt) -> list[tuple[str, str]]:
    return [(t.from_tier, t.to_tier) for t in receipt.trail]


# ---------------------------------------------------------------- policy construction


def test_confirmatory_tau_is_frozen() -> None:
    assert CuaCascadePolicy().hobbylm_tau == FROZEN_CONFIRMATORY_TAU == 0.84
    with pytest.raises(ValueError, match="frozen"):
        CuaCascadePolicy(hobbylm_tau=0.7)


@pytest.mark.parametrize("kw", [{"dexter_stop_tau": 0.0}, {"dexter_stop_tau": math.nan},
                                {"dexter_stop_tau": 1.5}, {"max_no_progress": 0},
                                {"min_settle_ms": -1}])
def test_invalid_policy_parameters_rejected(kw) -> None:
    with pytest.raises(ValueError):
        CuaCascadePolicy(**kw)


# ---------------------------------------------------------------- Tier 0


@pytest.mark.parametrize("text,value", [("twelve", 12), ("twenty-one", 21),
                                        ("one hundred and five", 105), ("three thousand two", 3002),
                                        ("600", 600), ("banana", None), ("", None)])
def test_parse_number_words(text: str, value: int | None) -> None:
    assert parse_number_words(text) == value


@pytest.mark.parametrize("task,action,value", [
    ("What is twelve times four?", "TYPE 12*4=", 48),
    ("six hundred divided by four", "TYPE 600/4=", 150),
    ("calculate seven minus nine", "TYPE 7-9=", -2),
    ("what's three over two", "TYPE 3/2=", 1.5),
    ("forty-two plus 8", "TYPE 42+8=", 50),
    ("Set a timer for seven minutes", "TIMER 7", 420),
    ("timer for thirty seconds", "TIMER 30s", 30),
    ("set timer for two hours", "TIMER 2h", 7200),
])
def test_number_word_matcher(task: str, action: str, value) -> None:
    m = match_number_word_task(task)
    assert m is not None and m.action == action and m.value == value


@pytest.mark.parametrize("task", ["five divided by zero", "open the settings app",
                                  "what is apple plus pear", "set a timer for zero minutes"])
def test_number_word_matcher_declines(task: str) -> None:
    assert match_number_word_task(task) is None


def test_number_word_tier0_bypass_makes_zero_llm_calls_even_with_low_confidence_hobbylm() -> None:
    # HobbyLM scored 0.2975 on "TYPE 4*=" in the confirmatory arm; Tier 0 never asks it.
    r = POLICY.decide(CascadeStep(task="what is twelve times four",
                                  hobbylm=hobby("TYPE 4*=", 0.2975)))
    assert (r.tier, r.route, r.action, r.llm_calls) == ("tier0_deterministic", "dispatch", "TYPE 12*4=", 0)
    assert r.escalation is None and r.trail == ()
    assert r.tier0 is not None and r.tier0.value == 48


def test_timer_tier0_bypass() -> None:
    r = POLICY.decide(CascadeStep(task="set a timer for seven minutes", hobbylm=hobby("TIMER 7", 0.7677)))
    assert (r.tier, r.action, r.llm_calls) == ("tier0_deterministic", "TIMER 7", 0)


def test_compiled_procedure_fresh_generation_runs_at_tier0() -> None:
    r = POLICY.decide(CascadeStep(task="clear", site="calc.example", site_generation="g42"))
    assert r.tier == "tier0_deterministic" and r.llm_calls == 0
    assert r.tier0 is not None and r.tier0.procedure_id == "calc-clear-v3"
    assert r.action == "CLICK #clear ; TYPE 0"


@pytest.mark.parametrize("gen,reason", [("g43", "compiled_procedure_stale"),
                                        (None, "compiled_procedure_generation_unknown")])
def test_compiled_procedure_freshness_guard_falls_through(gen, reason) -> None:
    r = POLICY.decide(CascadeStep(task="clear", site="calc.example", site_generation=gen,
                                  hobbylm=hobby("CLICK Clear", 0.97)))
    assert r.trail[0].reason == reason
    assert (r.tier, r.llm_calls) == ("tier1a_hobbylm", 1)


# ---------------------------------------------------------------- irreversible short-circuit


@pytest.mark.parametrize("step", [
    CascadeStep(task="what is two plus two", irreversible=True),  # beats even Tier 0
    CascadeStep(task="send", hobbylm=hobby("CLICK Submit Wire", 0.999, irreversible=True)),
    CascadeStep(task="send", dexter=dexter(DexterAction("click", 5, 5, irreversible=True))),
    CascadeStep(task="wire", site="bank.example", site_generation="g7"),
])
def test_irreversible_short_circuits_to_frontier_before_any_local_tier(step) -> None:
    r = POLICY.decide(step)
    assert r.tier == "tier2_frontier" and r.route == "await_frontier"
    assert r.reason == "irreversible_action_requires_frontier"
    assert r.llm_calls == 0 and r.dispatched is False
    assert r.final_disposition == "escalated_before_dispatch"
    assert path(r) == [("entry", "tier2_frontier")]


def test_irreversible_executes_only_via_frontier_proposal() -> None:
    r = POLICY.decide(CascadeStep(task="send", irreversible=True,
                                  frontier=FrontierProposal("CLICK Submit Wire")))
    assert (r.tier, r.route, r.action, r.llm_calls) == ("tier2_frontier", "dispatch", "CLICK Submit Wire", 1)


def test_stale_irreversible_procedure_is_not_treated_as_running() -> None:
    r = POLICY.decide(CascadeStep(task="wire", site="bank.example", site_generation="g8"))
    assert r.trail[0].reason == "compiled_procedure_stale"
    assert r.tier == "tier2_frontier"


# ---------------------------------------------------------------- Tier 1a


def test_tier1a_dispatches_at_or_above_frozen_tau() -> None:
    for prob in (0.84, 0.9929):
        r = POLICY.decide(CascadeStep(task="open calculator", hobbylm=hobby("OPEN Calculator", prob)))
        assert (r.tier, r.route, r.llm_calls) == ("tier1a_hobbylm", "dispatch", 1)
        assert r.escalation is not None and r.escalation.reason == "confirmatory_tau_passed"
        assert path(r) == [("tier0_deterministic", "tier1a_hobbylm")]


@pytest.mark.parametrize("action,prob,reason", [("UNKNOWN", 0.99, "local_model_abstained_unknown"),
                                                ("CLICK OK", 0.8399, "below_frozen_tau"),
                                                ("CLICK OK", math.nan, "invalid_min_tok_prob")])
def test_tier1a_to_tier2_without_dexter(action, prob, reason) -> None:
    r = POLICY.decide(CascadeStep(task="open calculator", hobbylm=hobby(action, prob)))
    assert r.tier == "tier2_frontier" and r.reason == reason
    assert path(r) == [("tier0_deterministic", "tier1a_hobbylm"), ("tier1a_hobbylm", "tier2_frontier")]
    assert r.llm_calls == 1 and r.dispatched is False


def test_tier1a_to_tier1b_when_dexter_observation_present() -> None:
    r = POLICY.decide(CascadeStep(task="open calculator", hobbylm=hobby("UNKNOWN", 0.99), dexter=dexter()))
    assert path(r) == [("tier0_deterministic", "tier1a_hobbylm"), ("tier1a_hobbylm", "tier1b_dexter")]
    assert (r.tier, r.route, r.reason, r.llm_calls) == ("tier1b_dexter", "dispatch", "dexter_continue", 2)
    assert r.action == "CLICK@100,200"


def test_no_hobbylm_goes_straight_to_dexter() -> None:
    r = POLICY.decide(CascadeStep(task="scroll down", dexter=dexter(DexterAction("scroll"))))
    assert r.trail[1].reason == "hobbylm_not_consulted"
    assert (r.tier, r.llm_calls, r.action) == ("tier1b_dexter", 1, "SCROLL")


# ---------------------------------------------------------------- Tier 1b Dexter


def test_dexter_stop_continue_and_pluggable_stop_tau() -> None:
    step = CascadeStep(task="finish form", dexter=dexter(stop=0.6))
    stop = POLICY.decide(step)
    assert (stop.route, stop.final_disposition, stop.dispatched) == ("stop", "dexter_stop", False)
    strict = CuaCascadePolicy(dexter_stop_tau=0.9).decide(step)
    assert (strict.route, strict.reason) == ("dispatch", "dexter_continue")


@pytest.mark.parametrize("obs,reason", [
    (dexter(parity_ok=False), "dexter_parity_mismatch"),
    (dexter(DexterAction("click", 1280, 10)), "dexter_action_out_of_bounds"),
    (dexter(DexterAction("click", -1, 10)), "dexter_action_out_of_bounds"),
    (dexter(DexterAction("click", 5, None)), "dexter_action_out_of_bounds"),
    (dexter(DexterAction("click")), "dexter_action_out_of_bounds"),
    (dexter(sig="s", recent=("s", "s", "s")), "dexter_no_progress_loop"),
    (dexter(stop=math.nan), "dexter_invalid_stop_prob"),
])
def test_dexter_fails_closed_without_frontier(obs, reason) -> None:
    r = POLICY.decide(CascadeStep(task="t", dexter=obs, frontier=FrontierProposal("CLICK X")))
    assert (r.tier, r.route, r.reason) == ("tier1b_dexter", "halt", reason)
    assert r.final_disposition == f"halted:{reason}"
    assert r.dispatched is False and r.action is None and r.llm_calls == 1


def test_no_progress_needs_full_window() -> None:
    r = POLICY.decide(CascadeStep(task="t", dexter=dexter(sig="s", recent=("x", "s", "s"))))
    assert r.route == "dispatch"


@pytest.mark.parametrize("obs,reason", [
    (dexter(state="ambiguous"), "dexter_state_ambiguous"),
    (dexter(state="impossible"), "dexter_state_impossible"),
    (dexter(action=None), "dexter_no_action_below_stop_tau"),
])
def test_dexter_hands_off_to_frontier(obs, reason) -> None:
    r = POLICY.decide(CascadeStep(task="t", dexter=obs, frontier=FrontierProposal("CLICK Next")))
    assert path(r)[-1] == ("tier1b_dexter", "tier2_frontier") and r.trail[-1].reason == reason
    assert (r.tier, r.route, r.action, r.llm_calls) == ("tier2_frontier", "dispatch", "CLICK Next", 2)


# ---------------------------------------------------------------- Tier 2


def test_frontier_unavailable_and_abstention_halt() -> None:
    off = CuaCascadePolicy(frontier_available=False).decide(CascadeStep(task="x", irreversible=True))
    assert off.final_disposition == "halted:frontier_unavailable"
    abst = POLICY.decide(CascadeStep(task="x", frontier=FrontierProposal("UNKNOWN")))
    assert (abst.route, abst.final_disposition, abst.dispatched) == ("halt", "halted:frontier_abstained", False)


# ---------------------------------------------------------------- Layer 3 settle


def test_settle_unstable_downgrades_confirmed_to_declined() -> None:
    r = POLICY.decide(CascadeStep(
        task="what is two plus two",
        cua_outcome=CuaExecutionOutcome(status="confirmed", settle_ms=50,
                                        settled_state_stable=False, fresh_ref="p3:1"),
    ))
    assert r.tier == "tier0_deterministic"
    assert r.cua_outcome is not None and r.cua_outcome.status == "declined"
    assert r.cua_outcome.fresh_ref is None
    assert r.final_disposition == "cua_declined:state_unstable"


def test_settle_stable_confirms_and_policy_minimum_enforced() -> None:
    ok = CascadeStep(task="what is two plus two",
                     cua_outcome=CuaExecutionOutcome(status="confirmed", settle_ms=50))
    assert POLICY.decide(ok).final_disposition == "confirmed_settled"
    strict = CuaCascadePolicy(min_settle_ms=200).decide(ok)
    assert strict.final_disposition == "cua_declined:settle_ms_below_policy"
    plain = POLICY.decide(CascadeStep(task="what is two plus two",
                                      cua_outcome=CuaExecutionOutcome(status="confirmed")))
    assert plain.final_disposition == "confirmed"


def test_settle_not_applied_when_nothing_dispatched() -> None:
    r = POLICY.decide(CascadeStep(task="x", irreversible=True,
                                  cua_outcome=CuaExecutionOutcome(status="confirmed")))
    assert r.cua_outcome is None and r.final_disposition == "escalated_before_dispatch"


# ---------------------------------------------------------------- Layer 4 Hermes


def _request(trace: str = "cf02-op-001") -> dict:
    return {"harness": "hermes", "trace_id": trace, "parent_agent": "desktop-session",
            "function": "type_text", "payload": {"text": "wxy"}}


@pytest.fixture
def ledger_home(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(paths, "home", lambda: tmp_path)
    return tmp_path


def test_hermes_drop_on_interrupted_mutation_stays_uncertain_and_never_replays(ledger_home) -> None:
    req = _request()
    key = dispatch_authority.identity(req)
    dispatch_authority.started(req, key)
    r = POLICY.decide(CascadeStep(
        task="type wxy", hobbylm=hobby("TYPE wxy", 0.98), dispatch_request=req,
        transport_event=HermesTransportEvent(tool_name="type_text", error_kind="mcp_connection_closed"),
    ))
    assert r.final_disposition == "transport_outcome_unknown"
    assert r.hermes_recovery is not None and r.hermes_recovery.reconnect_session is True
    assert r.cua_outcome is not None and r.cua_outcome.status == "uncertain"
    assert r.replay_permitted is False and r.mutation_replayed is False
    assert r.ledger is not None and r.ledger["status"] == "uncertain"
    assert r.ledger["replay"]["executed"] is False


def test_hermes_drop_after_completed_claim_returns_recorded_result(ledger_home) -> None:
    req = _request("cf02-op-002")
    key = dispatch_authority.identity(req)
    row = dispatch_authority.started(req, key)
    dispatch_authority.finished(row, {"ok": True, "executed": True}, req)
    calls: list[int] = []
    r = POLICY.decide(CascadeStep(
        task="type wxy", hobbylm=hobby("TYPE wxy", 0.98), dispatch_request=req,
        transport_event=HermesTransportEvent(tool_name="type_text", error_kind="timeout"),
    ))
    assert r.final_disposition == "recovered_from_ledger"
    assert r.ledger is not None and r.ledger["status"] == "completed"
    assert r.ledger["replay"]["replayed"] is True and r.ledger["replay"]["ok"] is True
    assert r.mutation_replayed is False and r.replay_permitted is False and calls == []


def test_hermes_drop_without_prior_claim_or_request_fails_closed(ledger_home) -> None:
    ev = HermesTransportEvent(tool_name="click", error_kind="transient_daemon")
    no_claim = POLICY.decide(CascadeStep(task="what is one plus one", transport_event=ev,
                                         dispatch_request=_request("never-started")))
    assert no_claim.final_disposition == "transport_outcome_unknown"
    assert no_claim.ledger == {"status": "no_prior_claim", "executed": False}
    no_req = POLICY.decide(CascadeStep(task="what is one plus one", transport_event=ev))
    assert no_req.final_disposition == "transport_outcome_unknown" and no_req.ledger is None


def test_hermes_bad_request_is_ledger_error_not_crash(ledger_home) -> None:
    r = POLICY.decide(CascadeStep(
        task="what is one plus one", dispatch_request={"harness": "hermes"},
        transport_event=HermesTransportEvent(tool_name="click", error_kind="timeout")))
    assert r.ledger is not None and r.ledger["status"] == "ledger_error"
    assert r.final_disposition == "timeout_outcome_unknown"


def test_hermes_replay_safe_read_permits_replay() -> None:
    r = POLICY.decide(CascadeStep(
        task="list windows", hobbylm=hobby("LIST windows", 0.97),
        transport_event=HermesTransportEvent(tool_name="list_windows", error_kind="mcp_connection_closed"),
        cua_outcome=CuaExecutionOutcome(status="confirmed")))
    assert r.replay_permitted is True and r.mutation_replayed is False
    assert r.final_disposition == "confirmed"


# ---------------------------------------------------------------- end-to-end + receipt


def test_full_five_layer_walk_and_receipt_serialises() -> None:
    r = POLICY.decide(CascadeStep(
        task="book the cheapest seat", hobbylm=hobby("CLICK seat", 0.61),
        dexter=dexter(state="ambiguous"), frontier=FrontierProposal("CLICK #seat-14C", "frontier-x"),
        cua_outcome=CuaExecutionOutcome(status="confirmed", settle_ms=80),
        transport_event=HermesTransportEvent(tool_name="click"),
    ))
    assert path(r) == [("tier0_deterministic", "tier1a_hobbylm"), ("tier1a_hobbylm", "tier1b_dexter"),
                       ("tier1b_dexter", "tier2_frontier")]
    assert [t.reason for t in r.trail] == ["no_deterministic_match", "below_frozen_tau",
                                           "dexter_state_ambiguous"]
    assert (r.llm_calls, r.final_disposition) == (3, "confirmed_settled")
    d = r.to_dict()
    assert d["tier"] == "tier2_frontier" and d["trail"][2]["to_tier"] == "tier2_frontier"
    assert d["escalation"]["policy_arm"] == "confirmatory_unk_tau_0_84"
    assert d["policy_version"] == "cua_cascade_v1"
