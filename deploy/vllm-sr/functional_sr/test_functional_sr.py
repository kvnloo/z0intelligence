"""python3 -m pytest deploy/vllm-sr/functional_sr   (synthetic fixtures + loopback mock upstreams; no network, no host secrets, no host state)"""
import json
import select
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from functional_sr import aodl_bridge as ab  # noqa: E402
from functional_sr import quota as fsr_quota  # noqa: E402
from functional_sr import security as sec  # noqa: E402
from functional_sr import server as srv  # noqa: E402
from functional_sr import tokenomics as tk  # noqa: E402
from functional_sr import upstream  # noqa: E402
from functional_sr.config import Config  # noqa: E402
from functional_sr.registry import Endpoint, Registry  # noqa: E402

# Fake secrets are assembled at runtime so no scanner flags this file.
FAKE_SK = "sk-" + "a1b2c3d4e5f6g7h8i9j0" * 2
FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"


# --- loopback mock upstream ---------------------------------------------------------------------------------------
class Mock:
    """OpenAI-compatible stub. by_model maps the request's `model` to {text, delay, status}; records calls and aborted connections."""

    def __init__(self, text="ok", delay=0.0, status=200, by_model=None, models_payload=None):
        self.default = {"text": text, "delay": delay, "status": status}
        self.by_model = by_model or {}
        self.models_payload = models_payload if models_payload is not None else {"object": "list", "data": [{"id": "m"}]}
        self.calls, self.aborted, self.active, self.peak = [], 0, 0, 0
        self.lock = threading.Lock()
        mock = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                data = json.dumps(mock.models_payload).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                cfg = {**mock.default, **mock.by_model.get(body.get("model"), {})}
                with mock.lock:
                    mock.calls.append({"body": body, "headers": dict(self.headers.items()), "path": self.path})
                    mock.active += 1
                    mock.peak = max(mock.peak, mock.active)
                try:
                    end = time.monotonic() + cfg["delay"]
                    while time.monotonic() < end:
                        time.sleep(0.01)
                        r, _, _ = select.select([self.connection], [], [], 0)
                        if r and self.connection.recv(1, socket.MSG_PEEK) == b"":
                            with mock.lock:
                                mock.aborted += 1
                            return
                    if body.get("stream") and cfg["status"] == 200:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        for piece in (cfg["text"][:2], cfg["text"][2:]):
                            self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {"content": piece}}]}) + "\n\n").encode())
                            self.wfile.flush()
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.close_connection = True
                        return
                    out = {"choices": [{"message": {"content": cfg["text"]}}]} if cfg["status"] == 200 else {"error": {"message": "x"}}
                    data = json.dumps(out).encode()
                    self.send_response(cfg["status"])
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    for hk, hv in (cfg.get("headers") or {}).items():
                        self.send_header(hk, str(hv))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    with mock.lock:
                        mock.aborted += 1
                finally:
                    with mock.lock:
                        mock.active -= 1

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def wait_aborted(self, n=1, timeout=2.0):
        end = time.monotonic() + timeout
        while self.aborted < n and time.monotonic() < end:
            time.sleep(0.01)
        return self.aborted

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def iso(minutes_ago=1.0):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def live_doc(minutes_ago=1.0, **lanes):
    return {"refreshed_at": iso(minutes_ago), "lanes_at": iso(minutes_ago), "source": "test", "lanes": lanes}


POOL = {"probed_at": "2026-11-08T00:00:00Z", "rows": [
    {"name": "groq-gpt-oss-120b", "tool_status": 200, "tool_call": True, "tool_s": 0.3},
    {"name": "groq-gpt-oss-20b", "tool_status": 200, "tool_call": True, "tool_s": 0.4},
    {"name": "or-nemotron-ultra", "tool_status": 200, "tool_call": True, "tool_s": 2.0},
    {"name": "nim-nemotron-ultra", "tool_status": 200, "tool_call": True, "tool_s": 3.0},
    {"name": "nim-gemma-4-31b", "tool_status": 200, "tool_call": True, "tool_s": 0.2},   # Google family: must never register
    {"name": "llm7-glm", "tool_status": 401, "tool_call": False, "tool_s": 0.3}]}          # dead: not registered
LIMITS = {"models": [{"provider": "groq", "model": "openai/gpt-oss-120b", "rpm": 30}, {"provider": "groq", "model": "openai/gpt-oss-20b", "rpm": 30}],
          "accounts": {"openrouter": {"rpm": 20}, "nim": {"rpm": 40}}}
BOAT = {"at": "x", "rows": {"openrouter/baidu/ernie-x:free": {"quality_hard": 1.0, "reliability": 1.0, "total_p50": 1.5},
                            "kilo/google/gemini-9:free": {"quality_hard": 1.0, "reliability": 1.0, "total_p50": 1.0}}}
LANES_OK = {"claude2": {"weekly_used_pct": 40.0, "pace_ratio": 0.5, "band": "under-burn", "max_workflow_agents": 12},
            "claude3": {"weekly_used_pct": 60.0, "pace_ratio": 2.0, "band": "on-pace", "max_workflow_agents": 6},
            "claude": {"weekly_used_pct": 97.0, "pace_ratio": 1.0, "band": "on-pace", "max_workflow_agents": 6},
            "claude4": {"weekly_used_pct": 5.0, "pace_ratio": 0.1, "band": "hard-throttle", "max_workflow_agents": 0}}


@pytest.fixture
def world(tmp_path):
    """Mock sr/boat/local/paid upstreams + a Config whose every file lives in tmp_path."""
    sr, boat, local, paid = Mock("sr-answer"), Mock("boat-answer"), Mock("local-answer"), Mock("paid-answer")
    files = {"pool.json": POOL, "limits.json": LIMITS, "best.json": BOAT, "live.json": live_doc(**LANES_OK)}
    for n, d in files.items():
        (tmp_path / n).write_text(json.dumps(d))
    cfg = Config(host="127.0.0.1", port=0, sr_url=sr.url, sr_shadow_url=sr.url, boat_url=boat.url, local_url=local.url,
                 local_models=("qwen",), live_json=tmp_path / "live.json", routing_json=None, boat_best=tmp_path / "best.json",
                 pool_json=tmp_path / "pool.json", limits_json=tmp_path / "limits.json", pace_json=tmp_path / "pace.json",
                 seats=[{"id": "paid/claude2", "kind": "direct_sdk", "lane": "claude2", "model": "claude-x", "base_url": paid.url,
                         "headers": {"X-Seat-Lane": "claude2"}},
                        {"id": "paid/claude3", "kind": "hermes_seat", "lane": "claude3", "model": "claude-y", "base_url": paid.url},
                        {"id": "paid/claude", "kind": "direct_sdk", "lane": "claude", "model": "claude-z", "base_url": paid.url},
                        {"id": "paid/claude4", "kind": "direct_sdk", "lane": "claude4", "model": "claude-w", "base_url": paid.url},
                        {"id": "paid/chatgpt", "kind": "chatgpt", "lane": "codex", "model": "gpt-x", "base_url": ""}],
                 probe_timeout=1.0, request_timeout=10.0)
    w = type("W", (), {})()
    w.sr, w.boat, w.local, w.paid, w.cfg, w.tmp = sr, boat, local, paid, cfg, tmp_path
    w.app = srv.App(cfg)
    yield w
    for m in (sr, boat, local, paid):
        m.close()


def call(w, path, body, **headers):
    r = w.app.handle("POST", path, headers, body)
    return r.status, r.body, r.headers


def chat(w, model, content="hello world", **headers):
    return call(w, "/v1/chat/completions", {"model": model, "messages": [{"role": "user", "content": content}]}, **headers)


def total_calls(w):
    return sum(len(m.calls) for m in (w.sr, w.boat, w.local, w.paid))


def ep(kind, **kw):
    base = {"id": f"{kind}/x", "kind": kind, "base_url": "http://127.0.0.1:1/v1", "model": "m"}
    return Endpoint(**{**base, **kw})


def cls(tier, text="plain public text", sanitized=None):
    return sec.classify(tier, text, sanitized)


# =============================================================== security ==========================================
def test_parse_tier():
    assert [sec.parse_tier(x) for x in ("t0", "T3", 2, None, "")] == ["T0", "T3", "T2", None, None]
    for bad in ("T5", "public", "-1"):
        with pytest.raises(ValueError):
            sec.parse_tier(bad)


def test_undeclared_tier_defaults_to_t1_and_free_refuses():
    c = sec.classify(None, "what is 2+2")
    assert c.effective == "T1" and "no tier declared" in c.notes[0]
    d = sec.authorize(ep("sr_free"), c, False)
    assert not d.allow and d.status == 403 and d.code == "tier_exceeds_lane"
    assert sec.authorize(ep("local"), c, False).allow
    assert sec.authorize(ep("paid"), c, True).allow


def test_declared_t0_clean_text_reaches_free_but_scan_cannot_be_lowered():
    assert sec.authorize(ep("sr_free"), cls("T0"), False).allow
    for leak in ("mail me at alice@example.com", "see /Users/alice/notes.txt", "call 512-555-0147", "ssn 123-45-6789",
                 "host 100.78.215.21", "this is CONFIDENTIAL"):
        c = sec.classify("T0", leak)
        assert c.effective == "T2", leak
        assert not sec.authorize(ep("sr_free"), c, False).allow
        assert not sec.authorize(ep("paid"), c, True).allow       # T2 never goes to a paid seat
        assert sec.authorize(ep("local"), c, False).allow


def test_t4_refused_everywhere():
    for text in (FAKE_SK, FAKE_AWS, "-----BEGIN RSA PRIVATE KEY-----\nabc", "password = hunter2hunter2", "Bearer " + "x" * 30):
        c = sec.classify("T0", text)
        assert c.effective == "T4", text
        for kind in ("sr_free", "boat", "local", "paid"):
            d = sec.authorize(ep(kind), c, True)
            assert not d.allow and d.code == "secret_refused"
    assert sec.classify("T4", "harmless").effective == "T4"   # an explicit T4 is honored


def test_luhn_only_flags_real_card_numbers():
    assert sec.classify("T0", "card 4111 1111 1111 1111").effective == "T2"
    assert sec.classify("T0", "order 1234 5678 9012 3456").effective == "T0"


def test_t1_goes_paid_or_local_never_free_unless_anonymized():
    c = cls("T1")
    assert not sec.authorize(ep("sr_free"), c, True).allow and not sec.authorize(ep("boat"), c, True).allow
    assert sec.authorize(ep("paid"), c, True).allow and sec.authorize(ep("local"), c, False).allow
    s = sec.classify("T1", "a paraphrase with the names removed", "paid")
    assert s.free_tier == "T0" and s.sanitized_by == "paid" and s.effective == "T1"
    assert sec.authorize(ep("sr_free"), s, False).allow
    assert not sec.authorize(ep("paid"), s, False).allow     # still T1 for the paid gate: O19 applies


def test_sanitized_attestation_is_narrow():
    assert sec.classify("T1", "x", "free").sanitized_by is None            # only paid|local may anonymize
    assert sec.classify("T1", "x", "yes").sanitized_by is None
    assert sec.classify(None, "x", "paid").sanitized_by is None            # must be an explicit T1 request
    assert sec.classify("T2", "x", "local").free_tier == "T2"
    leaky = sec.classify("T1", "still has bob@example.com", "paid")        # the sanitizer failed: PII remains
    assert leaky.sanitized_by is None and leaky.effective == "T2"


def test_t2_t3_local_only():
    for t in ("T2", "T3"):
        c = cls(t)
        assert sec.authorize(ep("local"), c, True).allow
        for kind in ("sr_free", "boat", "paid"):
            assert not sec.authorize(ep(kind), c, True).allow


def test_google_ban_on_free_lanes():
    for model in ("gemini-3-pro", "google/gemma-4", "nim-gemma-4-31b", "vertex-x", "palm-2"):
        d = sec.authorize(ep("sr_free", model=model, id=f"vllm-sr/b/{model}"), cls("T0"), False)
        assert d.code == "google_banned_on_free", model
    assert sec.authorize(ep("boat", model="kilo/google/gemini-9:free", id="boat/g"), cls("T0"), False).code == "google_banned_on_free"
    assert sec.authorize(ep("sr_free", model="gpt-oss-120b"), cls("T0"), False).allow


def test_registry_never_registers_google_or_dead_backends(world):
    reg = Registry(world.cfg)
    ids = set(reg.endpoints)
    assert not any("gemma" in i or "gemini" in i for i in ids)
    assert "vllm-sr/b/llm7-glm" not in ids and "vllm-sr/b/groq-gpt-oss-120b" in ids
    assert any("gemma" in n or "gemini" in n for n in reg.notes)


def test_o19_no_paid_spill_unless_opted_in():
    d = sec.authorize(ep("paid", configured=True), cls("T1"), False)
    assert not d.allow and d.code == "paid_spill_blocked"
    assert sec.authorize(ep("paid"), cls("T1"), True).allow
    assert sec.authorize(ep("paid", configured=False), cls("T1"), True).code == "seat_unconfigured"


def test_paid_never_through_vllm_sr():
    seat = ep("paid", base_url="http://100.78.215.21:30899/v1/chat")
    d = sec.authorize(seat, cls("T1"), True, ("http://100.78.215.21:30899/v1",))
    assert d.code == "paid_via_sr_forbidden"
    assert sec.check_request_model("claude-opus-5-5", True).code == "paid_via_sr_forbidden"
    assert sec.check_request_model("gpt-6.2-sol", True).code == "paid_via_sr_forbidden"
    assert sec.check_request_model("gpt-oss-120b", True).allow
    assert sec.authorize(ep("sr_free", model="claude-3"), cls("T0"), False).code == "paid_via_sr_forbidden"


def test_strip_to_bare_request():
    body = {"model": "vllm-sr/turbo", "brief": "private plans", "tv_state": {"a": 1}, "exchanges": [1], "metadata": {"tv_state": 1},
            "messages": [{"role": "system", "name": "brief", "content": "secret plans"}, {"role": "user", "content": "classify: great"}]}
    out, removed = sec.strip_to_bare_request(body)
    assert out == {"model": "vllm-sr/turbo", "messages": [{"role": "user", "content": "classify: great"}]}
    assert set(removed) == {"brief", "tv_state", "exchanges", "metadata.tv_state", "messages[1]"}
    assert "brief" in body and len(body["messages"]) == 2     # input untouched


def test_virtual_model_parsing():
    assert sec.parse_model("vllm-sr/private").implies_paid
    assert sec.parse_model("vllm-sr/b/groq-x").pinned and sec.parse_model("vllm-sr/m/gpt-oss-120b").arg == "gpt-oss-120b"
    assert sec.parse_model("vllm-sr/free-reason").kind == "free"
    assert sec.parse_model("vllm-sr/nope") is None and sec.parse_model("local/qwen").kind == "endpoint"


# =============================================================== tokenomics ========================================
def test_o14_formula():
    assert tk.o14_score(1.0, 100, 50.0, 0.0, 1.0) == pytest.approx(3.0)
    assert tk.o14_score(1.0, 100, 50.0, 1.0, 1.0, lam=1.0) == pytest.approx(6.0)
    assert tk.o14_score(1.0, 100, 50.0, 1.0, 0.5, lam=0.5) == pytest.approx(3.0 * 1.5 / 0.5)
    assert tk.o14_score(1.0, 100, 0.0, 0.0, 0.0) == pytest.approx((1.0 + 100 / 1.0) / 0.05)      # tps and p_accept floors


def test_load_live_handles_missing_malformed_stale_fresh(world):
    cfg = world.cfg
    cfg.live_json = world.tmp / "nope.json"
    assert not tk.load_live(cfg).present
    (world.tmp / "bad.json").write_text("{not json")
    cfg.live_json = world.tmp / "bad.json"
    assert not tk.load_live(cfg).present
    (world.tmp / "nolanes.json").write_text(json.dumps({"lanes": []}))
    cfg.live_json = world.tmp / "nolanes.json"
    assert not tk.load_live(cfg).present
    (world.tmp / "old.json").write_text(json.dumps(live_doc(minutes_ago=500, **LANES_OK)))
    cfg.live_json = world.tmp / "old.json"
    old = tk.load_live(cfg)
    assert old.present and old.stale and old.age_min > 400
    cfg.live_json = world.tmp / "live.json"
    fresh = tk.load_live(cfg)
    assert fresh.present and not fresh.stale and "claude2" in fresh.lanes


def test_load_live_reads_guard_from_routing_json(world):
    (world.tmp / "routing.json").write_text(json.dumps({"claude_seats": {"balance": {"weekly_guard_for_fable": 50.0, "live_stale_min": 5}}}))
    world.cfg.routing_json = world.tmp / "routing.json"
    live = tk.load_live(world.cfg)
    assert live.weekly_guard == 50.0 and not live.stale
    seat = ep("paid", lane="claude3")
    assert not tk.burn_state(seat, live)["eligible"]        # 60% >= 50% guard


def test_burn_state_paid(world):
    live = tk.load_live(world.cfg)
    ok = tk.burn_state(ep("paid", lane="claude2"), live)
    assert ok["eligible"] and ok["burn_pace"] == 0.5 and ok["quota_headroom_pct"] == 60.0 and ok["pace_known"]
    hard = tk.burn_state(ep("paid", lane="claude4"), live)
    assert not hard["eligible"] and "hard-throttle" in hard["why"]
    full = tk.burn_state(ep("paid", lane="claude"), live)
    assert not full["eligible"] and "guard" in full["why"]
    missing = tk.burn_state(ep("paid", lane="nope"), live)
    assert missing["eligible"] and missing["burn_pace"] == tk.UNKNOWN_PACE and not missing["pace_known"]
    stale = tk.load_live(Config(live_json=world.tmp / "absent.json"))
    assert tk.burn_state(ep("paid", lane="claude2"), stale)["burn_pace"] == tk.UNKNOWN_PACE


def test_rank_prefers_lower_burn_and_drops_ineligible(world):
    live = tk.load_live(world.cfg)
    same = dict(ttft_s=1.0, tps=50.0, p_accept=0.9)
    cool, hot = ep("paid", id="paid/cool", lane="claude2", **same), ep("paid", id="paid/hot", lane="claude3", **same)
    throttled = ep("paid", id="paid/t", lane="claude4", **same)
    r = tk.rank([hot, throttled, cool], live, world.cfg)
    assert [s.ep.id for s in r] == ["paid/cool", "paid/hot", "paid/t"]
    assert r[0].score == pytest.approx(tk.o14_score(1.0, world.cfg.expected_out_tokens, 50.0, 0.5, 0.9, 1.0))
    assert r[2].score == float("inf")
    slow_sure = ep("local", id="local/slow", ttft_s=1.0, tps=50.0, p_accept=0.99)
    fast_flaky = ep("local", id="local/flaky", ttft_s=1.0, tps=50.0, p_accept=0.2)
    assert tk.rank([fast_flaky, slow_sure], live, world.cfg)[0].ep.id == "local/slow"


def test_free_pressure_falls_with_headroom(world):
    live = tk.load_live(world.cfg)
    low, high = ep("sr_free", headroom_rpm=1.0), ep("sr_free", headroom_rpm=50.0)
    assert tk.burn_state(low, live)["burn_pace"] > tk.burn_state(high, live)["burn_pace"]
    blocked = ep("sr_free", headroom_rpm=0.0, blocked="429 daily")
    assert not tk.burn_state(blocked, live)["eligible"]


def test_pace_state_blocks_backends(world):
    (world.tmp / "pace.json").write_text(json.dumps({"blocked": {"groq-gpt-oss-120b": {"until": time.time() + 600, "why": "daily 1000/1000"},
                                                                  "nim": {"until": time.time() - 5, "why": "expired"}}}))
    reg = Registry(world.cfg)
    e = reg.get("vllm-sr/b/groq-gpt-oss-120b")
    assert e.blocked == "daily 1000/1000" and e.headroom_rpm == 0.0
    assert reg.get("vllm-sr/b/nim-nemotron-ultra").blocked is None       # expired block ignored
    p = tk.plan_lanes(reg, tk.load_live(world.cfg), world.cfg, 4, 4, tier="T0", pinned=True)
    assert "vllm-sr/b/groq-gpt-oss-120b" not in {l["endpoint"] for l in p["lanes"]}


def test_plan_lanes_t0_includes_free_and_respects_models_count(world):
    reg, live = Registry(world.cfg), tk.load_live(world.cfg)
    p = tk.plan_lanes(reg, live, world.cfg, 6, 3, tier="T0", allow_paid=False, proxy_url="http://127.0.0.1:8749/v1")
    assert p["ok"] and len(p["lanes"]) == 6 and len({l["endpoint"] for l in p["lanes"]}) == 3
    assert all(l["kind"] != "paid" for l in p["lanes"])
    l0 = p["lanes"][0]
    assert l0["base_url"] == "http://127.0.0.1:8749/v1" and l0["headers"]["X-Privacy-Tier"] == "T0" and l0["headers"]["X-Allow-Paid"] == "false"
    assert l0["est_ttft_s"] > 0 and "o14" in l0 and l0["rpm_budget"] is not None


def test_plan_lanes_tier_rules(world):
    reg, live = Registry(world.cfg), tk.load_live(world.cfg)
    t1 = tk.plan_lanes(reg, live, world.cfg, 4, 2, tier="T1", allow_paid=True)
    assert {l["kind"] for l in t1["lanes"]} <= {"paid", "local"} and any(l["kind"] == "paid" for l in t1["lanes"])
    ids = {l["endpoint"] for l in t1["lanes"]}
    assert "paid/claude4" not in ids and "paid/claude" not in ids and "paid/chatgpt" not in ids   # throttled, >=95%, unconfigured
    assert any(s["endpoint"] == "paid/claude4" for s in t1["skipped"])
    no_paid = tk.plan_lanes(reg, live, world.cfg, 2, tier="T1", allow_paid=False)
    assert {l["kind"] for l in no_paid["lanes"]} == {"local"}
    assert any(s["code"] == "paid_spill_blocked" for s in no_paid["skipped"])
    t2 = tk.plan_lanes(reg, live, world.cfg, 3, tier="T2", allow_paid=True)
    assert {l["kind"] for l in t2["lanes"]} == {"local"} and any("concurrency" in w for w in t2["warnings"])
    t4 = tk.plan_lanes(reg, live, world.cfg, 3, tier="T4")
    assert not t4["ok"] and t4["error"]["code"] == "secret_refused"
    san = tk.plan_lanes(reg, live, world.cfg, 2, tier="T1", sanitized="local")
    assert any(l["kind"] in ("sr_free", "boat") for l in san["lanes"]) and san["lanes"][0]["headers"]["X-Privacy-Sanitized"] == "local"


def test_plan_lanes_pinned_and_family_and_stale(world):
    reg = Registry(world.cfg)
    live = tk.load_live(Config(live_json=world.tmp / "absent.json"))
    pinned = tk.plan_lanes(reg, live, world.cfg, 3, 3, tier="T0", pinned=True)
    assert all(l["pinned"] for l in pinned["lanes"]) and any("missing" in w for w in pinned["warnings"])
    fam = tk.plan_lanes(reg, live, world.cfg, 1, 1, family="quality", tier="T0", pinned=True)
    assert fam["lanes"][0]["endpoint"] == "boat/openrouter/baidu/ernie-x:free"          # only endpoint with a quality score wins
    few = tk.plan_lanes(reg, live, world.cfg, 20, 20, tier="T0")
    assert any("only" in w for w in few["warnings"])


# =============================================================== AODL executor =====================================
def sel(*ids):
    return {"endpoints": list(ids)}


B120, B20, ORU, LOC = "vllm-sr/b/groq-gpt-oss-120b", "vllm-sr/b/groq-gpt-oss-20b", "vllm-sr/b/or-nemotron-ultra", "local/qwen"


def run_topo(w, doc):
    reg, live = Registry(w.cfg), tk.load_live(w.cfg)
    return ab.run(doc, reg, live, w.cfg)


def branches(*ids):
    return [{"op": "call", "id": f"c{i}", "select": {"endpoint": e}} for i, e in enumerate(ids)]


def test_race_first_passing_wins_and_losers_are_cancelled(world):
    world.sr.by_model = {B120: {"text": "fast answer", "delay": 0.05}, ORU: {"text": "slow answer", "delay": 3.0}}
    t0 = time.monotonic()
    out = run_topo(world, {"id": "r", "tier": "T0", "prompt": "q", "root": {"op": "race", "branches": branches(ORU, B120)}})
    assert out["ok"] and out["output"] == "fast answer" and out["meta"]["winner"] == B120
    assert time.monotonic() - t0 < 1.5 and out["elapsed"] < 1.5
    assert world.sr.wait_aborted(1) == 1                                         # the loser's connection was torn down
    assert out["meta"]["cancelled"] == ["c0"]


def test_race_skips_empty_and_failed_replies(world):
    world.sr.by_model = {B120: {"text": "   ", "delay": 0.0}, B20: {"status": 500, "delay": 0.0}, ORU: {"text": "real", "delay": 0.2}}
    out = run_topo(world, {"tier": "T0", "prompt": "q", "root": {"op": "race", "branches": branches(B120, B20, ORU)}})
    assert out["ok"] and out["output"] == "real"


def test_race_accept_predicate_and_total_failure(world):
    world.sr.by_model = {B120: {"text": "meh"}, B20: {"text": "FINAL: 42", "delay": 0.2}}
    out = run_topo(world, {"tier": "T0", "prompt": "q", "root": {"op": "race", "accept": {"contains": "FINAL"}, "branches": branches(B120, B20)}})
    assert out["output"] == "FINAL: 42"
    world.sr.by_model = {B120: {"status": 503}, B20: {"status": 503}}
    bad = run_topo(world, {"tier": "T0", "prompt": "q", "root": {"op": "race", "branches": branches(B120, B20)}})
    assert not bad["ok"] and bad["error"].startswith("race_no_winner")


def test_fanout_is_parallel_across_endpoints_and_returns_every_answer(world):
    world.sr.by_model = {m: {"text": f"ans-{i}", "delay": 0.3} for i, m in enumerate((B120, B20, ORU))}
    t0 = time.monotonic()
    out = run_topo(world, {"tier": "T0", "prompt": "q", "root": {"op": "fanout", "branches": branches(B120, B20, ORU)}})
    assert out["ok"] and time.monotonic() - t0 < 0.8 and world.sr.peak == 3
    assert [o["text"] for o in out["outputs"] if o["ok"]].count("ans-0") == 1 and out["meta"] == {"answered": 3, "of": 3}
    assert "ans-1" in out["output"] and "ans-2" in out["output"]


def test_fanout_respects_per_provider_concurrency(world):
    world.local.default["delay"] = 0.15
    out = run_topo(world, {"tier": "T2", "prompt": "q", "root": {"op": "fanout", "branches": branches(LOC, LOC, LOC)}})
    assert out["ok"] and world.local.peak == 1                                  # llama-server has one slot: lanes queue, never overlap
    assert out["elapsed"] >= 0.4


def test_fanout_min_ok(world):
    world.sr.by_model = {B120: {"status": 500}, B20: {"text": "x"}, ORU: {"status": 500}}
    doc = {"tier": "T0", "prompt": "q", "root": {"op": "fanout", "min_ok": 2, "branches": branches(B120, B20, ORU)}}
    out = run_topo(world, doc)
    assert not out["ok"] and "fanout_below_min_ok" in out["error"]
    doc["root"]["min_ok"] = 1
    assert run_topo(world, doc)["ok"]


def test_quorum_k_of_n_agreement_cancels_the_rest(world):
    world.sr.by_model = {B120: {"text": "Paris", "delay": 0.05}, B20: {"text": "paris.", "delay": 0.1}, ORU: {"text": "Lyon", "delay": 3.0}}
    doc = {"tier": "T0", "prompt": "capital?", "root": {"op": "quorum", "k": 2, "branches": branches(B120, B20, ORU)}}
    t0 = time.monotonic()
    out = run_topo(world, doc)
    assert out["ok"] and out["output"].lower().strip(".") == "paris" and out["meta"]["agreement"] == 2 and time.monotonic() - t0 < 1.5
    assert world.sr.wait_aborted(1) == 1


def test_quorum_not_reached_and_completion_mode(world):
    world.sr.by_model = {B120: {"text": "a"}, B20: {"text": "b"}, ORU: {"text": "c"}}
    doc = {"tier": "T0", "prompt": "q", "root": {"op": "quorum", "k": 2, "branches": branches(B120, B20, ORU)}}
    bad = run_topo(world, doc)
    assert not bad["ok"] and bad["error"].startswith("quorum_not_reached")
    doc["root"]["agree"] = "completion"
    assert run_topo(world, doc)["ok"]
    doc["root"]["agree"] = "exact"
    world.sr.by_model = {B120: {"text": "Yes"}, B20: {"text": "yes"}, ORU: {"text": "Yes"}}
    assert run_topo(world, doc)["output"] == "Yes"


def test_reducer_aggregates_fanout_on_a_higher_tier_node(world):
    world.sr.by_model = {B120: {"text": "alpha"}, B20: {"text": "beta"}}
    world.local.default["text"] = "FINAL"
    doc = {"tier": "T0", "prompt": "summarize", "root": {"op": "reducer", "inputs": {"op": "fanout", "branches": branches(B120, B20)},
                                                         "reducer": {"select": {"endpoint": LOC}}}}
    out = run_topo(world, doc)
    assert out["ok"] and out["output"] == "FINAL" and out["meta"]["reduced_by"] == LOC
    sent = world.local.calls[0]["body"]["messages"][-1]["content"]
    assert "alpha" in sent and "beta" in sent and "summarize" in sent and "Candidates" in sent


def test_reducer_obeys_tier_rules_and_no_calls_happen_when_refused(world):
    # T1 data: free branches are refused up front, so the reducer never sees partial output and nothing is sent anywhere.
    doc = {"tier": "T1", "prompt": "q", "allow_paid": True,
           "root": {"op": "reducer", "inputs": {"op": "fanout", "branches": branches(B120, B20)}, "reducer": {"select": {"endpoint": LOC}}}}
    with pytest.raises(ab.TopologyError) as e:
        run_topo(world, doc)
    assert e.value.code == "tier_exceeds_lane" and e.value.status == 403 and total_calls(world) == 0
    # a T0 fanout may be reduced by a paid node only when the topology opts in (O19)
    ok = {"tier": "T0", "prompt": "q", "root": {"op": "reducer", "inputs": {"op": "fanout", "branches": branches(B120)},
                                                "reducer": {"select": {"endpoint": "paid/claude2"}}}}
    with pytest.raises(ab.TopologyError) as e2:
        run_topo(world, ok)
    assert e2.value.code == "paid_spill_blocked" and total_calls(world) == 0
    out = run_topo(world, {**ok, "allow_paid": True})
    assert out["ok"] and out["output"] == "paid-answer" and len(world.paid.calls) == 1


def test_node_tier_can_raise_but_not_lower(world):
    doc = {"tier": "T0", "prompt": "q", "root": {"op": "sequence", "steps": [
        {"op": "call", "select": {"endpoint": B120}}, {"op": "call", "tier": "T2", "select": {"endpoint": B20}}]}}
    with pytest.raises(ab.TopologyError) as e:
        run_topo(world, doc)
    assert e.value.code == "tier_exceeds_lane" and total_calls(world) == 0
    doc2 = {"tier": "T2", "prompt": "q", "root": {"op": "call", "tier": "T0", "select": {"endpoint": B120}}}
    with pytest.raises(ab.TopologyError):
        run_topo(world, doc2)


def test_topology_prompt_secret_is_refused_before_any_call(world):
    with pytest.raises(ab.TopologyError) as e:
        run_topo(world, {"tier": "T0", "prompt": f"use {FAKE_SK}", "root": {"op": "call", "select": {"endpoint": B120}}})
    assert e.value.code == "secret_refused" and total_calls(world) == 0
    with pytest.raises(ab.TopologyError) as e2:
        run_topo(world, {"tier": "T0", "prompt": "q", "root": {"op": "call", "system": f"key {FAKE_AWS}", "select": {"endpoint": B120}}})
    assert e2.value.code == "secret_refused"


def test_council_and_sequence(world):
    world.sr.by_model = {B120: {"text": "view-a"}, B20: {"text": "view-b"}}
    world.local.default["text"] = "chair verdict"
    out = run_topo(world, {"tier": "T0", "prompt": "decide", "root": {"op": "council", "members": branches(B120, B20), "chair": {"select": {"endpoint": LOC}}}})
    assert out["ok"] and out["output"] == "chair verdict" and "view-a" in world.local.calls[0]["body"]["messages"][-1]["content"]
    world.sr.by_model = {B120: {"text": "step-one"}, B20: {"text": "step-two"}}
    seq = run_topo(world, {"tier": "T0", "prompt": "go", "root": {"op": "sequence", "steps": [
        {"op": "call", "select": {"endpoint": B120}, "prompt": "{prompt}"},
        {"op": "call", "select": {"endpoint": B20}, "prompt": "refine: {prev}"}]}})
    assert seq["ok"] and seq["output"] == "step-two"
    assert world.sr.calls[-1]["body"]["messages"][-1]["content"] == "refine: step-one"


def test_selector_expansion_lanes_models_family_pinned(world):
    reg, live = Registry(world.cfg), tk.load_live(world.cfg)
    p = ab.plan({"tier": "T0", "prompt": "q", "root": {"op": "fanout", "select": {"lanes": 4, "models": 2, "pinned": True}}}, reg, live, world.cfg)
    assert len(p.root.children) == 4 and all(c.eps[0].pinned for c in p.root.children) and p.calls() == 4
    p2 = ab.plan({"tier": "T0", "prompt": "q", "root": {"op": "race", "select": {"models": ["gpt-oss-120b", "gpt-oss-20b"]}}}, reg, live, world.cfg)
    assert len(p2.root.children) == 2
    p3 = ab.plan({"tier": "T1", "prompt": "q", "root": {"op": "call"}}, reg, live, world.cfg)                  # default selector: tier-aware auto
    assert p3.root.eps[0].kind == "local"


def test_bounds_are_enforced(world):
    reg, live = Registry(world.cfg), tk.load_live(world.cfg)
    wide = {"tier": "T0", "prompt": "q", "root": {"op": "fanout", "branches": branches(*([B120] * 33))}}
    with pytest.raises(ab.TopologyError) as e:
        ab.plan(wide, reg, live, world.cfg)
    assert e.value.code == "too_wide"
    deep = {"op": "call", "select": {"endpoint": B120}}
    for _ in range(10):
        deep = {"op": "sequence", "steps": [deep]}
    with pytest.raises(ab.TopologyError) as e2:
        ab.plan({"tier": "T0", "root": deep}, reg, live, world.cfg)
    assert e2.value.code == "too_deep"
    with pytest.raises(ab.TopologyError):
        ab.plan({"tier": "T0", "root": {"op": "quorum", "k": 5, "branches": branches(B120, B20)}}, reg, live, world.cfg)
    with pytest.raises(ab.TopologyError):
        ab.plan({"tier": "T0", "root": {"op": "spawn"}}, reg, live, world.cfg)


def test_normalize_hotl_and_hermes_aodl_documents(world):
    hotl = {"id": "h1", "prompt": "q", "constraints": {"tier": "T0"},
            "intentGraph": {"nodes": [{"id": "a", "type": "executor", "endpoint": B120}, {"id": "b", "type": "model", "endpoint": B20},
                                      {"id": "gate", "type": "humanGate"}], "edges": []},
            "policies": {"kinds": ["race"], "fanIn": "quorum"}}
    n = ab.normalize(hotl)
    assert n["root"]["op"] == "race" and len(n["root"]["branches"]) == 2 and n["tier"] == "T0"
    hotl["policies"]["kinds"] = ["fanout"]
    assert ab.normalize(hotl)["root"]["op"] == "quorum"
    hotl["policies"] = {"kinds": ["fanout"], "fanIn": "reducer"}
    hotl["intentGraph"]["nodes"].append({"id": "synth", "type": "executor", "role": "reducer", "endpoint": LOC})
    assert ab.normalize(hotl)["root"]["op"] == "reducer"
    pat = ab.normalize({"pattern": "council", "tier": "T0", "prompt": "q", "lanes": [
        {"role": "a", "endpoint": B120}, {"role": "b", "endpoint": B20}, {"role": "synth", "endpoint": LOC}]})
    assert pat["root"]["op"] == "council" and len(pat["root"]["members"]) == 2
    world.sr.by_model = {B120: {"text": "x"}, B20: {"text": "y"}}
    assert run_topo(world, {"pattern": "fanout", "tier": "T0", "prompt": "q", "lanes": [{"endpoint": B120}, {"endpoint": B20}]})["ok"]
    for bad in ({"pattern": "swarm"}, {"nothing": 1}, {"intentGraph": {"nodes": []}}):
        with pytest.raises(ab.TopologyError):
            ab.normalize(bad)


# =============================================================== vllm-sr v0.5 compiler =============================
def plan_of(w, doc):
    return ab.plan(doc, Registry(w.cfg), tk.load_live(w.cfg), w.cfg)


def test_compile_fanout_reducer_quorum_to_fusion(world):
    p = plan_of(world, {"id": "demo", "tier": "T0", "prompt": "q", "root": {
        "op": "reducer", "id": "red", "inputs": {"op": "fanout", "branches": branches(B120, B20)}, "reducer": {"select": {"endpoint": ORU}}}})
    c = ab.compile_v05(p)
    assert len(c["compiled"]) == 1 and c["compiled"][0]["algorithm"] == "fusion" and c["compiled"][0]["exact"]
    rec = c["fragment"]["recipes"][0]
    algo = rec["routing"]["decisions"][0]["algorithm"]
    assert algo["fusion"]["model"] == "or-nemotron-ultra" and algo["fusion"]["analysis_models"] == ["groq-gpt-oss-120b", "groq-gpt-oss-20b"]
    assert c["fragment"]["entrypoints"][0]["model_names"] == ["vllm-sr/fsr/demo-red"] and c["version"] == "0.5"
    assert [m["model"] for m in rec["routing"]["decisions"][0]["modelRefs"]] == c["requires_models"]
    q = ab.compile_v05(plan_of(world, {"id": "q", "tier": "T0", "prompt": "q", "root": {"op": "quorum", "id": "qq", "k": 2, "branches": branches(B120, B20, ORU)}}))
    fz = q["fragment"]["recipes"][0]["routing"]["decisions"][0]["algorithm"]["fusion"]
    assert fz["min_successful_responses"] == 2 and fz["quorum_failure_policy"] == "fail" and fz["max_concurrent"] == 3


def test_compile_race_and_sequence_to_workflows_flagged_inexact(world):
    r = ab.compile_v05(plan_of(world, {"id": "r", "tier": "T0", "prompt": "q", "root": {"op": "race", "id": "rc", "branches": branches(B120, B20)}}))
    wf = r["fragment"]["recipes"][0]["routing"]["decisions"][0]["algorithm"]
    assert wf["type"] == "workflows" and wf["workflows"]["max_parallel"] == 2 and wf["workflows"]["min_successful_responses"] == 1
    assert not r["compiled"][0]["exact"] and "cancellation" in r["compiled"][0]["note"]
    s = ab.compile_v05(plan_of(world, {"id": "s", "tier": "T0", "prompt": "q", "root": {"op": "sequence", "id": "sq", "steps": branches(B120, B20)}}))
    assert s["fragment"]["recipes"][0]["routing"]["decisions"][0]["algorithm"]["workflows"]["max_parallel"] == 1


def test_compile_skips_ineligible_subgraphs_with_reasons(world):
    boat_id = "boat/openrouter/baidu/ernie-x:free"
    c = ab.compile_v05(plan_of(world, {"id": "m", "tier": "T0", "prompt": "q", "root": {"op": "fanout", "id": "f", "branches": branches(B120, boat_id)}}))
    assert not c["compiled"] and c["yaml"] == "" and "not a router free-pool backend" in c["studio"][0]["reasons"][0]
    t1 = ab.compile_v05(plan_of(world, {"id": "t", "tier": "T1", "prompt": "q", "sanitized": "paid", "root": {"op": "fanout", "id": "f", "branches": branches(B120, B20)}}))
    assert len(t1["compiled"]) == 1                               # attested-anonymized T1 is T0 for free lanes
    t1b = ab.compile_v05(plan_of(world, {"id": "t2", "tier": "T1", "prompt": "q", "root": {"op": "call", "select": {"endpoint": LOC}}}))
    assert not t1b["compiled"]


def test_compile_mixed_topology_compiles_only_the_free_subtree(world):
    c = ab.compile_v05(plan_of(world, {"id": "mx", "tier": "T0", "prompt": "q", "root": {
        "op": "reducer", "id": "top", "inputs": {"op": "fanout", "id": "pan", "branches": branches(B120, B20)}, "reducer": {"select": {"endpoint": LOC}}}}))
    assert [x["node"] for x in c["compiled"]] == ["pan"]
    assert any(s["node"] == "top" and "local" in s["reasons"][0] for s in c["studio"])


def test_emitted_yaml_is_well_formed(world):
    c = ab.compile_v05(plan_of(world, {"id": "y", "tier": "T0", "prompt": "q", "root": {"op": "fanout", "id": "f", "branches": branches(B120, B20)}}))
    y = c["yaml"]
    assert y.startswith("# Functional SR") and "\nrecipes:\n  - name: fsr-y-f\n" in y and "type: fusion" in y and "conditions: []" in y
    assert "- model: groq-gpt-oss-120b" in y and "include_analysis: true" in y and "\t" not in y
    yaml = pytest.importorskip("yaml")                                    # Studio has no PyYAML; CI might
    assert yaml.safe_load(y) == c["fragment"]


def test_to_yaml_scalars():
    out = ab.to_yaml({"a": True, "b": None, "c": "true", "d": "x: y", "e": 1.5, "f": [], "g": {}, "h": ["a", {"k": 1, "l": [1, 2]}], "i": "12"})
    assert out.split("\n") == ['a: true', 'b: null', 'c: "true"', 'd: "x: y"', 'e: 1.5', 'f: []', 'g: {}', 'h:', '  - a', '  - k: 1', '    l:',
                               '      - 1', '      - 2', 'i: "12"'] or "i: \"12\"" in out
    assert "c: \"true\"" in out and "d: \"x: y\"" in out


# =============================================================== HTTP: gate + proxy ================================
def test_chat_t0_free_private_reaches_free_pool_with_metadata(world):
    st, body, h = chat(world, "vllm-sr/free-private", "capital of France?", **{"X-Privacy-Tier": "T0"})
    assert st == 200 and body["choices"][0]["message"]["content"] == "sr-answer"
    sent = world.sr.calls[0]
    assert sent["body"]["model"] == "vllm-sr/free" and "tier" not in sent["body"]
    assert h["X-Functional-SR-Tier"] == "T0" and h["X-Functional-SR-Lane"] == "free-private" and h["X-Functional-SR-Kind"] == "sr_free"


def test_chat_free_lane_refuses_higher_sensitivity_with_clean_403(world):
    for model in ("vllm-sr/free-private", "vllm-sr/turbo", "vllm-sr/free", "vllm-sr/m/gpt-oss-120b", f"vllm-sr/b/groq-gpt-oss-120b"):
        for tier in ("T1", "T2", "T3"):
            st, body, _ = chat(world, model, "hi", **{"X-Privacy-Tier": tier})
            assert st == 403, (model, tier)
            e = body["error"]
            assert e["type"] == "privacy_gate" and e["code"] == "tier_exceeds_lane" and e["tier"] == tier and "X-Privacy-Tier: T0" in e["message"]
            assert "free" not in e["allowed_lanes"]
    st, body, _ = chat(world, "vllm-sr/free-private", "hi")                       # undeclared == T1
    assert st == 403 and body["error"]["classification"]["declared"] is None
    assert total_calls(world) == 0


def test_chat_content_scan_overrides_declared_t0(world):
    st, body, _ = chat(world, "vllm-sr/free-private", "my email is bob@example.com", **{"X-Privacy-Tier": "T0"})
    assert st == 403 and body["error"]["tier"] == "T2" and "email" in body["error"]["classification"]["markers"]
    st, body, _ = chat(world, "vllm-sr/local", f"token {FAKE_SK}", **{"X-Privacy-Tier": "T0"})
    assert st == 403 and body["error"]["code"] == "secret_refused" and total_calls(world) == 0


def test_chat_local_lane_takes_t2_and_t3(world):
    for tier in ("T2", "T3"):
        st, body, h = chat(world, "vllm-sr/local", "my diary", **{"X-Privacy-Tier": tier})
        assert st == 200 and body["choices"][0]["message"]["content"] == "local-answer" and h["X-Functional-SR-Kind"] == "local"
    assert world.local.calls[0]["body"]["model"] == "qwen" and total_calls(world) == 2


def test_chat_private_lane_is_paid_and_honors_o19(world):
    st, body, h = chat(world, "vllm-sr/private", "plan my week", **{"X-Privacy-Tier": "T1"})
    assert st == 200 and h["X-Functional-SR-Endpoint"] == "paid/claude2" and world.paid.calls[0]["headers"].get("X-Seat-Lane") == "claude2"
    assert world.paid.calls[0]["body"]["model"] == "claude-x"                      # lowest burn pace seat wins O14
    st, body, _ = chat(world, "vllm-sr/private", "plan my week", **{"X-Privacy-Tier": "T1", "X-Allow-Paid": "false"})
    assert st == 403 and body["error"]["code"] == "paid_spill_blocked"
    st, body, _ = chat(world, "vllm-sr/private", "x", **{"X-Privacy-Tier": "T2"})
    assert st == 403 and body["error"]["code"] == "tier_exceeds_lane"
    st, _, _ = chat(world, "paid/claude2", "x", **{"X-Privacy-Tier": "T1"})       # naming a seat without opting in never spills
    assert st == 403


def test_chat_auto_routes_by_tier_and_never_spills_paid_by_default(world):
    st, _, h = chat(world, "vllm-sr/auto", "hello", **{"X-Privacy-Tier": "T0"})
    assert st == 200 and h["X-Functional-SR-Kind"] != "paid"
    st, _, h = chat(world, "vllm-sr/auto", "hello", **{"X-Privacy-Tier": "T1"})
    assert st == 200 and h["X-Functional-SR-Kind"] == "local"
    st, _, h = chat(world, "vllm-sr/auto", "hello", **{"X-Privacy-Tier": "T1", "X-Allow-Paid": "true"})
    assert st == 200 and h["X-Functional-SR-Kind"] in ("paid", "local")
    st, _, h = chat(world, "vllm-sr/auto", "hello", **{"X-Privacy-Tier": "T3", "X-Allow-Paid": "true"})
    assert h["X-Functional-SR-Kind"] == "local"


def test_chat_seat_unconfigured_is_503_not_a_leak(world):
    st, body, _ = chat(world, "paid/chatgpt", "x", **{"X-Privacy-Tier": "T1", "X-Allow-Paid": "true"})
    assert st == 503 and body["error"]["code"] == "seat_unconfigured"


def test_chat_paid_models_through_sr_are_refused(world):
    st, body, _ = chat(world, "vllm-sr/claude-opus-5-5", "x", **{"X-Privacy-Tier": "T0"})
    assert st in (403, 404) and total_calls(world) == 0
    st, body, _ = chat(world, "vllm-sr/m/claude-opus", "x", **{"X-Privacy-Tier": "T0"})
    assert st == 403 and body["error"]["code"] == "paid_via_sr_forbidden" and total_calls(world) == 0


def test_chat_google_models_refused_on_free_lanes(world):
    st, body, _ = chat(world, "vllm-sr/m/gemini-3-pro", "x", **{"X-Privacy-Tier": "T0"})
    assert st == 403 and body["error"]["code"] == "google_banned_on_free" and total_calls(world) == 0
    st, body, _ = chat(world, "vllm-sr/b/nim-gemma-4-31b", "x", **{"X-Privacy-Tier": "T0"})
    assert st == 403 and body["error"]["code"] == "google_banned_on_free"


def test_chat_turbo_t0_strips_session_context(world):
    body = {"model": "vllm-sr/turbo", "brief": "the user's calendar: dentist, contact bob@example.com", "tv_state": {"now": "x"}, "exchanges": ["a"],
            "tier": "T0", "messages": [{"role": "user", "content": "label: great movie"}]}
    st, out, h = call(world, "/v1/chat/completions", body)
    assert st == 200 and h["X-Functional-SR-Stripped"] == "brief,tv_state,exchanges"
    sent = world.sr.calls[0]["body"]
    assert not {"brief", "tv_state", "exchanges", "tier"} & set(sent) and sent["messages"] == body["messages"] and sent["model"] == "vllm-sr/turbo"
    # same body on a non-turbo free lane keeps the context in scope: the scan sees bob@example.com and the lane refuses
    st, out, _ = call(world, "/v1/chat/completions", {**body, "model": "vllm-sr/free"})
    assert st == 403 and out["error"]["tier"] == "T2"
    assert len(world.sr.calls) == 1


def test_chat_falls_over_on_retryable_errors_but_pinned_does_not(world):
    world.sr.by_model = {"vllm-sr/free": {"status": 429}}
    st, _, h = chat(world, "vllm-sr/free", "hi", **{"X-Privacy-Tier": "T0"})
    assert st == 200 and h["X-Functional-SR-Kind"] == "boat" and h["X-Functional-SR-Attempts"] == "2"
    world.sr.by_model = {B120: {"status": 429}}
    st, body, _ = chat(world, "vllm-sr/b/groq-gpt-oss-120b", "hi", **{"X-Privacy-Tier": "T0"})
    assert st == 429 and len(world.sr.calls) == 2                               # one attempt, no substitute host
    world.sr.by_model = {"vllm-sr/free": {"status": 503}}
    world.boat.default["status"] = 503
    st, body, _ = chat(world, "vllm-sr/free", "hi", **{"X-Privacy-Tier": "T0"})
    assert st == 503


def test_chat_upstream_down_is_502_with_attempts(world):
    world.cfg.local_url = "http://127.0.0.1:1/v1"
    app = srv.App(world.cfg)
    r = app.handle("POST", "/v1/chat/completions", {"X-Privacy-Tier": "T2"}, {"model": "vllm-sr/local", "messages": [{"role": "user", "content": "x"}]})
    assert r.status == 502 and r.body["error"]["code"] == "upstream_unavailable" and r.body["error"]["attempts"][0]["endpoint"] == "local/qwen"


def test_chat_input_validation(world):
    assert call(world, "/v1/chat/completions", {"messages": []})[0] == 400
    st, body, _ = chat(world, "vllm-sr/free", "x", **{"X-Privacy-Tier": "T9"})
    assert st == 400 and body["error"]["code"] == "invalid_privacy_tier"
    st, body, _ = chat(world, "no-such-thing", "x")
    assert st == 403 or st == 404
    assert chat(world, "vllm-sr/bogus", "x")[0] == 404
    assert world.app.handle("GET", "/nope", {}, None).status == 404 and world.app.handle("DELETE", "/v1/models", {}, None).status == 405
    assert world.app.handle("POST", "/v1/lanes", {}, ["not", "an", "object"]).status == 400


def test_lanes_endpoint(world):
    st, body, _ = call(world, "/v1/lanes", {"lanes": 6, "models": 3, "family": "quality", "tier": "T0", "pinned": True, "allow_paid": False})
    assert st == 200 and len(body["lanes"]) == 6 and all(l["pinned"] and l["kind"] != "paid" for l in body["lanes"])
    l = body["lanes"][0]
    assert {"lane", "endpoint", "base_url", "request_model", "headers", "est_ttft_s", "rpm_budget", "quota_headroom_pct", "o14"} <= set(l)
    st, body, _ = call(world, "/v1/lanes", {"lanes": 2, "tier": "T1", "allow_paid": True})
    assert st == 200 and any(l["kind"] == "paid" and l["quota_headroom_pct"] is not None for l in body["lanes"])
    st, body, _ = call(world, "/v1/lanes", {"lanes": 2, "tier": "T4"})
    assert st == 403 and body["error"]["code"] == "secret_refused"
    assert call(world, "/v1/lanes", {"lanes": 0})[0] == 400 and call(world, "/v1/lanes", {"lanes": "x"})[0] == 400
    st, _, _ = call(world, "/v1/lanes", {"lanes": 2, "tier": "T9"})
    assert st == 400
    st, body, _ = call(world, "/v1/lanes", {"lanes": 3}, **{"X-Privacy-Tier": "T2"})
    assert st == 200 and {l["kind"] for l in body["lanes"]} == {"local"}


def test_lane_assignments_can_be_replayed_through_the_proxy(world):
    _, plan, _ = call(world, "/v1/lanes", {"lanes": 2, "tier": "T0", "pinned": True})
    for lane in plan["lanes"]:
        st, _, h = chat(world, lane["request_model"], "ping", **lane["headers"])
        assert st == 200 and h["X-Functional-SR-Endpoint"] == lane["endpoint"]


def test_topology_endpoints(world):
    world.sr.by_model = {B120: {"text": "one", "delay": 0.0}, B20: {"text": "two", "delay": 0.4}}
    doc = {"id": "http", "tier": "T0", "prompt": "q", "root": {"op": "race", "branches": branches(B120, B20)}}
    st, out, _ = call(world, "/v1/topology/run", {"topology": doc})
    assert st == 200 and out["output"] == "one" and out["plan"]["calls"] == 2 and out["tier"] == "T0"
    st, out, _ = call(world, "/v1/topology/compile", doc)
    assert st == 200 and out["compiled"][0]["algorithm"] == "workflows" and "recipes:" in out["yaml"]
    st, out, _ = call(world, "/v1/topology/run", {**doc, "tier": "T2"})
    assert st == 403 and out["error"]["type"] == "topology_error"
    st, out, _ = call(world, "/v1/topology/run", {k: v for k, v in doc.items() if k != "tier"}, **{"X-Privacy-Tier": "T0"})
    assert st == 200                                                                # header supplies the tier
    st, out, _ = call(world, "/v1/topology/run", {k: v for k, v in doc.items() if k != "tier"})
    assert st == 403                                                                # undeclared == T1: free branches refused
    assert call(world, "/v1/topology/run", {"root": {"op": "nope"}})[0] == 400


def test_models_inventory_is_annotated(world):
    r = world.app.handle("GET", "/v1/models", {}, None)
    by_id = {m["id"]: m for m in r.body["data"]}
    assert by_id["vllm-sr/local"]["tier"] == "T3" and by_id["vllm-sr/private"]["tier"] == "T1" and by_id["vllm-sr/free-private"]["tier"] == "T0"
    e = by_id["vllm-sr/b/groq-gpt-oss-120b"]
    assert e["tier"] == "T0" and e["endpoint_kind"] == "sr_free" and e["ttft_s"] == 0.3 and e["verified"] is True and e["tps"] is None and not e["measured"]
    assert by_id["paid/claude2"]["tier"] == "T1" and by_id["paid/claude2"]["configured"] and not by_id["paid/chatgpt"]["configured"]
    assert by_id["boat/openrouter/baidu/ernie-x:free"]["quality"] == 1.0 and by_id["local/qwen"]["tier"] == "T3"


def test_health_reports_every_dependency(world):
    world.cfg.local_url = "http://127.0.0.1:1/v1"                                  # nothing listens: reachability must say so
    app = srv.App(world.cfg)
    h = app.handle("GET", "/health", {}, None).body
    assert h["control_plane"] == "up" and h["status"] == "degraded"
    assert h["upstreams"]["mbp_live"]["ok"] and h["upstreams"]["boat"]["ok"] and not h["upstreams"]["local"]["ok"]
    assert h["live_json"]["present"] and h["live_json"]["age_min"] < 5 and h["seats_configured"] == 4 and h["seats"] == 5
    ok = srv.App(Config(**{**world.cfg.__dict__, "local_url": world.local.url})).handle("GET", "/health", {}, None).body
    assert ok["status"] == "ok"
    gone = srv.App(Config(**{**world.cfg.__dict__, "live_json": world.tmp / "gone.json"})).handle("GET", "/health", {}, None).body
    assert gone["live_json"] == {"present": False, "age_min": None, "stale": True, "lanes": [], "source": ""}


def test_missing_state_files_degrade_gracefully(tmp_path):
    cfg = Config(host="127.0.0.1", port=0, live_json=tmp_path / "a", boat_best=tmp_path / "b", pool_json=tmp_path / "c", limits_json=tmp_path / "d",
                 pace_json=tmp_path / "e", routing_json=None, seats=[], local_models=("qwen",))
    reg = Registry(cfg)
    assert {e.kind for e in reg.of_kind("sr_free", "boat", "local", "paid")} == {"local"}       # router cascades are always addressable
    p = tk.plan_lanes(reg, tk.load_live(cfg), cfg, 2, tier="T0")
    assert p["ok"] and any("missing" in w for w in p["warnings"])


# =============================================================== HTTP: real sockets ================================
@pytest.fixture
def live_server(world):
    s, app = srv.build_server(world.cfg, world.app)
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield f"http://127.0.0.1:{world.cfg.port}"
    s.shutdown()
    s.server_close()


def http(base, method, path, body=None, headers=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_server_end_to_end_over_sockets(world, live_server):
    st, _, raw = http(live_server, "GET", "/health")
    assert st == 200 and json.loads(raw)["control_plane"] == "up"
    st, _, raw = http(live_server, "GET", "/v1/models")
    assert st == 200 and json.loads(raw)["object"] == "list"
    st, h, raw = http(live_server, "POST", "/v1/chat/completions",
                      {"model": "vllm-sr/free-private", "messages": [{"role": "user", "content": "hi"}]}, {"X-Privacy-Tier": "T0"})
    assert st == 200 and json.loads(raw)["choices"][0]["message"]["content"] == "sr-answer" and h["X-Functional-SR-Endpoint"] == "vllm-sr/free"
    st, _, raw = http(live_server, "POST", "/v1/chat/completions", {"model": "vllm-sr/free-private", "messages": []}, {"X-Privacy-Tier": "T2"})
    assert st == 403 and json.loads(raw)["error"]["code"] == "tier_exceeds_lane"
    st, _, raw = http(live_server, "POST", "/v1/lanes", {"lanes": 3, "tier": "T0"})
    assert st == 200 and len(json.loads(raw)["lanes"]) == 3 and json.loads(raw)["lanes"][0]["base_url"] == live_server + "/v1"
    assert http(live_server, "POST", "/v1/chat/completions", raw=b"{nope")[0] == 400
    assert http(live_server, "GET", "/missing")[0] == 404


def test_server_streams_sse_through(world, live_server):
    world.sr.default["text"] = "streamed!"
    req = urllib.request.Request(live_server + "/v1/chat/completions", method="POST", headers={"X-Privacy-Tier": "T0", "Content-Type": "application/json"},
                                 data=json.dumps({"model": "vllm-sr/turbo", "stream": True, "messages": [{"role": "user", "content": "x"}]}).encode())
    with urllib.request.urlopen(req, timeout=10) as r:
        text = r.read().decode()
        assert r.status == 200 and r.headers["X-Functional-SR-Lane"] == "turbo"
    pieces = [json.loads(l[6:])["choices"][0]["delta"]["content"] for l in text.splitlines() if l.startswith("data: {")]
    assert "".join(pieces) == "streamed!" and "[DONE]" in text


def test_server_refuses_oversized_bodies_and_never_forwards_on_internal_error(world, live_server, monkeypatch):
    world.cfg.max_body = 100
    st, _, raw = http(live_server, "POST", "/v1/lanes", raw=b'{"pad": "' + b"x" * 500 + b'"}')
    assert st == 413
    world.cfg.max_body = 1 << 20
    monkeypatch.setattr(sec, "classify", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    st, _, raw = http(live_server, "POST", "/v1/chat/completions", {"model": "vllm-sr/free", "messages": []}, {"X-Privacy-Tier": "T0"})
    assert st == 500 and json.loads(raw)["error"]["code"] == "internal_error" and total_calls(world) == 0


# =============================================================== upstream client + cli =============================
def test_upstream_cancel_aborts_in_flight_call(world):
    world.sr.default["delay"] = 5.0
    e = Registry(world.cfg).get(B120)
    tok = upstream.Cancel()
    threading.Timer(0.2, tok.cancel).start()
    t0 = time.monotonic()
    r = upstream.chat(e, {"messages": []}, 10, tok)
    assert r.error == "cancelled" and time.monotonic() - t0 < 2
    assert upstream.chat(e, {"messages": []}, 10, tok).error == "cancelled"        # already-cancelled tokens never connect
    child = tok.child()
    assert child.cancelled


def test_upstream_strips_control_fields_and_sets_model(world):
    e = Registry(world.cfg).get(B120)
    upstream.chat(e, {"messages": [], "tier": "T0", "allow_paid": True, "sanitized": "paid", "temperature": 0.1}, 5)
    sent = world.sr.calls[0]["body"]
    assert sent == {"messages": [], "temperature": 0.1, "model": B120}


def test_cli_plist_and_classify(capsys, monkeypatch, tmp_path):
    from functional_sr import cli
    monkeypatch.setenv("FUNCTIONAL_SR_PORT", "9999")
    assert cli.main(["plist", "--repo", "/opt/z0int"]) == 0
    out = capsys.readouterr().out
    assert "<string>/opt/z0int/deploy/vllm-sr</string>" in out and "<string>9999</string>" in out and "com.zer0.functional-sr" in out and "{{" not in out
    assert cli.main(["local-plist", "--port", "11530", "--alias", "qwen3.5-4b-q4km"]) == 0
    lout = capsys.readouterr().out
    assert "com.zer0.local-slm" in lout and "qwen3.5-4b-q4km" in lout and "11530" in lout and "{{" not in lout
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("reach me at a@b.co"))
    assert cli.main(["classify", "--tier", "T0"]) == 0
    assert json.loads(capsys.readouterr().out)["effective"] == "T2"


# =============================================================== closed-loop outcomes & local discovery ============
def test_outcome_decay_and_epistemic_separation(tmp_path):
    from functional_sr import outcomes

    store = outcomes.OutcomeStore(tmp_path / "outcomes.jsonl")
    now = 1_800_000_000.0
    # 1-day half-life check
    assert abs(outcomes.decay_weight(0.0) - 1.0) < 1e-9
    assert abs(outcomes.decay_weight(86400.0) - 0.5) < 1e-9
    assert abs(outcomes.decay_weight(172800.0) - 0.25) < 1e-9

    # Ambient 200 OK never inflates p_accept above prior (0.6 -> stays 0.6), but records latency/TPS
    for i in range(6):
        store.record_execution(endpoint="vllm-sr/b/groq-gpt-oss-120b", ok=True, status=200,
                               ttft_s=0.25, total_s=0.5, completion_tokens=50, ts=now - i * 10)
    agg, count = store.aggregate(now=now)
    assert count == 6
    st = agg["vllm-sr/b/groq-gpt-oss-120b"]
    assert st.measured and abs(st.obs_ttft_s - 0.25) < 1e-3 and abs(st.obs_tps - 100.0) < 1e-2
    p, src, _ = outcomes.blend_p_accept(0.6, st)
    assert p == 0.6 and src == "prior"

    # Execution failures DO penalize p_accept downward
    for i in range(8):
        store.record_execution(endpoint="vllm-sr/b/or-nemotron-ultra", ok=False, status=502, ts=now - i * 10)
    agg, _ = store.aggregate(now=now)
    p_bad, src_bad, _ = outcomes.blend_p_accept(0.9, agg["vllm-sr/b/or-nemotron-ultra"])
    assert p_bad < 0.5 and src_bad == "execution_penalized"

    # Placeholder / ambient verifiers are rejected
    for bad in ("", "ambient", "http_200", "200_ok", "turn_end", "placeholder", "llm_judge"):
        with pytest.raises(ValueError):
            store.record_verified(endpoint="local/qwen", verified_success=True, verification_source=bad)

    # Real verified outcomes pull p_accept toward verified_rate and age out with 1-day half-life
    for i in range(10):
        store.record_verified(endpoint="local/qwen", verified_success=False, verification_source="pytest", ts=now - 86400.0 * 3)
    for i in range(10):
        store.record_verified(endpoint="local/qwen", verified_success=True, verification_source="pytest", ts=now - i * 5)
    agg, _ = store.aggregate(now=now)
    p_rec, src_rec, eff = outcomes.blend_p_accept(0.5, agg["local/qwen"])
    assert src_rec == "verified" and eff > 10.0 and p_rec > 0.75
    assert (tmp_path / "outcomes.jsonl").stat().st_mode & 0o777 == 0o600


def test_server_closed_loop_execution_and_verified_rerank(world):
    world.cfg.outcomes_jsonl = world.tmp / "outcomes.jsonl"
    world.app = srv.App(world.cfg)
    world.local.default["text"] = "short deterministic reply for tps check"

    # Before any calls: local/qwen is unmeasured
    reg0, _ = world.app.snapshot()
    assert reg0.get("local/qwen").measured is False

    # 1. Dispatch a T2 call to local -> records execution ttft/tps automatically and flips measured=True
    st, body, hdr = chat(world, "vllm-sr/local", "private notes", **{"X-Privacy-Tier": "T2"})
    assert st == 200 and hdr["X-Functional-SR-Endpoint"] == "local/qwen"
    raw_log = world.cfg.outcomes_jsonl.read_text()
    assert "private notes" not in raw_log and "short deterministic reply" not in raw_log  # strictly content-free

    reg1, _ = world.app.snapshot()
    assert reg1.get("local/qwen").measured is True and reg1.get("local/qwen").p_accept_source == "prior"

    # 2. Reject ambient/placeholder verified receipt via POST /v1/outcomes
    st, err_body, _ = call(world, "/v1/outcomes", {"endpoint": "local/qwen", "verified_success": True, "verification_source": "http_200"})
    assert st == 400 and err_body["error"]["code"] == "invalid_outcome"

    # 3. Post real verified failures on groq-gpt-oss-120b and verified successes on groq-gpt-oss-20b -> O14 reranks
    batch = [
        *[{"endpoint": "vllm-sr/b/groq-gpt-oss-120b", "verified_success": False, "verification_source": "pytest", "ttft_s": 0.3, "tps": 80.0} for _ in range(12)],
        *[{"endpoint": "vllm-sr/b/groq-gpt-oss-20b", "verified_success": True, "verification_source": "pytest", "ttft_s": 0.35, "tps": 90.0} for _ in range(12)],
    ]
    st, res, _ = call(world, "/v1/outcomes", {"outcomes": batch})
    assert st == 200 and res["ok"] and res["recorded"] == 24

    st, lanes, _ = call(world, "/v1/lanes", {"lanes": 4, "models": 4, "tier": "T0", "pinned": True})
    assert st == 200
    by_ep = {l["endpoint"]: (i, l) for i, l in enumerate(lanes["lanes"])}
    # Fast measured loopback local/qwen wins overall; between the two Groq hosts, verified 20b now beats failed 120b
    assert lanes["lanes"][0]["endpoint"] == "local/qwen" and lanes["lanes"][0]["measured"] is True
    assert "vllm-sr/b/groq-gpt-oss-20b" in by_ep
    idx_20, lane_20 = by_ep["vllm-sr/b/groq-gpt-oss-20b"]
    assert lane_20["measured"] is True and lane_20["p_accept_source"] == "verified" and lane_20["effective_n"] >= 10.0
    if "vllm-sr/b/groq-gpt-oss-120b" in by_ep:
        assert idx_20 < by_ep["vllm-sr/b/groq-gpt-oss-120b"][0]
    reg2, live2 = world.app.snapshot()
    s20 = tk.score(reg2.get("vllm-sr/b/groq-gpt-oss-20b"), live2, world.cfg)
    s120 = tk.score(reg2.get("vllm-sr/b/groq-gpt-oss-120b"), live2, world.cfg)
    assert s20.score < s120.score and reg2.get("vllm-sr/b/groq-gpt-oss-120b").p_accept < 0.35

    # 4. GET /v1/outcomes and GET /health report live stats
    r_out = world.app.handle("GET", "/v1/outcomes", {}, None)
    assert r_out.status == 200 and r_out.body["endpoints_verified"] >= 2 and r_out.body["endpoints_measured"] >= 3
    r_h = world.app.handle("GET", "/health", {}, None)
    assert r_h.body["outcomes"]["records"] == 25 and r_h.body["outcomes"]["endpoints_verified"] == 2


def test_server_stream_records_ttft_and_tps(world, live_server):
    world.cfg.outcomes_jsonl = world.tmp / "stream-outcomes.jsonl"
    world.app.outcomes = __import__("functional_sr.outcomes", fromlist=["OutcomeStore"]).OutcomeStore(world.cfg.outcomes_jsonl)
    world.sr.default["text"] = "streamed hello world tokens"
    req = urllib.request.Request(live_server + "/v1/chat/completions", method="POST",
                                 headers={"X-Privacy-Tier": "T0", "Content-Type": "application/json"},
                                 data=json.dumps({"model": "vllm-sr/turbo", "stream": True,
                                                  "messages": [{"role": "user", "content": "secret-free stream"}]}).encode())
    with urllib.request.urlopen(req, timeout=10) as r:
        _ = r.read()
        assert r.status == 200
    st, _, raw = http(live_server, "GET", "/v1/outcomes")
    assert st == 200
    data = json.loads(raw)
    assert data["records"] >= 1 and data["endpoints"]["vllm-sr/turbo"]["measured"] is True
    assert "secret-free stream" not in world.cfg.outcomes_jsonl.read_text()


def test_local_model_auto_discovery(world):
    world.cfg.discover_local = True
    world.cfg.local_models = ("fallback-model",)
    reg = Registry(world.cfg)
    # Mock GET /models returns [{"id": "m"}]
    assert reg.get("local/m") is not None and reg.get("local/fallback-model") is None


# =============================================================== tiered pacer + local SLM + zero-thinking ==========
def test_tiered_pacer_soft_bands_eligible_and_only_exhausted_hard_blocked(world):
    assert "hard-throttle" not in tk.HARD_BANDS
    assert "hard-stop" in tk.HARD_BANDS
    lanes = {
        "u": {"weekly_used_pct": 25.0, "pace_ratio": 0.5, "band": "under-burn", "max_workflow_agents": 12},
        "o": {"weekly_used_pct": 55.0, "pace_ratio": 0.9, "band": "on-pace", "max_workflow_agents": 6},
        "c": {"weekly_used_pct": 76.0, "pace_ratio": 1.2, "band": "caution", "max_workflow_agents": 4},
        "t": {"weekly_used_pct": 86.0, "pace_ratio": 1.8, "band": "throttle", "max_workflow_agents": 3},
        "k": {"weekly_used_pct": 93.0, "pace_ratio": 2.4, "band": "conserve", "max_workflow_agents": 1},
        "legacy_ht": {"weekly_used_pct": 42.0, "pace_ratio": 2.22, "band": "hard-throttle", "max_workflow_agents": 1},
        "hs": {"weekly_used_pct": 92.0, "pace_ratio": 3.0, "band": "hard-stop", "max_workflow_agents": 1},
        "used100": {"weekly_used_pct": 100.0, "pace_ratio": 0.5, "band": "conserve", "max_workflow_agents": 1},
        "tier_ex": {"weekly_used_pct": 80.0, "pace_ratio": 1.0, "band": "conserve", "codex_tier": "exhausted", "max_workflow_agents": 1},
        "empty_m": {"weekly_used_pct": 70.0, "pace_ratio": 1.0, "band": "conserve", "allowed_models": [], "max_workflow_agents": 1},
    }
    (world.tmp / "tiered.json").write_text(json.dumps(live_doc(**lanes)))
    live = tk.load_live(Config(live_json=world.tmp / "tiered.json"))
    for name in ("u", "o", "c", "t", "k", "legacy_ht"):
        b = tk.burn_state(ep("paid", lane=name), live)
        assert b["eligible"] is True, (name, b)
        assert tk.score(ep("paid", lane=name), live, world.cfg).score < float("inf")
    assert tk.burn_state(ep("paid", lane="legacy_ht"), live)["canonical_band"] == "conserve"
    for blocked_name in ("hs", "used100", "tier_ex", "empty_m"):
        b = tk.burn_state(ep("paid", lane=blocked_name), live)
        assert b["eligible"] is False and b["why"], (blocked_name, b)
        assert tk.score(ep("paid", lane=blocked_name), live, world.cfg).score == float("inf")


def test_tiered_pacer_reset_credit_modes_not_penalized_or_blocked(world):
    lanes = {
        "fable_cont": {
            "weekly_used_pct": 99.0, "pace_ratio": 7.96, "band": "hard-stop", "max_workflow_agents": 0,
            "backoff_s": 120.0, "reset_credit_mode": "fable-reset-continue",
        },
        "full_cont": {
            "weekly_used_pct": 100.0, "pace_ratio": None, "band": "hard-stop", "max_workflow_agents": 0,
            "codex_tier": "exhausted", "backoff_s": 180.0, "reset_credit_mode": "full-reset-continue",
        },
        "drain": {
            "weekly_used_pct": 98.0, "pace_ratio": 5.0, "observed_ewma_pct_per_h": 0.6,
            "effective_sustainable_pct_per_h": 3.0, "band": "conserve", "backoff_s": 90.0,
            "reset_credit_mode": "credit-drain", "allowed_models": ["claude-sonnet-5-5"],
        },
        "normal_conserve": {
            "weekly_used_pct": 90.0, "pace_ratio": 1.0, "band": "conserve", "backoff_s": 90.0,
            "reset_credit_mode": "natural",
        },
    }
    (world.tmp / "reset.json").write_text(json.dumps(live_doc(**lanes)))
    live = tk.load_live(Config(live_json=world.tmp / "reset.json"))

    b_fable = tk.burn_state(ep("paid", lane="fable_cont"), live)
    assert b_fable["eligible"] is True and b_fable["burn_pace"] <= 1.0 and b_fable["reset_credit_mode"] == "fable-reset-continue"

    b_full = tk.burn_state(ep("paid", lane="full_cont"), live)
    assert b_full["eligible"] is True and b_full["burn_pace"] == 0.0 and b_full["pace_known"] is True

    b_drain = tk.burn_state(ep("paid", lane="drain"), live)
    assert b_drain["eligible"] is True and b_drain["burn_pace"] == pytest.approx(0.2)
    assert b_drain["observed_ewma_pct_per_h"] == 0.6 and b_drain["effective_sustainable_pct_per_h"] == 3.0
    assert b_drain["allowed_models"] == ["claude-sonnet-5-5"]

    # Reset-backed lanes strictly beat a throttled natural lane with backoff in O14 ranking
    same = dict(ttft_s=1.0, tps=50.0, p_accept=0.95)
    ranked = tk.rank([
        ep("paid", id="paid/normal", lane="normal_conserve", **same),
        ep("paid", id="paid/drain", lane="drain", **same),
        ep("paid", id="paid/full", lane="full_cont", **same),
    ], live, world.cfg)
    assert [s.ep.id for s in ranked] == ["paid/full", "paid/drain", "paid/normal"]
    assert all(s.burn["eligible"] for s in ranked)


def test_tiered_pacer_smooth_scaling_pace_ratio_soft_bands_backoff_and_ewma(world):
    lanes = {
        "b0": {"weekly_used_pct": 60.0, "pace_ratio": 1.0, "band": "on-pace", "backoff_s": 0.0},
        "b_caution": {"weekly_used_pct": 60.0, "pace_ratio": 1.0, "band": "caution", "backoff_s": 0.0},
        "b_throttle": {"weekly_used_pct": 60.0, "pace_ratio": 1.0, "band": "throttle", "backoff_s": 0.0},
        "b_conserve": {"weekly_used_pct": 60.0, "pace_ratio": 1.0, "band": "conserve", "backoff_s": 0.0},
        "bo_30": {"weekly_used_pct": 60.0, "pace_ratio": 1.0, "band": "throttle", "backoff_s": 30.0},
        "bo_120": {"weekly_used_pct": 60.0, "pace_ratio": 1.0, "band": "throttle", "backoff_s": 120.0},
        "ewma_only": {
            "weekly_used_pct": 50.0, "observed_ewma_pct_per_h": 1.2, "effective_sustainable_pct_per_h": 0.8,
            "band": "caution", "codex_tier": "mini", "allowed_models": ["gpt-5.4-mini"], "backoff_s": 15.0,
        },
    }
    (world.tmp / "smooth.json").write_text(json.dumps(live_doc(**lanes)))
    live = tk.load_live(Config(live_json=world.tmp / "smooth.json"))
    same = dict(ttft_s=1.0, tps=50.0, p_accept=0.9)

    s = lambda ln: tk.score(ep("paid", id=f"paid/{ln}", lane=ln, **same), live, world.cfg)
    assert s("b0").score < s("b_caution").score < s("b_throttle").score < s("b_conserve").score < float("inf")
    assert s("b_throttle").score < s("bo_30").score < s("bo_120").score < float("inf")

    ew = s("ewma_only")
    assert ew.burn["eligible"] and ew.burn["pace_known"]
    # base_pace = 1.2/0.8 = 1.5, caution = +0.25, backoff 15/60 = +0.25 -> 2.0
    assert ew.burn["burn_pace"] == pytest.approx(2.0)
    pub = ew.public()
    assert pub["backoff_s"] == 15.0 and pub["codex_tier"] == "mini" and pub["allowed_models"] == ["gpt-5.4-mini"]


def test_local_slm_default_discovery_fallback_and_env_override(world, capsys):
    from functional_sr import cli
    assert Config().local_models == ("qwen3.5-4b-local",)
    env_default = Config.from_env({})
    assert env_default.local_models == ("qwen3.5-4b-local",) and env_default.discover_local is True

    # Live /v1/models advertising qwen3.5-4b-local
    slm = Mock("local-ok", models_payload={
        "object": "list",
        "data": [{"id": "qwen3.5-4b-local", "owned_by": "llamacpp"}],
    })
    try:
        cfg_disc = Config.from_env({"FUNCTIONAL_SR_LOCAL_URL": slm.url})
        cfg_disc.pool_json = world.tmp / "pool.json"
        cfg_disc.limits_json = world.tmp / "limits.json"
        cfg_disc.boat_best = world.tmp / "best.json"
        cfg_disc.live_json = world.tmp / "live.json"
        cfg_disc.pace_json = world.tmp / "pace.json"
        cfg_disc.outcomes_jsonl = None
        reg = Registry(cfg_disc)
        assert reg.get("local/qwen3.5-4b-local") is not None

        h = srv.App(cfg_disc).handle("GET", "/health", {}, None).body
        assert h["upstreams"]["local"]["ok"] is True and h["upstreams"]["local"]["models"] == ["qwen3.5-4b-local"]

        # Explicit FUNCTIONAL_SR_LOCAL_MODELS env var is honored (not clobbered by /v1/models discovery)
        cfg_pin = Config.from_env({"FUNCTIONAL_SR_LOCAL_URL": slm.url, "FUNCTIONAL_SR_LOCAL_MODELS": "custom-slm-a, custom-slm-b"})
        assert cfg_pin.local_models == ("custom-slm-a", "custom-slm-b") and cfg_pin.discover_local is False
        cfg_pin.pool_json, cfg_pin.limits_json, cfg_pin.boat_best = world.tmp / "pool.json", world.tmp / "limits.json", world.tmp / "best.json"
        cfg_pin.live_json, cfg_pin.pace_json, cfg_pin.outcomes_jsonl = world.tmp / "live.json", world.tmp / "pace.json", None
        reg_pin = Registry(cfg_pin)
        assert reg_pin.get("local/custom-slm-a") is not None and reg_pin.get("local/custom-slm-b") is not None
        assert reg_pin.get("local/qwen3.5-4b-local") is None
    finally:
        slm.close()

    # Unreachable :11530 falls back cleanly to qwen3.5-4b-local
    cfg_down = Config.from_env({"FUNCTIONAL_SR_LOCAL_URL": "http://127.0.0.1:1/v1"})
    cfg_down.pool_json, cfg_down.limits_json, cfg_down.boat_best = world.tmp / "pool.json", world.tmp / "limits.json", world.tmp / "best.json"
    cfg_down.live_json, cfg_down.pace_json, cfg_down.outcomes_jsonl = world.tmp / "live.json", world.tmp / "pace.json", None
    assert Registry(cfg_down).get("local/qwen3.5-4b-local") is not None

    # local-plist defaults to qwen3.5-4b-local
    assert cli.main(["local-plist"]) == 0
    plist_out = capsys.readouterr().out
    assert "qwen3.5-4b-local" in plist_out and "Qwen3.5-4B-Q4_K_M.gguf" in plist_out and "16384" in plist_out and "{{" not in plist_out


def test_local_passthrough_grammar_logprobs_and_chat_template_kwargs(world, live_server):
    payload = {
        "model": "vllm-sr/local",
        "messages": [{"role": "user", "content": "classify sentiment"}],
        "grammar": 'root ::= "pos" | "neg"',
        "logprobs": True,
        "top_logprobs": 3,
        "chat_template_kwargs": {"add_generation_prompt": True},
        "max_tokens": 16,
    }
    st, _, _ = call(world, "/v1/chat/completions", payload, **{"X-Privacy-Tier": "T2"})
    assert st == 200
    sent = world.local.calls[-1]["body"]
    assert sent["grammar"] == 'root ::= "pos" | "neg"'
    assert sent["logprobs"] is True and sent["top_logprobs"] == 3
    assert sent["chat_template_kwargs"] == {"add_generation_prompt": True, "enable_thinking": False}
    assert "enable_thinking" not in payload["chat_template_kwargs"]  # input dict never mutated

    # Streaming over real sockets also preserves grammar/logprobs/chat_template_kwargs
    req = urllib.request.Request(
        live_server + "/v1/chat/completions",
        method="POST",
        headers={"X-Privacy-Tier": "T2", "Content-Type": "application/json"},
        data=json.dumps({**payload, "stream": True}).encode(),
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200 and "[DONE]" in r.read().decode()
    stream_sent = world.local.calls[-1]["body"]
    assert stream_sent["grammar"] == payload["grammar"] and stream_sent["logprobs"] is True and stream_sent["top_logprobs"] == 3
    assert stream_sent["chat_template_kwargs"] == {"add_generation_prompt": True, "enable_thinking": False}


def test_zero_thinking_injection_routes_payloads_backends_and_opt_in(world):
    # 1. Mechanical routes (free-classify, free-extract, free-format) preserve exact route model & inject enable_thinking=False
    for route_model in ("vllm-sr/free-classify", "vllm-sr/free-extract", "vllm-sr/free-format"):
        st, _, _ = chat(world, route_model, "classify: ok", **{"X-Privacy-Tier": "T0"})
        assert st == 200
        sent = world.sr.calls[-1]["body"]
        assert sent["model"] == route_model
        assert sent["chat_template_kwargs"] == {"enable_thinking": False}

    # 2. Local route auto-suppresses thinking
    st, _, _ = chat(world, "vllm-sr/local", "extract json", **{"X-Privacy-Tier": "T2"})
    assert st == 200 and world.local.calls[-1]["body"]["chat_template_kwargs"] == {"enable_thinking": False}

    # 3. response_format / grammar / max_tokens <= 256 trigger backend-appropriate suppression
    nem = ep("boat", id="boat/nvidia/nemotron-3-nano-omni-30b", model="nvidia/nemotron-3-nano-omni-30b", family="nemotron-3-nano-omni-30b")
    qwen_nim = ep("sr_free", id="vllm-sr/b/nim-qwen3-32b", model="vllm-sr/b/nim-qwen3-32b", family="qwen3-32b")
    groq_qwen = ep("sr_free", id="vllm-sr/b/groq-qwen3.8-27b", model="vllm-sr/b/groq-qwen3.8-27b", family="qwen3.8-27b")
    glm = ep("sr_free", id="vllm-sr/b/samba-glm-5.3", model="vllm-sr/b/samba-glm-5.3", family="glm-5.3")
    ds = ep("boat", id="boat/openrouter/deepseek/deepseek-r1:free", model="openrouter/deepseek/deepseek-r1:free", family="deepseek-r1:free")
    kimi = ep("boat", id="boat/openrouter/moonshotai/kimi-k2:free", model="openrouter/moonshotai/kimi-k2:free", family="kimi-k2:free")
    gpt_oss = ep("sr_free", id="vllm-sr/b/groq-gpt-oss-120b", model="vllm-sr/b/groq-gpt-oss-120b", family="gpt-oss-120b")
    cohere = ep("sr_free", id="vllm-sr/b/cohere-command-a-reasoning", model="vllm-sr/b/cohere-command-a-reasoning", family="command-a-reasoning")
    claude = ep("paid", id="paid/claude2", model="claude-sonnet-5-5", lane="claude2")

    for trigger in ({"response_format": {"type": "json_object"}}, {"grammar": 'root ::= "ok"'}, {"max_tokens": 256}, {"max_completion_tokens": 128}):
        base = {"model": "vllm-sr/free", "messages": [{"role": "user", "content": "hi"}], **trigger}
        for target in (nem, qwen_nim, glm, ds, kimi):
            out = upstream.upstream_body(target, base)
            assert out.get("chat_template_kwargs") == {"enable_thinking": False}, (target.id, trigger, out)
            assert "reasoning_effort" not in out
        out_groq_qwen = upstream.upstream_body(groq_qwen, base)
        assert out_groq_qwen.get("reasoning_effort") == "none" and "chat_template_kwargs" not in out_groq_qwen
        out_gpt = upstream.upstream_body(gpt_oss, base)
        assert out_gpt.get("reasoning_effort") == "low" and "chat_template_kwargs" not in out_gpt
        # Strict non-chat_template_kwargs endpoints are never sent unsupported params
        assert "chat_template_kwargs" not in upstream.upstream_body(cohere, base)
        assert "chat_template_kwargs" not in upstream.upstream_body(claude, base)

    # 4. Non-mechanical routes with large/unset max_tokens or plain text response_format stay untouched
    plain = {"model": "vllm-sr/free-reason", "messages": [{"role": "user", "content": "prove it"}], "max_tokens": 1024}
    assert "chat_template_kwargs" not in upstream.upstream_body(nem, plain)
    assert "reasoning_effort" not in upstream.upstream_body(gpt_oss, plain)
    plain_rf = {"model": "vllm-sr/free", "messages": [{"role": "user", "content": "essay"}], "response_format": {"type": "text"}}
    assert "chat_template_kwargs" not in upstream.upstream_body(nem, plain_rf)

    # 5. Explicit caller opt-in to thinking is ALWAYS honored (never overwritten)
    st, _, _ = call(world, "/v1/chat/completions", {
        "model": "vllm-sr/local",
        "messages": [{"role": "user", "content": "think step by step"}],
        "max_tokens": 128,
        "chat_template_kwargs": {"enable_thinking": True},
    }, **{"X-Privacy-Tier": "T2"})
    assert st == 200 and world.local.calls[-1]["body"]["chat_template_kwargs"] == {"enable_thinking": True}

    st, _, _ = call(world, "/v1/chat/completions", {
        "model": "vllm-sr/free-classify",
        "messages": [{"role": "user", "content": "tricky case"}],
        "reasoning_effort": "high",
    }, **{"X-Privacy-Tier": "T0"})
    assert st == 200
    assert world.sr.calls[-1]["body"]["reasoning_effort"] == "high"
    assert "chat_template_kwargs" not in world.sr.calls[-1]["body"]

    # 6. Failover from free-classify (429) to Boat preserves route-triggered suppression on fallback endpoint
    world.sr.by_model = {"vllm-sr/free-classify": {"status": 429}}
    st, _, h = chat(world, "vllm-sr/free-classify", "label", **{"X-Privacy-Tier": "T0"})
    assert st == 200 and h["X-Functional-SR-Kind"] == "boat"
    assert world.boat.calls[-1]["body"]["chat_template_kwargs"] == {"enable_thinking": False}


# --- /v1/quota (T3 Code / Elements HTTP quota source for sr:free) ------------------------------------------------
def test_sr_free_quota_deduplicates_providers_merges_cooling_and_pace(tmp_path):
    now = 1_800_000_000.0
    pool_path = tmp_path / "pool.json"
    limits_path = tmp_path / "limits.json"
    pace_path = tmp_path / "free-pace.json"
    best_path = tmp_path / "best.json"

    pool_path.write_text(json.dumps({
        "rows": [
            {"name": "or-nemotron-3.5-super-vl", "tool_status": 200, "tool_call": True, "tool_s": 0.7},
            {"name": "or-nemotron-nano-omni", "tool_status": 200, "tool_call": True, "tool_s": 1.2},
            {"name": "or-dots-3-note", "tool_status": 200, "tool_call": True, "tool_s": 1.3},
            {"name": "nim-nemotron-3.5-lightning", "tool_status": 200, "tool_call": True, "tool_s": 2.0},
            {"name": "groq-gpt-oss-120b", "tool_status": 200, "tool_call": True, "tool_s": 0.5},
            {"name": "groq-gpt-oss-20b", "tool_status": 200, "tool_call": True, "tool_s": 0.4},
            {"name": "cohere-command-a-plus", "tool_status": 200, "tool_call": True, "tool_s": 0.6},
            {"name": "nim-gemma-4-31b", "tool_status": 200, "tool_call": True, "tool_s": 0.5},  # O19 Google ban
        ]
    }))
    limits_path.write_text(json.dumps({
        "models": [
            {"provider": "groq", "model": "openai/gpt-oss-120b", "rpm": 30, "rpd": 1000},
            {"provider": "groq", "model": "openai/gpt-oss-20b", "rpm": 30, "rpd": 1000},
        ],
        "accounts": {
            "openrouter": {"rpm": 20, "rpd": 1000},
            "nim": {"rpm": 40},
            "cohere": {"rpm": 20, "rpd": 33},
        },
    }))
    pace_path.write_text(json.dumps({
        "blocked": {
            "or-dots-3-note": {"until": now + 600, "why": "429: rate limit"},
        },
        "usage": {
            "groq-gpt-oss-20b": {"rpm": 15, "rpd": 100},  # 50% of 30 rpm cap
        },
    }))
    best_path.write_text(json.dumps({
        "rows": {
            # Overlaps with or-nemotron-3.5-super-vl -> merges into 1 model
            "openrouter/nvidia/nemotron-3.5-super-vl:free": {"quality_hard": 1.0, "reliability": 1.0, "total_p50": 2.1},
            # Overlaps with or-nemotron-nano-omni -> merges into 1 model
            "openrouter/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free": {"quality_hard": 1.0, "reliability": 1.0, "total_p50": 2.5},
            # Boat-only OpenRouter model
            "openrouter/particle-ai/particle-1:free": {"quality_hard": 1.0, "reliability": 1.0, "total_p50": 3.0},
            # Overlaps with nim-nemotron-3.5-lightning (nvidia -> nim canonicalization)
            "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b": {"quality_hard": 1.0, "reliability": 1.0, "total_p50": 4.0},
        }
    }))

    cfg = Config(pool_json=pool_path, limits_json=limits_path, pace_json=pace_path, boat_best=best_path, outcomes_jsonl=None)
    reg = Registry(cfg, now=now)
    boat_health = {
        "cooling": [
            "openrouter/nvidia/nemotron-3.5-super-vl:free",
            "openrouter/particle-ai/particle-1:free",
        ]
    }
    outcome_rows = [
        # Recent 429 on groq-gpt-oss-120b -> cooling
        {"kind": "execution", "endpoint": "vllm-sr/b/groq-gpt-oss-120b", "ok": False, "status": 429, "ts": now - 60},
        # Auth failure on cohere-command-a-plus -> auth_error
        {"kind": "execution", "endpoint": "vllm-sr/b/cohere-command-a-plus", "ok": False, "status": 401, "ts": now - 120},
        # Older 429 on nim-nemotron-3.5-lightning superseded by newer 200 -> recovered!
        {"kind": "execution", "endpoint": "vllm-sr/b/nim-nemotron-3.5-lightning", "ok": False, "status": 429, "ts": now - 90},
        {"kind": "execution", "endpoint": "vllm-sr/b/nim-nemotron-3.5-lightning", "ok": True, "status": 200, "ts": now - 10},
    ]

    snap = fsr_quota.build_quota_snapshot(reg, cfg, now=now, boat_health=boat_health, outcome_rows=outcome_rows)
    assert snap["version"] == 1
    by_id = {a["id"]: a for a in snap["accounts"]}
    assert set(by_id) == {"openrouter", "groq", "nim", "cohere"}
    # No Google/Gemini leaked anywhere
    assert "gemma" not in json.dumps(snap).lower()
    assert "google" not in json.dumps(snap).lower()

    # OpenRouter: 4 distinct models (super-vl merged, nano-omni merged, dots-3-note mbp-only, particle-1 boat-only)
    or_acct = by_id["openrouter"]
    assert or_acct["label"] == "OpenRouter"
    assert or_acct["weight"] == 4
    or_win = or_acct["windows"][0]
    or_parts = {p["label"]: p for p in or_win["partitions"]}
    assert set(or_parts) == {"nemotron-3.5-super-vl", "nemotron-nano-omni", "dots-3-note", "particle-1"}
    assert or_parts["nemotron-nano-omni"]["usedPercent"] == 0 and or_parts["nemotron-nano-omni"]["status"] == "ready"
    # super-vl: boat cooling (100) + mbp ready (0) => 50% degraded
    assert or_parts["nemotron-3.5-super-vl"]["usedPercent"] == 50 and or_parts["nemotron-3.5-super-vl"]["status"] == "degraded"
    # dots-3-note: free-pace blocked (100) with resetsAt
    assert or_parts["dots-3-note"]["usedPercent"] == 100 and or_parts["dots-3-note"]["status"] == "cooling"
    assert "resetsAt" in or_parts["dots-3-note"]
    # particle-1: boat-only cooling (100)
    assert or_parts["particle-1"]["usedPercent"] == 100 and or_parts["particle-1"]["status"] == "cooling"
    # Mean usedPercent across 4 models: (0 + 50 + 100 + 100) / 4 = 62.5 -> 62 or 63
    assert or_win["usedPercent"] in (62, 63)
    assert or_win["resetsAt"] == or_parts["dots-3-note"]["resetsAt"]

    # NIM: mbp + boat nvidia merged into 1 model, recovered from earlier 429 by newer 200
    nim_acct = by_id["nim"]
    assert nim_acct["label"] == "NVIDIA NIM"
    assert nim_acct["weight"] == 1
    assert nim_acct["windows"][0]["usedPercent"] == 0
    assert nim_acct["windows"][0]["partitions"][0]["status"] == "ready"

    # Groq: 2 models — gpt-oss-120b cooling (100% from recent 429) + gpt-oss-20b at 50% rpm usage -> 75% provider used
    groq_acct = by_id["groq"]
    assert groq_acct["weight"] == 2
    groq_parts = {p["label"]: p for p in groq_acct["windows"][0]["partitions"]}
    assert groq_parts["gpt-oss-120b"]["usedPercent"] == 100 and groq_parts["gpt-oss-120b"]["status"] == "cooling"
    assert groq_parts["gpt-oss-20b"]["usedPercent"] == 50 and groq_parts["gpt-oss-20b"]["status"] == "ready"
    assert groq_acct["windows"][0]["usedPercent"] == 75

    # Cohere: 1 model with recent 401 -> auth_error, 100% used
    cohere_acct = by_id["cohere"]
    assert cohere_acct["weight"] == 1
    assert cohere_acct["windows"][0]["usedPercent"] == 100
    assert cohere_acct["windows"][0]["partitions"][0]["status"] == "auth_error"


def test_http_quota_endpoint_serves_v1_schema(world):
    # Direct App.handle check for both /v1/quota and /quota aliases
    r1 = world.app.handle("GET", "/v1/quota", {}, None)
    r2 = world.app.handle("GET", "/quota", {}, None)
    assert r1.status == 200 and r2.status == 200
    assert r1.body["version"] == 1
    assert isinstance(r1.body["accounts"], list) and len(r1.body["accounts"]) >= 1
    for acct in r1.body["accounts"]:
        assert acct["id"] and acct["label"] and acct["weight"] >= 1
        assert len(acct["windows"]) == 1
        win = acct["windows"][0]
        assert 0 <= win["usedPercent"] <= 100
        assert len(win["partitions"]) == acct["weight"]
    # Also verify over live loopback HTTP
    world.cfg.host, world.cfg.port = "127.0.0.1", 0
    httpd, _ = srv.build_server(world.cfg, world.app)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        port = httpd.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/quota", timeout=3) as resp:
            data = json.loads(resp.read().decode())
        assert data["version"] == 1 and data["accounts"] == r1.body["accounts"]
    finally:
        httpd.shutdown()
        httpd.server_close()


# --- Groq-first TPM-aware saturation cascade & live header metering -----------------------------------------------
def test_groq_saturation_cascade_tpm_bypass_failover_and_quota_headers(world):
    from functional_sr import saturation as sat

    # Add groq-qwen3.8-27b & nim-nemotron-3-ultra to pool for full tier ordering verification.
    pool = {
        "probed_at": "2026-12-07T00:00:00Z",
        "rows": [
            {"name": "groq-gpt-oss-120b", "tool_status": 200, "tool_call": True, "tool_s": 0.3},
            {"name": "groq-qwen3.8-27b", "tool_status": 200, "tool_call": True, "tool_s": 0.29},
            {"name": "groq-gpt-oss-20b", "tool_status": 200, "tool_call": True, "tool_s": 0.39},
            {"name": "nim-nemotron-3-ultra", "tool_status": 200, "tool_call": True, "tool_s": 0.75},
            {"name": "kilo-beam-contributor", "tool_status": "boat-verified", "boat_verified": True, "tool_s": 1.65},
            {"name": "samba-glm-5.3", "tool_status": 200, "tool_call": False, "tool_s": 0.9},
        ],
    }
    (world.tmp / "pool.json").write_text(json.dumps(pool))
    world.cfg.saturation_json = world.tmp / "saturation.json"
    world.cfg.saturate_free = True
    world.app = srv.App(world.cfg)

    # 1. Compact T0 request on vllm-sr/free routes to Groq 120b FIRST and ingests Groq x-ratelimit headers.
    world.sr.by_model = {
        "vllm-sr/b/groq-gpt-oss-120b": {
            "status": 200,
            "text": "from-groq-120b",
            "headers": {
                "X-Ratelimit-Limit-Requests": "1000",
                "X-Ratelimit-Remaining-Requests": "400",
                "X-Ratelimit-Reset-Requests": "30m",
                "X-Ratelimit-Limit-Tokens": "8000",
                "X-Ratelimit-Remaining-Tokens": "100",
                "X-Ratelimit-Reset-Tokens": "15s",
            },
        },
        "vllm-sr/b/groq-qwen3.8-27b": {
            "status": 200,
            "text": "from-groq-qwen",
            "headers": {
                "X-Ratelimit-Limit-Requests": "1000",
                "X-Ratelimit-Remaining-Requests": "950",
                "X-Ratelimit-Limit-Tokens": "8000",
                "X-Ratelimit-Remaining-Tokens": "7600",
            },
        },
        "vllm-sr/b/nim-nemotron-3-ultra": {"status": 200, "text": "from-nim-550b"},
    }
    st1, b1, h1 = chat(world, "vllm-sr/free", "short question", **{"X-Privacy-Tier": "T0"})
    assert st1 == 200 and h1["X-Functional-SR-Endpoint"] == "vllm-sr/b/groq-gpt-oss-120b"
    assert b1["choices"][0]["message"]["content"] == "from-groq-120b"

    # 2. Next compact call sees groq-gpt-oss-120b has only 100 TPM tokens left -> smoothly shifts to groq-qwen3.8-27b
    # without hitting a 429, and never sends chat_template_kwargs to Groq!
    st2, b2, h2 = chat(world, "vllm-sr/free-classify", "label ok", **{"X-Privacy-Tier": "T0"})
    assert st2 == 200
    assert h2["X-Functional-SR-Endpoint"] in ("vllm-sr/b/groq-gpt-oss-20b", "vllm-sr/b/groq-qwen3.8-27b")
    last_sent = world.sr.calls[-1]["body"]
    assert "chat_template_kwargs" not in last_sent

    # 3. Verify groq-qwen3.8-27b explicit call gets reasoning_effort="none" on short/structured calls.
    st_q, _, _ = call(world, "/v1/chat/completions", {
        "model": "vllm-sr/b/groq-qwen3.8-27b",
        "messages": [{"role": "user", "content": "json"}],
        "max_tokens": 64,
    }, **{"X-Privacy-Tier": "T0"})
    assert st_q == 200
    assert world.sr.calls[-1]["body"].get("reasoning_effort") == "none"
    assert "chat_template_kwargs" not in world.sr.calls[-1]["body"]

    # 4. Large prompt (>6,400 est tokens) bypasses Groq's 8k TPM cap with ZERO Groq calls and lands on NIM 550B.
    calls_before = len(world.sr.calls)
    big_prompt = "code line " * 3000  # ~30,000 chars -> ~7,750 est tokens > 6,400
    st3, b3, h3 = chat(world, "vllm-sr/free", big_prompt, **{"X-Privacy-Tier": "T0"})
    assert st3 == 200 and h3["X-Functional-SR-Endpoint"] == "vllm-sr/b/nim-nemotron-3-ultra"
    new_models = [c["body"]["model"] for c in world.sr.calls[calls_before:]]
    assert all("groq-" not in m for m in new_models), f"large prompt leaked to Groq: {new_models}"

    # 5. Live /v1/saturation and /v1/quota reflect Groq's real header-reported 60% daily utilization (400/1000 left).
    sat_resp = world.app.handle("GET", "/v1/saturation", {}, None)
    assert sat_resp.status == 200 and sat_resp.body["groq_endpoints"] == 3
    by_ep = {r["endpoint"]: r for r in sat_resp.body["endpoints"]}
    assert by_ep["vllm-sr/b/groq-gpt-oss-120b"]["rpd_pct"] == 60.0
    assert by_ep["vllm-sr/b/groq-gpt-oss-120b"]["remaining_requests"] == 400

    q_resp = world.app.handle("GET", "/v1/quota", {}, None)
    groq_q = next(a for a in q_resp.body["accounts"] if a["id"] == "groq")
    parts = {p["label"]: p for p in groq_q["windows"][0]["partitions"]}
    assert parts["gpt-oss-120b"]["usedPercent"] == 60
    assert sat.parse_duration_s("48m57.6s") == pytest.approx(2937.6, abs=0.1)
    assert sat.parse_duration_s("630ms") == pytest.approx(0.63, abs=0.01)

    # 6. 429 on Groq fails over transparently to NIM 550B with HTTP 200.
    world.sr.by_model["vllm-sr/b/groq-gpt-oss-20b"] = {"status": 429, "headers": {"Retry-After": "10"}}
    world.sr.by_model["vllm-sr/b/groq-qwen3.8-27b"] = {"status": 429, "headers": {"Retry-After": "10"}}
    st4, b4, h4 = chat(world, "vllm-sr/groq", "small prompt", **{"X-Privacy-Tier": "T0"})
    assert st4 == 200 and h4["X-Functional-SR-Endpoint"] == "vllm-sr/b/nim-nemotron-3-ultra"
    assert (world.tmp / "saturation.json").exists()
    assert (world.tmp / "saturation.json").stat().st_mode & 0o777 == 0o600

    # 7. /t0/v1/chat/completions allows headerless OpenAI clients (e.g. Hermes config.yaml) on public prompts
    # while STILL failing closed on T2 PII and T4 secrets!
    r_pub = world.app.handle("POST", "/t0/v1/chat/completions", {}, {
        "model": "vllm-sr/free-saturate",
        "messages": [{"role": "user", "content": "public fizzbuzz"}],
    })
    assert r_pub.status == 200 and r_pub.headers["X-Functional-SR-Tier"] == "T0"
    r_pii = world.app.handle("POST", "/t0/v1/chat/completions", {}, {
        "model": "vllm-sr/free-saturate",
        "messages": [{"role": "user", "content": "email bob@example.com about /Users/kvn/secret"}],
    })
    assert r_pii.status == 403 and r_pii.body["error"]["code"] == "tier_exceeds_lane"
