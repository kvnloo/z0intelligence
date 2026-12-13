"""Offline CPU unit & HTTP integration tests for Loop 1 Known-State Shield (`functional_sr.shield`).

Pure stdlib + mocked ReflexBackend only: zero network, zero GPU, zero MLX/transformers imports, zero host state.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import threading
import types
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


# ---------------------------------------------------------------------------
# VoltronMlxBackend memory lifecycle (fake mlx.core + fake load; no MLX/transformers import)
# ---------------------------------------------------------------------------

class _Arr:
    def __init__(self, v):
        self.v = v

    def tolist(self):
        return list(self.v)

    def item(self):
        return self.v


class _FakeMx:
    int32 = "int32"
    cache_bytes = 0

    def __init__(self):
        self.clears = 0

    def clear_cache(self):
        self.clears += 1
        self.cache_bytes = 0

    def get_cache_memory(self):
        return self.cache_bytes

    @staticmethod
    def array(x, dtype=None):
        return _Arr(x)

    @staticmethod
    def take(lg, idx):
        return _Arr([0.0, 1.0, 2.0, 3.0, 4.0])

    @staticmethod
    def argmax(lg):
        return _Arr(4)

    @staticmethod
    def eval(*a):
        return None


class _Logits:
    def __getitem__(self, k):
        return _Arr([0.0])


class _FakeModel:
    def new_cache(self, n):
        return object()

    def __call__(self, x, cache):
        return _Logits()


class _Tok:
    def apply_chat_template(self, msgs, **kw):
        return "p"

    def encode(self, s, add_special_tokens=False):
        return [1, 2, 3]


class FakeLoadBackend(sh.VoltronMlxBackend):
    loads = 0

    def _load_locked(self):
        type(self).loads += 1
        self._tok, self._model = _Tok(), _FakeModel()
        self._sym_ids = [1, 2, 3, 4, 5]
        self._sym_set = set(self._sym_ids)
        self._loaded = True
        sh._release_memory()


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def fake_mx(monkeypatch):
    mx = _FakeMx()
    pkg = types.ModuleType("mlx")
    pkg.core = mx
    monkeypatch.setitem(sys.modules, "mlx", pkg)
    monkeypatch.setitem(sys.modules, "mlx.core", mx)
    FakeLoadBackend.loads = 0
    return mx


PK = sh.PartitionKey("known_state.resolve", "a" * 64, "public")
SLOTS = {"A": "a", "B": "b", "C": "c", "D": "d"}


def _backend(clock, **kw):
    return FakeLoadBackend("/nonexistent", llm_gate_path="/nonexistent/gate", clock=clock, **kw)


def test_cache_cleared_on_load_and_gc_collected(fake_mx, monkeypatch):
    collected = []
    monkeypatch.setattr(sh.gc, "collect", lambda *a: collected.append(1) or 0)
    be = _backend(FakeClock(), idle_unload_s=0)
    be.score("q", SLOTS, [], PK)
    assert fake_mx.clears == 1 and len(collected) == 1  # once, on load
    be.score("q", SLOTS, [], PK)
    assert fake_mx.clears == 1  # warm score under threshold: no extra clear


def test_cache_trimmed_after_score_over_threshold(fake_mx):
    be = _backend(FakeClock(), idle_unload_s=0, cache_trim_bytes=100)
    be.score("q", SLOTS, [], PK)
    base = fake_mx.clears
    fake_mx.cache_bytes = 500
    be.score("q", SLOTS, [], PK)
    assert fake_mx.clears == base + 1


def test_mlx_clear_cache_falls_back_to_metal(monkeypatch):
    calls = []

    class M:
        class metal:
            @staticmethod
            def clear_cache():
                calls.append(1)

    monkeypatch.setitem(sys.modules, "mlx.core", M)
    assert sh._mlx_clear_cache() is True and calls == [1]
    monkeypatch.delitem(sys.modules, "mlx.core")
    assert sh._mlx_clear_cache() is False


def test_idle_unload_releases_model_and_reloads_on_next_score(fake_mx):
    clk = FakeClock()
    be = _backend(clk, idle_unload_s=300.0)
    try:
        be.score("q", SLOTS, [], PK)
        assert be.telemetry() == {"backend_loaded": True, "idle_unload_s": 300.0, "unload_count": 0}
        clk.t += 299.0
        assert be.reap_once() is False and be._loaded
        clk.t += 2.0
        before = fake_mx.clears
        assert be.reap_once() is True
        assert be._model is None and be._tok is None and not be._loaded
        assert be.telemetry()["unload_count"] == 1 and fake_mx.clears == before + 1
        out = be.score("q", SLOTS, [], PK)  # transparent reload
        assert out.logits5 == (0.0, 1.0, 2.0, 3.0, 4.0)
        assert be._loaded and FakeLoadBackend.loads == 2
    finally:
        be.close()


def test_idle_unload_zero_disables_unload_and_reaper(fake_mx):
    clk = FakeClock()
    be = _backend(clk, idle_unload_s=0)
    be.score("q", SLOTS, [], PK)
    clk.t += 10**6
    assert be.reap_once() is False and be._loaded and be._unload_count == 0
    assert be._reaper is None


def test_reaper_thread_unloads_and_close_leaves_no_thread(fake_mx):
    import time as _t

    be = FakeLoadBackend("/nonexistent", llm_gate_path="/nonexistent/gate", idle_unload_s=0.2)
    be.score("q", SLOTS, [], PK)
    reaper = be._reaper
    assert reaper is not None and reaper.is_alive()
    deadline = _t.monotonic() + 5.0
    while be._loaded and _t.monotonic() < deadline:
        _t.sleep(0.02)
    assert not be._loaded and be._unload_count == 1
    be.score("q", SLOTS, [], PK)  # reload right after unload must still be covered by a reaper
    assert be._reaper is not None and be._reaper.is_alive()
    deadline = _t.monotonic() + 5.0
    while be._loaded and _t.monotonic() < deadline:
        _t.sleep(0.02)
    assert not be._loaded and be._unload_count == 2  # second idle unload fires
    be.close()
    be.close()  # idempotent
    assert not be._loaded
    assert not any(t.name == "shield-mlx-reaper" and t.is_alive() for t in threading.enumerate())


def test_concurrent_scores_and_reaps_never_see_unloaded_model(fake_mx):
    clk = FakeClock()
    be = _backend(clk, idle_unload_s=1.0)
    errors = []

    def scorer():
        try:
            for _ in range(50):
                be.score("q", SLOTS, [], PK)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def reaper():
        for _ in range(200):
            clk.t += 5.0
            be.reap_once()

    ts = [threading.Thread(target=scorer) for _ in range(4)] + [threading.Thread(target=reaper)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    be.close()
    assert errors == []
    assert be._unload_count >= 1


def test_config_idle_unload_env_parsing(tmp_path):
    assert Config.from_env({}).shield_idle_unload_s == 300.0
    assert Config.from_env({"FUNCTIONAL_SR_SHIELD_IDLE_UNLOAD_S": "42.5"}).shield_idle_unload_s == 42.5
    assert Config.from_env({"FUNCTIONAL_SR_SHIELD_IDLE_UNLOAD_S": "0"}).shield_idle_unload_s == 0.0
    assert Config.from_env({"FUNCTIONAL_SR_SHIELD_IDLE_UNLOAD_S": "-5"}).shield_idle_unload_s == 0.0
    assert Config.from_env({"FUNCTIONAL_SR_SHIELD_IDLE_UNLOAD_S": " "}).shield_idle_unload_s == 300.0


def test_shield_status_surfaces_backend_telemetry(fake_mx, tmp_path):
    be = _backend(FakeClock(), idle_unload_s=0)
    shield = sh.KnownStateShield(store=sh.ShieldStore(None), backend=be, idle_unload_s=0.0)
    st = shield.status()
    assert st["idle_unload_s"] == 0.0 and st["unload_count"] == 0 and st["backend_loaded"] is False
    be.score("q", SLOTS, [], PK)
    assert shield.status()["backend_loaded"] is True
    shield.close()
    assert shield.status()["backend_loaded"] is False
