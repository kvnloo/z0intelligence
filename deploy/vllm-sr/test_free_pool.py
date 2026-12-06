"""python3 -m pytest deploy/vllm-sr/test_free_pool.py"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import free_pool as fp  # noqa: E402
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_live_state(monkeypatch, tmp_path):
    # Tests render from the committed seed probe, never from this host's live re-probe or inventory.
    monkeypatch.setattr(fp, "POOL", tmp_path / "no-live-pool.json")
    monkeypatch.setattr(fp, "INVENTORY", tmp_path / "no-inventory")
    monkeypatch.setattr(fp, "CATALOGS", tmp_path / "no-catalogs.json")
    monkeypatch.setattr(fp, "BOAT", tmp_path / "no-boat.json")

GROQ_TPD = ("Rate limit reached for model `openai/gpt-oss-20b` in organization `org_x` service tier `on_demand` on "
            "tokens per day (TPD): Limit 200000, Used 199645, Requested 1234. Please try again in 7m12.5s.")


def _attempt_line(model, status, error, ts="2026-11-06T04:00:00.000"):
    rec = {"attempts": [{"attempt_id": f"{model}-{status}-{ts}", "model": model, "status_code": status, "error": error}]}
    return json.dumps({"ts": ts, "msg": "fallback_execution_complete", "execution_record": json.dumps(rec)})


def test_reset_parsing():
    assert fp.reset_after(GROQ_TPD, 0) == 432.5
    assert fp.reset_after("Please try again in 1h2m3s", 0) == 3723
    assert fp.reset_after("try again in 250ms", 0) == 0.25
    assert fp.reset_after('{"code":"PROMOTION_MODEL_LIMIT_REACHED"}', 0) == 3600
    assert fp.reset_after('"X-RateLimit-Reset":"1793990000000"', 1793980000) == 10000
    assert fp.reset_after("high demand, try later", 0) == 60


def test_buckets_share_accounts_but_not_groq_models():
    assert fp.bucket("or-nemotron-3-ultra") == fp.bucket("or-dots-3-note") == "openrouter"
    assert fp.bucket("groq-gpt-oss-20b") != fp.bucket("groq-qwen3.8-27b")


def test_429_blocks_only_that_groq_model_until_its_reset():
    st = {"events": [], "blocked": {}}
    now = 1793937600.0  # 2026-11-06T04:00:00Z
    fp.ingest(st, [_attempt_line("groq-gpt-oss-20b", 429, GROQ_TPD)], now)
    fp.assess(st, now)
    assert st["blocked"]["groq-gpt-oss-20b"]["until"] == now + 432.5
    assert "groq-qwen3.8-27b" not in st["blocked"]


def test_preemptive_block_at_95pct_of_daily_requests():
    now = 1_800_000_000.0
    st = {"events": [[now - 3000 + i, "openrouter", 10] for i in range(950)], "blocked": {}}
    fp.assess(st, now)
    b = st["blocked"]["openrouter"]
    assert "pre-emptive" in b["why"] and b["until"] > now + 80000


def test_long_blocks_exclude_every_backend_in_the_bucket():
    now = 1_800_000_000.0
    st = {"blocked": {"openrouter": {"until": now + 5000, "why": ""}, "nim": {"until": now + 30, "why": ""}}}
    ex = fp.excluded(st, now)
    assert ex and all(b.startswith("or-") for b in ex)  # NIM's 30 s block stays with the router's own fallback


def test_alive_rejects_quota_dead_429_and_slow_backends():
    import free_pool as f
    assert f.alive({"tool_call": True, "tool_s": 1.0})
    assert not f.alive({"tool_call": True, "tool_s": 55.0})
    assert f.alive({"tool_status": 429, "error": "rate limit exceeded, retry after 20s"})
    assert not f.alive({"tool_status": 429, "error": '{"code":"1113","message":"Insufficient balance or no resource package. Please recharge"}'})
    assert not f.alive({"tool_status": 429, "error": '{"code":"PROMOTION_MODEL_LIMIT_REACHED"}'})
    assert not f.alive({"tool_status": 402, "error": "payment required"})


def test_weights_spread_by_bucket_capacity_and_eval():
    # Owner: all free models in parallel within their limits; best model for the job.
    refs = [{"model": m} for m in ("nim-a", "nim-b", "groq-gpt-oss-20b", "or-x", "samba-y", "nim-weak")]
    q = {"nim-a": 1.0, "nim-b": 1.0, "groq-gpt-oss-20b": 1.0, "or-x": 1.0, "samba-y": 1.0, "nim-weak": 0.3}
    w = {r["model"]: r.get("weight", 0) for r in fp.weigh(refs, q.get)}
    assert w["nim-a"] == w["nim-b"] == 20      # NIM's 40 rpm account bucket split over its two good models
    assert w["groq-gpt-oss-20b"] == 30         # Groq limits are per model
    assert w["or-x"] == 20
    assert w["samba-y"] == 0 and w["nim-weak"] == 0   # no published limit / below the eval floor: fallback only
    assert [r["model"] for r in fp.weigh(refs, q.get)] == [r["model"] for r in refs]  # fallback order kept


def test_free_entrypoint_routes_task_keywords_to_family_decisions(monkeypatch):
    import yaml, tempfile
    # Hermetic: every candidate evaluated equally (profiles/results.jsonl is local, not in git).
    v = {"quality_hard": 0.8, "reliability": 1.0, "family_acc": {f: 0.8 for f in fp.FAMILIES}}
    monkeypatch.setattr(fp, "eval_scores", lambda: {c[3].split("/")[-1].removesuffix(":free"): v for c in fp.CANDIDATES})
    out = Path(tempfile.mkdtemp()) / "c.yaml"
    fp.render(out=out)
    c = yaml.safe_load(out.read_text())
    names = {d["name"]: d for d in c["routing"]["decisions"]}
    assert {"auto-classify", "auto-extract", "auto-format", "auto-verify", "free-quality"} <= set(names)
    assert names["auto-verify"]["rules"]["conditions"] == [{"type": "keyword", "name": "task_verify"}]
    assert all(d["algorithm"]["type"] == "random" for d in names.values())
    assert sum(1 for r in names["free-quality"]["modelRefs"] if r.get("weight")) >= 4  # spread, not one model


def test_audit_flags_failures_and_one_model_doing_everything():
    def rec(first, status=""):
        return json.dumps({"msg": "fallback_execution_complete", "execution_record": json.dumps(
            {"decision_name": "free-quality", "visited_models": [first], "final_status": status})})
    assert fp.audit([rec("nim-a")] * 30)["ok"] is False                      # R1: one bucket took it all
    assert fp.audit([rec("nim-a"), rec("groq-gpt-oss-20b", "candidates_exhausted")])["ok"] is False  # R2
    assert fp.audit([rec("nim-a")] * 12 + [rec("groq-gpt-oss-20b")] * 10 + [rec("or-x", "succeeded")] * 5)["ok"]


def test_every_free_model_and_backend_gets_its_own_entrypoint():
    # Owner 11-15: specific endpoints for each free model, so a caller can pin lanes to models.
    import yaml, tempfile
    out = Path(tempfile.mkdtemp()) / "c.yaml"
    fp.render(out=out)
    c = yaml.safe_load(out.read_text())
    eps = {n: e["recipe"] for e in c["entrypoints"] for n in e["model_names"]}
    recipes = {r["name"]: r["routing"]["decisions"][0] for r in c["recipes"]}
    assert {"vllm-sr/free", "vllm-sr/auto", "vllm-sr/turbo", "vllm-sr/free-verify"} <= set(eps)  # clients keep working
    backends = [m["name"] for m in c["providers"]["models"]]
    for b in backends:                                   # pinned: exactly this backend, never another one
        d = recipes[eps[f"vllm-sr/b/{b}"]]
        assert [r["model"] for r in d["modelRefs"]] == [b] and d["fallback"]["enabled"] is False
    for b in backends:                                   # per model: every host of that model, and only those
        d = recipes[eps[f"vllm-sr/m/{fp.model_key(b)}"]]
        assert b in [r["model"] for r in d["modelRefs"]]
        assert {fp.model_key(r["model"]) for r in d["modelRefs"]} == {fp.model_key(b)}
    assert len({fp.model_key(b) for b in backends}) < len(backends)  # some model has several hosts to fall over to


def test_every_backend_has_a_rate_limit_row():
    # A backend with no limits row gets no rpm cap, so the lane planner silently gives it zero lanes.
    import yaml
    c = yaml.safe_load((fp.HERE / "config.yaml").read_text())
    missing = [m["name"] for m in c["providers"]["models"] if not fp.limits(fp.bucket(m["name"])).get("req", {}).get(fp.MIN)]
    assert not missing, f"add these to limits.json: {missing}"


def test_daily_cap_bounds_rpm_headroom():
    # 18 of 20 requests used today: 20 rpm free this minute is really 2 requests until reset.
    cfg = {"providers": {"models": [{"name": "samba-glm-5.3"}]}, "entrypoints": []}
    st = {"usage": {"samba-glm-5.3": {"req_60s": "0/20", "req_86400s": "18/20"}}}
    h = fp.inventory(cfg, st)["models"][0]["hosts"][0]
    assert h["headroom_rpm"] == 2 and h["caps"]["rpd"] == 20 and h["left"]["rpd"] == 2


def _inv():
    m = lambda key, q, hosts: {"model": key, "endpoint": f"vllm-sr/m/{key}", "quality": {"quality": q, "reason": q},
                               "hosts": hosts, "headroom_rpm": sum(h["headroom_rpm"] or 0 for h in hosts)}
    h = lambda b, rpm, blocked=False: {"backend": b, "endpoint": f"vllm-sr/b/{b}", "bucket": fp.bucket(b),
                                       "headroom_rpm": 0 if blocked else rpm, "blocked": blocked}
    return {"models": [m("best", 0.9, [h("nim-best", 5), h("or-best", 20)]), m("good", 0.8, [h("groq-good", 30)]),
                       m("capped", 1.0, [h("groq-capped", 30, blocked=True)]), m("meh", 0.75, [h("nim-meh", 5)])]}


def test_lane_plan_spreads_lanes_over_best_models_with_headroom():
    p = fp.plan_lanes(_inv(), lanes=6, models=2)
    assert len(p["lanes"]) == 6
    assert {l["endpoint"] for l in p["lanes"]} == {"vllm-sr/m/best", "vllm-sr/m/good"}  # capped model never planned
    per = {e: sum(1 for l in p["lanes"] if l["endpoint"] == e) for e in ("vllm-sr/m/best", "vllm-sr/m/good")}
    assert per["vllm-sr/m/good"] >= per["vllm-sr/m/best"] - 1  # lanes follow headroom (30 vs 25 rpm)
    for l in p["lanes"]:                                         # lane budgets never exceed the model's headroom
        assert l["rpm_budget"] <= {"vllm-sr/m/best": 25, "vllm-sr/m/good": 30}[l["endpoint"]] / per[l["endpoint"]] + 1e-9


def test_pinned_lane_plan_uses_single_backends_and_warns_when_short():
    p = fp.plan_lanes(_inv(), lanes=4, models=1, pinned=True)
    assert {l["endpoint"] for l in p["lanes"]} <= {"vllm-sr/b/nim-best", "vllm-sr/b/or-best"}
    assert all(l["model"] == "best" for l in p["lanes"])
    short = fp.plan_lanes(_inv(), lanes=200, models=9)
    assert short["warnings"] and len(short["lanes"]) == 200


def test_cascade_moves_on_from_any_backend_error():
    # One backend's 403 (Cloudflare 1010), 401/402 (key/balance), 404 (model gone) or 400 (context too long)
    # says nothing about the next backend, so sr:free must try it instead of failing the request.
    codes = set(fp._cascade("x", [{"model": "a"}, {"model": "b"}])["fallback"]["retryable_status_codes"])
    assert {400, 401, 402, 403, 404, 408, 413, 422, 429, 500, 502, 503, 504} <= codes


def test_payment_required_blocks_backend_as_not_free():
    # Owner: never call a backend free unless it is proven free; a 402 must not keep getting lanes.
    rec = {"attempts": [{"attempt_id": "x1", "model": "samba-glm-5.3", "status_code": 402, "error": "Payment Required"}]}
    line = json.dumps({"msg": "fallback_execution_complete", "ts": "2026-11-16T00:33:13.205",
                       "request_id": "r1", "execution_record": json.dumps(rec)})
    st = {"events": [], "blocked": {}}
    fp.ingest(st, [line], now=1_800_000_000)
    blk, (ts, b, _) = st["blocked"]["samba-glm-5.3"], st["events"][-1]
    assert b == "samba-glm-5.3" and "402" in blk["why"]
    assert blk["until"] - ts >= fp.EXCLUDE_S  # long enough that free-pace pulls it from the cascade


def test_undecodable_402_still_blocks_backend():
    # Live 11-15: SambaNova's 402 body failed the router's decoder, so its execution_record had attempts: null and
    # the status only appeared on a separate neutral_transport_error_decode_failed line (logged after it).
    rec = {"request_id": "r2", "decision_name": "m-glm-5.3", "initial_model": "samba-glm-5.3", "attempts": None}
    lines = [json.dumps({"msg": "fallback_execution_complete", "ts": "2026-11-16T00:33:13.205", "request_id": "r2",
                         "execution_record": json.dumps(rec)}),
             json.dumps({"msg": "neutral_transport_error_decode_failed", "ts": "2026-11-16T00:33:13.206",
                         "request_id": "r2", "status": 402})]
    st = {"events": [], "blocked": {}}
    fp.ingest(st, lines, now=1_800_000_000)
    assert "402" in st["blocked"]["samba-glm-5.3"]["why"]


def test_undecodable_402_on_pinned_endpoint_blocks_backend():
    # b/ endpoints have fallback off: the router writes only routing_decision + decode_failed, no execution_record.
    lines = [json.dumps({"msg": "routing_decision", "request_id": "r3", "selected_model": "samba-glm-5.3"}),
             json.dumps({"msg": "neutral_transport_error_decode_failed", "request_id": "r3", "status": 402})]
    st = {"events": [], "blocked": {}}
    fp.ingest(st, lines, now=1_800_000_000)
    assert "402" in st["blocked"]["samba-glm-5.3"]["why"]
    fp.ingest(st, lines, now=1_800_000_060)  # re-read log window: counted once
    assert sum(1 for e in st["events"] if e[1] == "samba-glm-5.3") == 1


def _inventory(tmp_path, models):
    d = tmp_path / "inv"
    d.mkdir()
    (d / "2026-11-15.json").write_text(json.dumps({"providers": {"openrouter": {"models": models}}}))
    return d


def test_new_free_models_join_the_router_without_a_code_edit(tmp_path, monkeypatch):
    # Owner 11-15: autoscale across ALL free models; a model that turns free must not wait for a hand edit.
    monkeypatch.setattr(fp, "INVENTORY", _inventory(tmp_path, [
        {"id": "acme/new-1:free", "class": "free", "context_length": 65536},
        {"id": "acme/paid-1", "class": "paid"},
        {"id": "google/gemma-4-31b-it:free", "class": "free"},          # no-Google owner rule
        {"id": "openai/gpt-5.5:free", "class": "free"},                 # closed models have their own routes
        {"id": "nvidia/nemotron-3-ultra-550b-a55b:free", "class": "free"},  # already a candidate
    ]))
    fp.CATALOGS.write_text(json.dumps({"nim": ["acme/nim-chat-2", "nvidia/nemotron-3.5-embed-8b", "openai/gpt-oss-20b"]}))
    assert [c[0] for c in fp.discovered()] == ["or-new-1", "kilo-new-1", "nim-nim-chat-2"]  # embed and known ids skipped
    assert {c[3] for c in fp.discovered()} == {"acme/new-1:free", "acme/nim-chat-2"}
    seed = json.loads((fp.HERE / "pool.json").read_text())
    seed["rows"].append({"name": "or-new-1", "tool_call": True, "tool_s": 2.0, "max_ok_tokens": 30000})
    fp.POOL.write_text(json.dumps(seed))
    import yaml
    out = tmp_path / "c.yaml"
    fp.render(out=out)
    c = yaml.safe_load(out.read_text())
    assert "or-new-1" in [m["name"] for m in c["providers"]["models"]]
    assert "vllm-sr/m/new-1" in {n for e in c["entrypoints"] for n in e["model_names"]}


def test_reprobe_skips_blocked_backends_and_reuses_known_context(tmp_path, monkeypatch):
    # Never poll an exhausted provider (owner rule); a known context window is not re-measured with 100K prompts.
    now = 1_800_000_000.0
    fp.POOL.write_text(json.dumps({"rows": [{"name": "groq-gpt-oss-20b", "tool_call": True, "max_ok_tokens": 30000, "ctx_100000": 413},
                                            {"name": "samba-glm-5.3", "tool_status": 402}]}))
    calls = []
    monkeypatch.setattr(fp, "probe", lambda c, sizes=True: calls.append((c[0], sizes)) or {"name": c[0], "tool_call": True, "tool_s": 1.0})
    rows = fp.reprobe({"blocked": {"samba-glm-5.3": {"until": now + 3600, "why": "402"}}}, now,
                      cands=[c for c in fp.CANDIDATES if c[0] in ("groq-gpt-oss-20b", "samba-glm-5.3", "nim-kimi-k2.6")])
    assert ("groq-gpt-oss-20b", False) in calls and ("nim-kimi-k2.6", True) in calls
    assert "samba-glm-5.3" not in [n for n, _ in calls]
    by = {r["name"]: r for r in rows}
    assert by["samba-glm-5.3"]["tool_status"] == 402 and by["groq-gpt-oss-20b"]["max_ok_tokens"] == 30000
    monkeypatch.setattr(fp, "probe", lambda c, sizes=True: {"name": c[0], "tool_status": "no-key"})
    rows = fp.reprobe({}, now, cands=[c for c in fp.CANDIDATES if c[0] == "groq-gpt-oss-20b"])
    assert fp.alive(rows[0])  # a prober without the key never drops a working backend


def test_a_rate_limited_size_probe_never_caps_context(tmp_path, monkeypatch):
    # nim-step-5-preview got 429 at the 30K size probe and was capped at 6K, so the router 422'd every Hermes turn.
    now = 1_800_000_000.0
    hit = {"name": "nim-step-5-preview", "tool_call": True, "tool_s": 1.0, "max_ok_tokens": 6000, "ctx_30000": 429}
    small = {"name": "groq-gpt-oss-20b", "tool_call": True, "tool_s": 1.0, "max_ok_tokens": 6000, "ctx_30000": 413}
    assert fp.ctx_open(hit) and not fp.ctx_open(small)  # 413 is a real size limit, 429 says nothing about size
    fp.POOL.write_text(json.dumps({"rows": [hit, small]}))
    calls = []
    monkeypatch.setattr(fp, "probe", lambda c, sizes=True: calls.append((c[0], sizes)) or {"name": c[0], "tool_call": True, "tool_s": 1.0})
    fp.reprobe({}, now, cands=[c for c in fp.CANDIDATES if c[0] in ("nim-step-5-preview", "groq-gpt-oss-20b")])
    assert ("nim-step-5-preview", True) in calls and ("groq-gpt-oss-20b", False) in calls  # re-measure only the unmeasured
    assert not fp.ctx_open({"name": "x", "tool_call": True, "ctx_6000": 429})  # nothing measured: keep the small default
    fp.POOL.write_text(json.dumps({"rows": [small]}))
    rows = fp.reprobe({}, now, cands=[c for c in fp.CANDIDATES if c[0] == "groq-gpt-oss-20b"])
    assert rows[0]["ctx_30000"] == 413  # a reused cap keeps the evidence it was measured with
    # 11-16 live: nim-step-5-preview sat at 6K with no ctx_* status left, so nothing ever re-measured it.
    bare = {"name": "nim-step-5-preview", "tool_call": True, "tool_s": 1.0, "max_ok_tokens": 6000}
    assert fp.ctx_open(bare) and not fp.ctx_open(dict(bare, max_ok_tokens=100000))
    assert not fp.ctx_open(dict(bare, max_ok_tokens=30000, ctx_100000=400))  # a size error at 100K proves 30K


def test_pace_refuses_a_reprobe_that_kills_half_the_pool(monkeypatch):
    # 11-15 live: a prober without keys marked 36 of 43 backends dead and shrank the router to 7. Never again.
    st_file = fp.POOL.parent / "free-pace.json"
    monkeypatch.setattr(fp, "OUT", st_file)
    monkeypatch.setattr(fp, "STATE", fp.POOL.parent)
    monkeypatch.setattr(fp, "pod_log", lambda s: [])
    monkeypatch.setattr(fp, "reprobe", lambda st, now: [{"name": "groq-gpt-oss-20b", "tool_call": True, "tool_s": 1.0}])
    deploys = []
    monkeypatch.setattr(fp, "render", lambda **k: deploys.append(k))
    monkeypatch.setattr(fp.subprocess, "run", lambda *a, **k: deploys.append(a))
    monkeypatch.setattr(sys, "argv", ["free_pool.py", "pace"])
    st_file.write_text(json.dumps({"pool": sorted(n for n, r in fp.pool_rows().items() if fp.alive(r))}))
    fp.pace()
    assert not deploys and not fp.POOL.exists()


def test_scout_queues_only_unseen_providers():
    queue = [{"domain": "openrouter.ai", "state": "done"}]
    found = [{"domain": "openrouter.ai", "status": "open_catalog"},
             {"domain": "newfree.ai", "status": "open_catalog", "base_url": "https://api.newfree.ai/v1", "lists": 3,
              "free_ids": ["a/b:free", "google/gemma-x:free"]},
             {"domain": "keyed.ai", "status": "needs_key", "lists": 2},
             {"domain": "dead.ai", "status": "unreachable"},
             {"domain": "gemini.google.com", "status": "needs_key"},
             {"domain": "nvidia.com", "status": "open_catalog"}]                   # already on the router
    new = fp.merge_scan(queue, found, "20261115")
    assert [(r["domain"], r["free_models"], r["keyless"], r["state"]) for r in new] == [
        ("newfree.ai", 1, True, "todo"), ("keyed.ai", 0, False, "todo"), ("nvidia.com", 0, True, "routed")]


def test_pace_retries_a_failed_deploy_next_minute(monkeypatch):
    # 11-15 live: helm timed out after a re-probe grew the pool, and nothing retried for 6 h.
    monkeypatch.setattr(fp, "OUT", fp.POOL.parent / "free-pace.json")
    monkeypatch.setattr(fp, "STATE", fp.POOL.parent)
    monkeypatch.setattr(fp, "pod_log", lambda s: [])
    monkeypatch.setattr(fp, "render", lambda **k: None)
    rcs = [1, 0]

    class R:
        def __init__(self):
            self.returncode, self.stdout, self.stderr = rcs.pop(0), "", ""
    monkeypatch.setattr(fp.subprocess, "run", lambda *a, **k: R())
    monkeypatch.setattr(sys, "argv", ["free_pool.py", "pace"])
    fp.POOL.write_text(json.dumps({"rows": [{"name": "groq-gpt-oss-20b", "tool_call": True, "tool_s": 1.0}]}))
    fp.OUT.write_text(json.dumps({"probed_at": 1e12, "pool": []}))
    fp.pace()
    assert json.loads(fp.OUT.read_text())["pool"] == []           # failed: not recorded as deployed
    fp.pace()
    assert json.loads(fp.OUT.read_text())["pool"] == ["groq-gpt-oss-20b"] and not rcs


def test_pace_redeploys_when_a_reprobe_only_resizes_a_card(monkeypatch):
    # 11-16: a 429 had carded step-5-preview at 6K; the fixed re-probe re-sized it, but the alive set was
    # unchanged, so pace never redeployed and the router kept answering 422 context_length_exceeded.
    monkeypatch.setattr(fp, "OUT", fp.POOL.parent / "free-pace.json")
    monkeypatch.setattr(fp, "STATE", fp.POOL.parent)
    monkeypatch.setattr(fp, "pod_log", lambda s: [])
    monkeypatch.setattr(fp, "render", lambda **k: None)
    deploys = []

    class R:
        returncode, stdout, stderr = 0, "", ""
    monkeypatch.setattr(fp.subprocess, "run", lambda *a, **k: deploys.append(a) or R())
    monkeypatch.setattr(sys, "argv", ["free_pool.py", "pace"])
    row = {"name": "groq-gpt-oss-20b", "tool_call": True, "tool_s": 1.0, "max_ok_tokens": 6000}
    fp.POOL.write_text(json.dumps({"rows": [row]}))
    fp.OUT.write_text(json.dumps({"probed_at": 1e12, "pool": ["groq-gpt-oss-20b"], "excluded": []}))
    fp.pace()
    assert not deploys                                              # nothing changed: no deploy
    fp.POOL.write_text(json.dumps({"rows": [dict(row, max_ok_tokens=131072)]}))
    fp.pace()
    assert len(deploys) == 1 and json.loads(fp.OUT.read_text())["cards"] == {"groq-gpt-oss-20b": 131072}
    fp.pace()
    assert len(deploys) == 1                                        # deployed state recorded: no repeat


def test_no_decision_exceeds_the_routers_32_candidate_limit(tmp_path):
    # 11-15 live: autoscale grew the pool to 38 and the router crash-looped on "exceeding ... limit of 32".
    import yaml
    seed = json.loads((fp.HERE / "pool.json").read_text())
    rows = {r["name"]: r for r in seed["rows"]}
    for c in fp.CANDIDATES:
        rows[c[0]] = {"name": c[0], "tool_call": True, "tool_s": 1.0, "max_ok_tokens": 30000}
    fp.POOL.write_text(json.dumps({"rows": list(rows.values())}))
    out = tmp_path / "c.yaml"
    fp.render(out=out)
    c = yaml.safe_load(out.read_text())
    decisions = c["routing"]["decisions"] + [d for r in c["recipes"] for d in r["routing"]["decisions"]]
    assert len(c["providers"]["models"]) > fp.MAX_REFS
    assert max(len(d["modelRefs"]) for d in decisions) <= fp.MAX_REFS
    assert all(d["fallback"]["max_attempts"] <= fp.MAX_REFS for d in decisions if d["fallback"]["enabled"])
def test_capability_joins_hermes_and_ledger(tmp_path):
    led = tmp_path / "cap.jsonl"
    led.write_text("\n".join([
        json.dumps({"model": "glm-5.3-flash", "source": "bench-round1", "score0to1": 0.5, "n": 20, "date": "2026-11-12"}),
        json.dumps({"model": "newmodel", "source": "gepa-openusd", "score0to1": 0.8, "n": 2, "date": "2026-11-13"}),
        "not json", json.dumps({"model": "bad", "source": "x", "score0to1": 7, "n": 3, "date": "d"})]))
    cap = fp.capability(led)
    assert cap["glm-5.3-flash"]["source"] == "bench-round1"  # more trials beats the index
    assert cap["deepseek-v4.1-flash"]["source"] == "hermes-index"
    assert cap["deepseek-v4.1-flash"]["date"] == fp.HERMES_DATE
    assert "bad" not in cap and cap["newmodel"]["n"] == 2
    assert fp.capability(tmp_path / "missing.jsonl").keys() == fp.HERMES_INDEX.keys()


def test_cap_quality_is_real_score_times_confidence_not_a_fill_in():
    cap = fp.capability(Path("/nonexistent"))
    assert abs(fp.cap_quality("deepseek-v4.1-flash", cap) - 0.3691 * 4 / (4 + fp.CONF_K)) < 1e-9
    assert fp.cap_quality("deepseek-v4.1-flash", cap) > fp.cap_quality("glm-5.3-flash", cap) > \
        fp.cap_quality("nemotron-3.5-super-vl", cap)
    assert fp.cap_quality("unknown", cap) == 0
    cap["m"] = {"score0to1": 0.5, "conf": 0.9}
    cap["n"] = {"score0to1": 0.5, "conf": 0.3}
    assert fp.cap_quality("m", cap) > fp.cap_quality("n", cap)  # same score, more evidence wins


def test_rank_is_best_first_with_source_and_keeps_all_backends():
    r = fp.rank(fp.capability(Path("/nonexistent")))
    assert len(r) == len(fp.CANDIDATES)
    scored = [o for o in r if o["score"] is not None]
    assert scored and r[:len(scored)] == scored
    assert [o["score"] for o in scored] == sorted((o["score"] for o in scored), reverse=True)
    assert all(o["source"] == "hermes-index" and o["date"] for o in scored)
    assert all(o["source"] is None for o in r[len(scored):])


def test_weigh_gives_scored_models_weight_below_the_eval_floor(monkeypatch):
    refs = [{"model": "nim-a"}]
    monkeypatch.setattr(fp, "limits", lambda b: {"req": {fp.MIN: 10}})
    assert "weight" not in fp.weigh(refs, lambda m: 0.25)[0]
    assert fp.weigh(refs, lambda m: 0.25, lambda m: True)[0]["weight"] > 0


def test_rank_cli_json():
    import subprocess
    out = subprocess.run([sys.executable, str(Path(fp.__file__)), "rank", "--json"],
                         capture_output=True, text=True, check=True)
    rows = json.loads(out.stdout)
    assert rows[0]["source"] and set(rows[0]) == {"backend", "model", "score", "source", "n", "date"}


def test_429_on_one_openrouter_model_cools_that_model_not_openrouter():
    # 12-01: a 429 on one free OpenRouter model made an agent drop OpenRouter with ~20 free models untried.
    # A 429 cools down that model; the provider is exhausted only when every one of its models is cooling.
    now = 1793937600.0  # 2026-11-06T04:00:00Z
    st = {"events": [], "blocked": {}}
    fp.ingest(st, [_attempt_line("or-dots-3-note", 429, "Rate limit exceeded. Please try again in 2h0m0s")], now)
    fp.assess(st, now)
    assert "openrouter" not in st["blocked"] and st["blocked"]["or-dots-3-note"]["until"] == now + 7200
    assert fp.cooling("or-dots-3-note", st, now) and not fp.cooling("or-nemotron-3-ultra", st, now)
    assert fp.excluded(st, now) == ["or-dots-3-note"]  # every other or-* backend stays in the router
    ors = [c[0] for c in fp.CANDIDATES if c[0].startswith("or-")]
    assert len(ors) > 2 and not fp.provider_exhausted("openrouter", st, now, ors)
    for n in ors:
        st["blocked"][n] = {"until": now + 600, "why": "429"}
    assert fp.provider_exhausted("openrouter", st, now, ors)
    # the reprobe keeps polling every OpenRouter model that is not itself cooling
    st = {"blocked": {"or-dots-3-note": {"until": now + 7200, "why": "429"}}}
    assert [c[0] for c in fp.CANDIDATES if c[0].startswith("or-") and not fp.cooling(c[0], st, now)] == ors[:ors.index("or-dots-3-note")] + ors[ors.index("or-dots-3-note") + 1:]


def test_no_balance_still_blocks_the_whole_account():
    now = 1793937600.0
    st = {"events": [], "blocked": {}}
    fp.ingest(st, [_attempt_line("zai-glm-5.3-flash", 429, '{"code":"1113","message":"Insufficient balance or no resource package. Please recharge"}')], now)
    assert "zai" in st["blocked"] and fp.cooling("zai-glm-5.3-flash", st, now)


def test_keyless_hosts_get_no_authorization_header(monkeypatch):
    # 12-01: OVH answered 403 to "Bearer anonymous"; the same call with no Authorization header answers 200.
    seen = {}

    class R:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"choices": []}'
    monkeypatch.setattr(fp.urllib.request, "urlopen", lambda req, timeout=0: seen.update(h=dict(req.header_items())) or R())
    monkeypatch.setattr(fp.json, "load", lambda r: {"choices": []})
    fp.call(fp.OVH, fp.ANON, "gpt-oss-120b", {"messages": []})
    assert "Authorization" not in seen["h"]
    monkeypatch.setenv("GROQ_API_KEY", "x")
    fp.call(fp.GROQ, "GROQ_API_KEY", "openai/gpt-oss-20b", {"messages": []})
    assert seen["h"]["Authorization"] == "Bearer x"
    assert fp.CLOSED.search("claude-opus-5-5") and not fp.CLOSED.search("gpt-oss:120b")


def _fake_provider():
    """Local OpenAI-style host: ok-*, rl (one 429 with Retry-After 1, then 200), yearly (429, Retry-After 9e6), gone."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = {"rl": 0, "inflight": 0, "peak": 0}
    lock = threading.Lock()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            m = body["model"]
            with lock:
                seen["inflight"] += 1; seen["peak"] = max(seen["peak"], seen["inflight"])
            __import__("time").sleep(0.2)
            with lock:
                seen["inflight"] -= 1
            if m == "rl" and seen["rl"] == 0 or m == "yearly":
                seen["rl"] += m == "rl"
                code, out, hdr = 429, b'{"message":"API rate limit exceeded"}', {"Retry-After": "1" if m == "rl" else "9000000"}
            elif m == "gone":
                code, out, hdr = 410, b'{"detail":"has reached its end of life"}', {}
            else:
                code, hdr = 200, {}
                out = json.dumps({"choices": [{"message": {"content": "PONG"}}]}).encode()
            self.send_response(code)
            for k, v in hdr.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)

    ThreadingHTTPServer.request_queue_size = 64  # default 5: macOS drops the SYNs of a 15-wide burst and the peak reads 6
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}", seen


def test_broadcast_sends_one_prompt_to_every_model_at_once():
    srv, base, seen = _fake_provider()
    try:
        cands = [(f"t-ok{i}", base, fp.ANON, f"ok{i}", 1000) for i in range(12)]
        cands += [("t-rl", base, fp.ANON, "rl", 1000), ("t-yearly", base, fp.ANON, "yearly", 1000),
                  ("t-gone", base, fp.ANON, "gone", 1000), ("t-cool", base, fp.ANON, "ok-cool", 1000)]
        st = {"blocked": {"t-cool": {"until": 4e12, "why": "429"}}}
        r = fp.broadcast("ping", cands, st=st, timeout=10, deadline_s=30)
        rows = {o["name"]: o for o in r["rows"]}
        assert r["sent"] == 15 and r["skipped_cooling"] == 1
        assert seen["peak"] >= 12                                   # all in flight together, not first-n
        assert r["answered"] == 13                                  # 12 ok + rl after its 1 s reset
        assert rows["t-rl"]["ok"] and rows["t-rl"]["attempt"] == 1
        assert not rows["t-yearly"]["ok"] and rows["t-yearly"]["cooling_s"] >= 9000000   # header reset honoured, no retry
        assert st["blocked"]["t-yearly"]["until"] > st["blocked"]["t-rl"]["until"]       # cools that model only
        assert rows["t-gone"].get("gone") and rows["t-cool"]["status"] == "cooling"
    finally:
        srv.shutdown()


def _turbo_refs(cfg):
    return [r for r in cfg["recipes"] if r["name"] == "turbo"][0]["routing"]["decisions"][0]["modelRefs"]


def test_turbo_weights_prioritize_fast_backends_without_local_eval_file(tmp_path, monkeypatch):
    # 12-06 regression: without untracked profiles/results.jsonl on Studio/mbp, qual("quality") returned 0 for
    # sub-400ms Groq hosts and turbo first-drew nim-step-5-preview (2.5s tool / 6.34s Boat p50 -> 10-18s live TTFT).
    import yaml
    monkeypatch.setattr(fp, "eval_scores", lambda: {})
    seed = {r["name"]: dict(r) for r in json.loads((fp.HERE / "pool.json").read_text())["rows"]}
    seed["nim-step-5-preview"]["boat"] = {"quality_hard": 1.0, "reliability": 1.0, "total_p50": 6.34}
    seed["or-nemotron-3.5-super-vl"]["boat"] = {"quality_hard": 1.0, "reliability": 1.0, "total_p50": 2.46}
    seed["nim-nemotron-3-ultra"]["boat"] = {"quality_hard": 1.0, "reliability": 1.0, "total_p50": 7.66}
    out = tmp_path / "c.yaml"
    fp.render(out=out, pool=seed)
    cfg = yaml.safe_load(out.read_text())

    turbo = {r["model"]: r.get("weight", 0) for r in _turbo_refs(cfg)}
    first_draw = {m for m, w in turbo.items() if w > 0}
    assert first_draw == {"groq-qwen3.8-27b", "groq-gpt-oss-120b", "groq-gpt-oss-20b"}
    assert turbo["groq-qwen3.8-27b"] > turbo["groq-gpt-oss-120b"] > turbo["groq-gpt-oss-20b"] > 0
    assert turbo["nim-step-5-preview"] == 0 and turbo["or-nemotron-3.5-super-vl"] == 0
    assert turbo["cohere-command-a-plus"] == 0

    # Boat eval rows also give free-quality real spread instead of collapsing onto HERMES_INDEX-only models.
    fq = {r["model"]: r.get("weight", 0) for d in cfg["routing"]["decisions"]
          if d["name"] == "free-quality" for r in d["modelRefs"]}
    assert fq["nim-step-5-preview"] > 0 and fq["nim-nemotron-3-ultra"] > 0 and fq["or-nemotron-3.5-super-vl"] > 0


def test_turbo_excludes_fast_backend_with_poor_quality_or_slow_boat_p50(tmp_path, monkeypatch):
    import yaml
    monkeypatch.setattr(fp, "eval_scores", lambda: {
        "gpt-oss-20b": {"quality_hard": 0.5, "reliability": 1.0, "family_acc": {}},
    })
    seed = {r["name"]: dict(r) for r in json.loads((fp.HERE / "pool.json").read_text())["rows"]}
    # Fast tool probe, but Boat proved low quality or slow full completion: must not take turbo first draw.
    seed["groq-qwen3.8-27b"]["boat"] = {"quality_hard": 0.4, "reliability": 1.0, "total_p50": 0.9}
    seed["groq-gpt-oss-120b"]["boat"] = {"quality_hard": 1.0, "reliability": 1.0, "total_p50": 3.5}
    seed["nim-step-5-preview"]["boat"] = {"quality_hard": 0.4, "reliability": 1.0, "total_p50": 6.34}
    out = tmp_path / "c.yaml"
    fp.render(out=out, pool=seed)
    cfg = yaml.safe_load(out.read_text())

    turbo_refs = _turbo_refs(cfg)
    turbo = {r["model"]: r.get("weight", 0) for r in turbo_refs}
    assert turbo["groq-qwen3.8-27b"] == 0    # Boat quality < QUALITY_FLOOR
    assert turbo["groq-gpt-oss-20b"] == 0    # eval_scores quality < QUALITY_FLOOR
    assert turbo["groq-gpt-oss-120b"] == 0   # Boat p50 > TURBO_P50_MAX_S
    # Tier 2 takes over cleanly with <= 1.0s backends instead of leaving turbo empty.
    assert turbo["cohere-command-a-plus"] > 0 and turbo["nim-step-5-preview"] == 0
    order = [r["model"] for r in turbo_refs]
    assert order.index("cohere-command-a-plus") < order.index("groq-gpt-oss-120b")  # slow Boat p50 demoted

    # Explicit poor Boat score also overrides HERMES_INDEX fallback on free-quality.
    fq = {r["model"]: r.get("weight", 0) for d in cfg["routing"]["decisions"]
          if d["name"] == "free-quality" for r in d["modelRefs"]}
    assert fq["nim-step-5-preview"] == 0


def test_turbo_falls_back_through_tiers_when_fast_backends_are_excluded(tmp_path, monkeypatch):
    import yaml
    monkeypatch.setattr(fp, "eval_scores", lambda: {})
    # Exclude Tier 1 (<= 0.45s): Tier 2 picks the fastest <= 1.0s backends within 1.5x of fastest.
    out2 = tmp_path / "t2.yaml"
    fp.render(exclude={"groq-qwen3.8-27b", "groq-gpt-oss-120b", "groq-gpt-oss-20b"}, out=out2)
    t2 = {r["model"]: r.get("weight", 0) for r in _turbo_refs(yaml.safe_load(out2.read_text()))}
    assert t2["cohere-command-a-plus"] > t2["cohere-north-mini-code"] > 0
    assert t2["nim-step-5-preview"] == 0

    # Exclude Tier 1 + Tier 2 (all <= 1.0s): Tier 3 still weights the fastest remaining backends, never empty.
    seed = {r["name"]: dict(r) for r in json.loads((fp.HERE / "pool.json").read_text())["rows"]}
    fast_names = {n for n, r in seed.items() if r.get("tool_call") and r.get("tool_s", 99) <= fp.TURBO_FAST_MAX_S}
    out3 = tmp_path / "t3.yaml"
    fp.render(exclude=fast_names, out=out3)
    t3 = {r["model"]: r.get("weight", 0) for r in _turbo_refs(yaml.safe_load(out3.read_text()))}
    assert any(w > 0 for w in t3.values())
    assert t3["nim-laguna-xs-2.1"] > 0 and t3["nim-step-5-preview"] == 0

