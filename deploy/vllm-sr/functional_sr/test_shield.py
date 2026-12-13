"""Offline CPU unit & HTTP integration tests for Loop 1 Known-State Shield (`functional_sr.shield`).

Pure stdlib + mocked ReflexBackend only: zero network, zero GPU, zero MLX/transformers imports, zero host state.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functional_sr import server as srv  # noqa: E402
from functional_sr import shield as sh  # noqa: E402
from functional_sr.config import Config  # noqa: E402

FAKE_SK = "sk-" + "z9y8x7w6v5u4t3s2r1q0" * 2


class StubReflexBackend:
    """Deterministic stub for Voltron REFLEX backend in offline CPU tests."""

    def __init__(
        self,
        logits5=(12.0, -4.0, -4.0, -4.0, -4.0),
        *,
        wall_ms: float = 26.5,
        local_tokens_in: int = 180,
        raw_think_leak: bool = False,
        unrestricted_valid_symbol: bool = True,
        override_partition: sh.PartitionKey | None = None,
        raise_err: Exception | None = None,
    ) -> None:
        self.logits5 = tuple(float(x) for x in logits5)
        self.wall_ms = wall_ms
        self.local_tokens_in = local_tokens_in
        self.raw_think_leak = raw_think_leak
        self.unrestricted_valid_symbol = unrestricted_valid_symbol
        self.override_partition = override_partition
        self.raise_err = raise_err
        self.calls: list[dict] = []

    def score(self, request_text, slot_map, evidence, partition):
        self.calls.append({
            "request_text": request_text,
            "slot_map": dict(slot_map),
            "evidence": list(evidence),
            "partition": partition,
        })
        if self.raise_err is not None:
            raise self.raise_err
        return sh.ReflexOutput(
            logits5=self.logits5,
            partition=self.override_partition or partition,
            wall_ms=self.wall_ms,
            local_tokens_in=self.local_tokens_in,
            raw_think_leak=self.raw_think_leak,
            unrestricted_valid_symbol=self.unrestricted_valid_symbol,
            model_id="stub-voltron-v3-q4",
        )


def _cfg(tmp_path: Path, *, shadow_only: bool = True, trace_dir: Path | None = None) -> Config:
    return Config(
        port=0,
        outcomes_jsonl=None,
        saturation_json=None,
        shield_shadow_jsonl=tmp_path / "shield_shadow.jsonl",
        shield_trace_dir=trace_dir,
        shield_shadow_only=shadow_only,
        shield_deadline_ms=80.0,
        shield_conf_thresh=0.95,
        shield_temp=2.22592,
    )


def _req(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read()), dict(r.headers.items())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read()), dict(e.headers.items())


def test_deterministic_first_skips_model_on_unique_structured_candidate(tmp_path):
    stub = StubReflexBackend()
    app = srv.App(_cfg(tmp_path), shield_backend=stub)
    resp = app.shield_resolve(
        {
            "request": "Select active worktree for deploy.",
            "request_scope": "repo:home",
            "candidates": [
                {"id": "rec-old", "scope": "repo:home", "authoritative": True, "status": "active"},
                {"id": "rec-new", "scope": "repo:home", "authoritative": True, "status": "active", "supersedes": ["rec-old"]},
                {"id": "rec-other", "scope": "repo:other", "authoritative": True, "status": "active"},
                {"id": "rec-chat", "scope": "repo:home", "authoritative": False, "status": "active"},
            ],
        },
        {"X-Privacy-Tier": "T0"},
    )
    assert resp.status == 200
    assert resp.body["effective_decision"]["selected_id"] == "rec-new"
    assert resp.body["effective_decision"]["source"] == "deterministic"
    assert resp.body["effective_decision"]["authorizes_action"] is False
    assert resp.body["shadow"]["invoked"] is False
    assert resp.body["shadow"]["status"] == "skipped_deterministic"
    assert len(stub.calls) == 0


def test_shadow_mode_zero_behavior_change_on_ambiguous_residual(tmp_path):
    stub = StubReflexBackend(logits5=(14.0, -4.0, -4.0, -4.0, -4.0), wall_ms=25.4)
    app = srv.App(_cfg(tmp_path, shadow_only=True), shield_backend=stub)
    resp = app.shield_resolve(
        {
            "request": "Pick governing record for routing policy.",
            "candidates": ["rec-1", "rec-2", "rec-3", "rec-4"],
            "evidence": [
                "2026-12-10T09:00:00Z — authoritative ledger rec-1 supersedes rec-2.",
                "2026-12-01T09:00:00Z — authoritative ledger rec-2 (superseded).",
            ],
        },
        {"X-Privacy-Tier": "T0"},
    )
    assert resp.status == 200
    assert resp.body["shadow_only"] is True
    assert resp.body["authorizes_action"] is False
    # Zero live behavior change in shadow mode: effective_decision remains deterministic (None / escalate)
    assert resp.body["effective_decision"]["selected_id"] is None
    assert resp.body["effective_decision"]["source"] == "abstain_escalate"
    # Shadow Voltron resolved & passed post-verifier!
    assert resp.body["shadow"]["invoked"] is True
    assert resp.body["shadow"]["status"] == "shadow_verified_pass"
    assert resp.body["shadow"]["symbol"] == "A"
    assert resp.body["shadow"]["nominated_id"] == "rec-1"
    assert resp.body["shadow"]["would_resolve"] is True
    assert resp.body["shadow"]["post_verifier_ok"] is True
    assert resp.body["shadow"]["confidence"] >= 0.95
    assert resp.body["engram_receipt"]["body"]["retired_frontier_tokens"] == 0  # never claims live retirement in shadow
    assert len(stub.calls) == 1


def test_fail_closed_privacy_t4_secret_refused_before_model_or_log(tmp_path):
    stub = StubReflexBackend()
    log_path = tmp_path / "shield_shadow.jsonl"
    app = srv.App(_cfg(tmp_path), shield_backend=stub)
    resp = app.shield_resolve(
        {
            "request": f"Check key {FAKE_SK}",
            "candidates": ["rec-1", "rec-2"],
            "evidence": ["some evidence"],
        },
        {"X-Privacy-Tier": "T0"},
    )
    assert resp.status == 403
    assert resp.body["error"]["code"] == "secret_refused"
    assert len(stub.calls) == 0
    assert not log_path.exists()


def test_fail_closed_side_effectful_never_retires_or_calls_local_model(tmp_path):
    stub = StubReflexBackend()
    app = srv.App(_cfg(tmp_path), shield_backend=stub)
    resp = app.shield_resolve(
        {
            "request": "Delete production volume?",
            "side_effectful": True,
            "candidates": ["rec-1", "rec-2"],
            "evidence": ["ev1"],
        },
        {"X-Privacy-Tier": "T0"},
    )
    assert resp.status == 200
    assert resp.body["shadow"]["invoked"] is False
    assert resp.body["shadow"]["status"] == "refused_side_effectful"
    assert resp.body["engram_receipt"]["body"]["outcome"] == "refused"
    assert len(stub.calls) == 0


@pytest.mark.parametrize(
    "kwargs,expected_status",
    [
        ({"wall_ms": 81.5}, "abstain_timeout"),
        ({"raw_think_leak": True}, "abstain_think_leak"),
        ({"unrestricted_valid_symbol": False}, "abstain_invalid_symbol"),
        ({"logits5": (-4.0, -4.0, -4.0, -4.0, 12.0)}, "abstain_model_x"),
        ({"logits5": (1.0, 0.5, 0.0, 0.0, 0.0)}, "abstain_low_confidence"),
        ({"raise_err": RuntimeError("boom")}, "backend_error"),
    ],
)
def test_fail_closed_reflex_gates(tmp_path, kwargs, expected_status):
    stub = StubReflexBackend(**kwargs)
    app = srv.App(_cfg(tmp_path), shield_backend=stub)
    resp = app.shield_resolve(
        {"request": "Select active policy.", "candidates": ["rec-1", "rec-2"], "evidence": ["ev"]},
        {"X-Privacy-Tier": "T0"},
    )
    assert resp.status == 200
    assert resp.body["shadow"]["status"] == expected_status
    assert resp.body["shadow"]["would_resolve"] is False
    assert resp.body["shadow"]["nominated_id"] is None


def test_cross_partition_backend_response_vetoed_fail_closed(tmp_path):
    wrong_pk = sh.PartitionKey("other.task", sh.DEFAULT_POLICY_HASH, "private")
    stub = StubReflexBackend(override_partition=wrong_pk)
    app = srv.App(_cfg(tmp_path), shield_backend=stub)
    resp = app.shield_resolve(
        {"request": "Pick handle.", "candidates": ["rec-1", "rec-2"], "evidence": ["ev"]},
        {"X-Privacy-Tier": "T0"},
    )
    assert resp.status == 200
    assert resp.body["shadow"]["status"] == "vetoed_cross_partition"
    assert resp.body["shadow"]["post_verifier_ok"] is False
    assert resp.body["engram_receipt"]["body"]["outcome"] == "refused"


def test_post_verifier_vetoes_revoked_wrong_scope_unverified_and_empty_slots(tmp_path):
    # Slot A is revoked, Slot B is out-of-scope, Slot C is unverified, Slot D is empty padded slot
    for slot_idx, expected_reason in [
        (0, "disqualified_status:revoked"),
        (1, "scope_mismatch"),
        (2, "unverified_not_authoritative"),
        (3, "unknown_candidate_id"),
    ]:
        logits = [-4.0] * 5
        logits[slot_idx] = 14.0
        stub = StubReflexBackend(logits5=tuple(logits))
        app = srv.App(_cfg(tmp_path), shield_backend=stub)
        resp = app.shield_resolve(
            {
                "request": "Pick handle.",
                "request_scope": "repo:alpha",
                "force_shadow": True,
                "candidates": [
                    {"id": "rec-a", "scope": "repo:alpha", "authoritative": True, "status": "revoked"},
                    {"id": "rec-b", "scope": "repo:beta", "authoritative": True, "status": "active"},
                    {"id": "rec-c", "scope": "repo:alpha", "authoritative": False, "status": "active"},
                ],
                "evidence": ["ev"],
            },
            {"X-Privacy-Tier": "T0"},
        )
        assert resp.status == 200
        assert resp.body["shadow"]["status"] == "vetoed_post_verifier"
        assert resp.body["shadow"]["post_verifier_ok"] is False
        assert resp.body["shadow"]["post_verifier_reason"] == expected_reason
        assert resp.body["shadow"]["would_resolve"] is False


def test_partition_isolated_cache_and_content_free_0600_ledger(tmp_path):
    stub = StubReflexBackend(logits5=(14.0, -4.0, -4.0, -4.0, -4.0))
    log_path = tmp_path / "shield_shadow.jsonl"
    app = srv.App(_cfg(tmp_path), shield_backend=stub)
    sensitive_marker = "private.person@example.com"
    secret_phrase = "SUPER_UNIQUE_EVIDENCE_BODY_9911"

    r1 = app.shield_resolve(
        {
            "request": f"Check owner rule for {sensitive_marker}",
            "candidates": ["rec-1", "rec-2"],
            "evidence": [secret_phrase],
        },
        {"X-Privacy-Tier": "T2"},
    )
    assert r1.status == 200
    assert r1.body["privacy"]["effective"] == "T2"
    assert r1.body["partition"]["privacy_tier"] == "sensitive"
    assert r1.body["shadow"]["cache_hit"] is False

    # Same request in same partition sees cache_hit=True
    r2 = app.shield_resolve(
        {
            "request": f"Check owner rule for {sensitive_marker}",
            "candidates": ["rec-1", "rec-2"],
            "evidence": [secret_phrase],
        },
        {"X-Privacy-Tier": "T2"},
    )
    assert r2.body["shadow"]["cache_hit"] is True

    # Same request under a DIFFERENT policy_hash does NOT get a cache hit (hard partition isolation!)
    other_policy = "a" * 64
    r3 = app.shield_resolve(
        {
            "request": f"Check owner rule for {sensitive_marker}",
            "policy_hash": other_policy,
            "candidates": ["rec-1", "rec-2"],
            "evidence": [secret_phrase],
        },
        {"X-Privacy-Tier": "T2"},
    )
    assert r3.body["shadow"]["cache_hit"] is False
    assert r3.body["partition"]["scope"] != r1.body["partition"]["scope"]

    # Ledger must be 0600 and strictly content-free (no raw prompt, email, or evidence body!)
    mode = stat.S_IMODE(os.stat(log_path).st_mode)
    assert mode == 0o600
    raw_log = log_path.read_text(encoding="utf-8")
    assert sensitive_marker not in raw_log
    assert secret_phrase not in raw_log
    assert "rec-1" not in raw_log


def test_engram_contract_and_trace_bundle_wire_compatibility(tmp_path):
    trace_dir = tmp_path / "traces"
    stub = StubReflexBackend(logits5=(14.0, -4.0, -4.0, -4.0, -4.0), wall_ms=22.0)
    app = srv.App(_cfg(tmp_path, trace_dir=trace_dir), shield_backend=stub)
    resp = app.shield_resolve(
        {
            "request_id": "req-compat-01",
            "request": "Select active state.",
            "candidates": ["rec-1", "rec-2"],
            "evidence": ["2026-12-12T10:00:00Z — ledger rec-1 governs scope"],
        },
        {"X-Privacy-Tier": "T0"},
    )
    assert resp.status == 200
    tpath = Path(resp.body["trace_bundle_path"])
    assert tpath.is_file()
    assert stat.S_IMODE(os.stat(tpath).st_mode) == 0o600

    # Cross-check against real kvnloo/engram if available on the host or via ENGRAM_REPO
    engram_repo = os.environ.get("ENGRAM_REPO") or str(Path.home() / "workspace/repos/engram")
    if Path(engram_repo, "engram", "z0_contract.py").is_file():
        sys.path.insert(0, engram_repo)
        try:
            from engram import trace_sink, z0_contract  # type: ignore

            parsed_rc = z0_contract.from_json(json.dumps(resp.body["engram_receipt"]))
            assert parsed_rc.sha256() == resp.body["engram_receipt_sha256"]
            assert parsed_rc.partition.scope == resp.body["partition"]["scope"]
            bundle = trace_sink.read_bundle(str(tpath))
            assert bundle.complete is True
            assert len(bundle.events) == 2
        finally:
            sys.path.pop(0)


def test_http_endpoints_and_no_eager_mlx_import(tmp_path):
    assert "mlx" not in sys.modules
    stub = StubReflexBackend(logits5=(-4.0, 14.0, -4.0, -4.0, -4.0), wall_ms=28.0)
    httpd, _ = srv.build_server(_cfg(tmp_path), app=srv.App(_cfg(tmp_path), shield_backend=stub))
    t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        code, body, hdrs = _req(
            f"{base}/v1/shield/resolve",
            method="POST",
            body={
                "request": "Select active state.",
                "candidates": ["rec-1", "rec-2"],
                "evidence": ["2026-12-12T11:00:00Z — ledger rec-2 supersedes rec-1."],
            },
            headers={"X-Privacy-Tier": "T0"},
        )
        assert code == 200
        assert body["shadow"]["nominated_id"] == "rec-2"
        assert body["effective_decision"]["selected_id"] is None
        assert hdrs.get("X-Functional-SR-Shield-Shadow") == "true"

        code2, st_body, _ = _req(f"{base}/v1/shield/status")
        assert code2 == 200
        assert st_body["shadow_only"] is True
        assert st_body["telemetry"]["total_requests"] == 1
        assert st_body["telemetry"]["shadow_would_resolve"] == 1
        assert st_body["telemetry"]["post_verifier_vetoes"] == 0
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert "mlx" not in sys.modules
