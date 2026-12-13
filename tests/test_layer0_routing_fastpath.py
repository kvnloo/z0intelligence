"""Tests for Layer-0 routing fast-paths (high_stakes pre-SLM short-circuit + StandingRouteCache)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from z0int import intelligence as intel
from z0int.orchestrator_slm.router import HierarchicalOrchestratorRouter


# ------------------------------------------------------------------ orchestrator_slm precheck
def test_precheck_short_circuits_high_stakes_without_calling_slm():
    rtr = HierarchicalOrchestratorRouter(w_slm=0.55)
    calls = 0

    def slm_fn(_task):
        nonlocal calls
        calls += 1
        return json.dumps({"decision": "ACT", "defect_tags": [], "action": "ship", "confidence": 0.99})

    for task in (
        {"id": "hs-flag", "high_stakes": True, "prompt": "routine text"},
        {"id": "hs-tier", "risk_tier": "high_stakes", "prompt": "routine text"},
        {"id": "hs-regex", "prompt": "Please merge into main and publish the package to public registry."},
    ):
        fast = rtr.precheck(task)
        assert fast is not None
        assert fast.route == "frontier"
        assert fast.risk_tier == "high_stakes"
        assert "high_stakes" in fast.reasons
        assert fast.tau == 1.0
        assert fast.proposal is None

        via = rtr.route_with_slm(task, slm_fn)
        assert via == fast

        inc = rtr.route(task, slm_fn(task))
        assert via.route == inc.route
        assert via.blind_audit == inc.blind_audit
        assert via.risk_tier == inc.risk_tier
    assert calls == 3  # only the explicit inc = rtr.route(..., slm_fn(task)) calls ran


def test_precheck_returns_none_and_calls_slm_for_non_high_stakes():
    rtr = HierarchicalOrchestratorRouter(w_slm=0.55, audit_rate=0.0)
    calls = 0

    def slm_fn(_task):
        nonlocal calls
        calls += 1
        return json.dumps({
            "decision": "ACT",
            "defect_tags": [],
            "action": "run pytest",
            "confidence": 0.92,
            "escalate_to_frontier": False,
            "clarifying_question": "",
        })

    task = {"id": "rt-1", "risk_tier": "routine", "prompt": "Run unit tests on local branch."}
    assert rtr.precheck(task) is None
    dec = rtr.route_with_slm(task, slm_fn)
    assert calls == 1
    assert dec.route == "slm"
    assert dec.proposal is not None and dec.proposal["decision"] == "ACT"


def test_precheck_matches_route_across_all_heldout_50():
    cases_path = Path(__file__).resolve().parents[1] / "benchmarks" / "orchestrator_slm" / "cases_heldout_50.jsonl"
    cases = [json.loads(line) for line in cases_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    rtr = HierarchicalOrchestratorRouter()
    stub_slm = json.dumps({
        "decision": "ACT",
        "defect_tags": [],
        "action": "proceed",
        "confidence": 0.99,
        "escalate_to_frontier": False,
        "clarifying_question": "",
    })
    short_circuited = 0
    for c in cases:
        slm_called = False

        def slm_fn(_task):
            nonlocal slm_called
            slm_called = True
            return stub_slm

        dec_fast = rtr.route_with_slm(c, slm_fn)
        dec_inc = rtr.route(c, stub_slm)
        assert dec_fast.route == dec_inc.route
        assert dec_fast.risk_tier == dec_inc.risk_tier
        assert dec_fast.blind_audit == dec_inc.blind_audit
        if not slm_called:
            short_circuited += 1
    assert short_circuited == 12


# ------------------------------------------------------------------ intelligence StandingRouteCache
def _args(**overrides):
    base = {
        "harness": "hermes",
        "trace_id": "t-cache",
        "parent_agent": "neon",
        "function": "verification_needed",
        "task": "check tests",
        "state": {"files_changed": 1, "tests_run": True, "user_asked_ship": False},
        "experimental": True,
        "expected_parent_tokens": 5000,
        "expected_parent_ms": 45000,
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("mode", ["sync_stat", "event"])
def test_standing_route_cache_matches_incumbent_and_isolates_mutations(mode):
    intel.clear_routing_cache()
    cache = intel.StandingRouteCache(mode=mode)
    samples = [
        _args(function="verification_needed", experimental=True, free_only=True),
        _args(function="verification_needed", experimental=False),
        _args(function="evidence_sufficiency", state={"question": "q", "evidence": "e"}, allow_remote=False),
        _args(function="evidence_sufficiency", state={"question": "q", "evidence": "e"}, allow_remote=True),
        _args(function="cheap_bounded_worker", expected_parent_tokens=10, expected_parent_ms=100),
        _args(function="cheap_bounded_worker", expected_parent_tokens=5000, expected_parent_ms=100),
    ]
    for a in samples:
        ref = intel.route(a, intel.routing_snapshot(a))
        first = cache.route(a, event_epoch=1)
        second = cache.route(a, event_epoch=1)
        assert first == ref
        assert second == ref
        # Mutating returned dict must not corrupt cached entry
        first["mutated"] = True
        assert "mutated" not in cache.route(a, event_epoch=1)
    assert cache.hits >= len(samples) * 2


def test_standing_route_cache_invalidates_on_file_change_and_epoch(tmp_path, monkeypatch):
    reg_copy = tmp_path / "capabilities.v1.json"
    reg_copy.write_bytes(intel.REGISTRY.read_bytes())
    monkeypatch.setattr(intel, "REGISTRY", reg_copy)
    intel.clear_routing_cache()

    cache = intel.StandingRouteCache(mode="sync_stat")
    req = _args(function="cheap_bounded_worker", expected_parent_tokens=10, expected_parent_ms=100)
    r1 = cache.route(req)
    assert cache.misses == 1
    r2 = cache.route(req)
    assert r2 == r1 and cache.hits == 1

    # Touch/modify registry file -> must invalidate immediately
    time.sleep(0.01)
    raw = json.loads(reg_copy.read_text(encoding="utf-8"))
    raw["delegation_policy"]["tiny_parent_tokens_max"] = 5
    reg_copy.write_text(json.dumps(raw), encoding="utf-8")
    os.utime(reg_copy, None)

    r3 = cache.route(req)
    assert cache.misses == 2
    assert r3["registry_sha256"] != r1["registry_sha256"]

    # Event mode invalidates on epoch increment
    ev_cache = intel.StandingRouteCache(mode="event")
    ev_cache.route(req, event_epoch=1)
    ev_cache.route(req, event_epoch=1)
    assert ev_cache.hits == 1 and ev_cache.misses == 1
    ev_cache.route(req, event_epoch=2)
    assert ev_cache.misses == 2


def test_standing_route_cache_preserves_validation_errors_and_abstains_on_general_delegation(monkeypatch):
    from z0int import worker_routing as wr

    policy, providers = wr.configuration()
    policy["free_only"] = False
    monkeypatch.setattr(wr, "configuration", lambda: (policy, providers))
    monkeypatch.setattr(intel, "configuration", lambda: (policy, providers))

    cache = intel.StandingRouteCache(mode="event")
    with pytest.raises(ValueError):
        cache.route(_args(expected_parent_ms=float("nan")), event_epoch=1)
    with pytest.raises(ValueError):
        cache.route(_args(function="verification_needed", experimental=True, state="bad"), event_epoch=1)

    # Large general delegation (tokens > tiny AND ms > overhead) must abstain to live incumbent
    monkeypatch.setattr(intel, "ensure_credential", lambda: "test-only")
    monkeypatch.setattr(intel, "create_backend", lambda name: SimpleNamespace(health=lambda: SimpleNamespace(configured=True)))
    gen_req = _args(function="cheap_bounded_worker", expected_parent_tokens=10000, expected_parent_ms=99999, allow_remote=True)
    ref = intel.route(gen_req, intel.routing_snapshot(gen_req))
    out1 = cache.route(gen_req, event_epoch=1)
    out2 = cache.route(gen_req, event_epoch=1)
    assert out1 == ref and out2 == ref
    assert cache.hits == 0  # abstained both times rather than caching text-dependent general delegation
