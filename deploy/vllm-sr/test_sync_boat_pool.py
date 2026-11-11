"""python3 -m pytest deploy/vllm-sr/test_sync_boat_pool.py  (synthetic fixtures only: no Studio paths, no network)"""
import json
import shutil
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import free_pool as fp  # noqa: E402
import sync_boat_pool as sb  # noqa: E402


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    monkeypatch.setattr(fp, "POOL", tmp_path / "no-live-pool.json")
    monkeypatch.setattr(fp, "INVENTORY", tmp_path / "no-inventory")
    monkeypatch.setattr(fp, "CATALOGS", tmp_path / "no-catalogs.json")
    monkeypatch.setattr(fp, "BOAT", tmp_path / "no-boat.json")


def row(q=1.0, rel=1.0, p50=2.0):
    return {"quality_hard": q, "reliability": rel, "total_p50": p50, "cycle": "srfree-c00001"}


def best_doc(entries):
    """entries: {"<provider>/<id>": row}; pool order = dict order."""
    return {"at": "2026-12-06T00:00:00Z", "cycle": "srfree-c00001", "pool": list(entries), "size": len(entries),
            "rows": dict(entries)}


def write_best(tmp_path, entries):
    p = tmp_path / "best.json"
    p.write_text(json.dumps(best_doc(entries)))
    return p


def plan_for(entries, tmp_path, **kw):
    return sb.reconcile(sb.load_best(write_best(tmp_path, entries)), **kw)


def by_boat(plan):
    return {e["boat"]: e for e in plan["entries"]}


# ---- router URL: <private:host-name> is gone, mbp live is the default, env overrides normalize ----

def test_router_base_defaults_to_mbp_and_never_groot():
    assert fp.router_base({}) == "http://<private:tailnet-ipv4>:30899/v1"
    assert "<private:tailnet-ipv4>" not in fp.ROUTER_BASE


@pytest.mark.parametrize("raw", ["http://h:30899", "http://h:30899/", "http://h:30899/v1", "http://h:30899/v1/",
                                 "http://h:30899/v1/chat/completions", "h:30899"])
def test_router_base_normalizes_every_spelling_to_one_v1_url(raw):
    assert fp.router_base({"VLLM_SR_URL": raw}) == "http://h:30899/v1"


def test_router_base_env_precedence_and_blank_values():
    env = {"VLLM_SR_URL": "http://a:1", "ROUTER_BASE": "http://b:2"}
    assert fp.router_base(env) == "http://a:1/v1"
    assert fp.router_base({"ROUTER_BASE": "http://b:2/v1"}) == "http://b:2/v1"
    assert fp.router_base({"VLLM_SR_URL": "  ", "ROUTER_BASE": ""}) == "http://<private:tailnet-ipv4>:30899/v1"
    with pytest.raises(ValueError):
        fp.normalize_router_base("")


def test_router_check_names_the_dead_url_and_the_env_to_change():
    r = fp.router_check("http://127.0.0.1:1/v1", timeout=2)  # nothing listens on port 1
    assert r["ok"] is False and "http://127.0.0.1:1/v1" in r["error"] and "VLLM_SR_URL" in r["error"]


def test_router_check_ok_against_a_fake_router():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            out = json.dumps({"data": [{"id": "vllm-sr/free"}, {"id": "vllm-sr/turbo"}]}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = fp.router_check(f"http://127.0.0.1:{srv.server_port}/v1")
        assert r == {"ok": True, "base": f"http://127.0.0.1:{srv.server_port}/v1", "models": 2, "has_free": True, "error": None}
    finally:
        srv.shutdown()


def test_local_fallback_and_decision_url_have_env_overrides():
    # import-time constants: just prove the knobs exist and an empty local URL drops the fallback
    src = Path(fp.__file__).read_text()
    assert "VLLM_SR_LOCAL_URL" in src and "VLLM_SR_DECISION_URL" in src
    assert fp.LOCAL == ([] if not fp._LOCAL_URL else fp.LOCAL)


# ---- best.json parsing ----

def test_load_best_reports_what_is_wrong(tmp_path):
    with pytest.raises(sb.BadInput, match="cannot read"):
        sb.load_best(tmp_path / "missing.json")
    (tmp_path / "x.json").write_text("{nope")
    with pytest.raises(sb.BadInput, match="not JSON"):
        sb.load_best(tmp_path / "x.json")
    (tmp_path / "x.json").write_text(json.dumps({"pool": []}))
    with pytest.raises(sb.BadInput, match="non-empty 'pool'"):
        sb.load_best(tmp_path / "x.json")
    (tmp_path / "x.json").write_text(json.dumps({"pool": ["no-slash"]}))
    with pytest.raises(sb.BadInput, match="<provider>/<model id>"):
        sb.load_best(tmp_path / "x.json")
    b = sb.load_best(write_best(tmp_path, {"kilo/a/b:free": row(), "kilo/a/b:free ".strip(): row()}))
    assert b["pool"] == ["kilo/a/b:free"] and len(b["sha256"]) == 64


# ---- reconcile ----

def test_matches_existing_hosts_by_exact_model_id_and_keeps_their_names(tmp_path):
    p = plan_for({"nvidia/stepfun-ai/step-5-preview": row(), "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free": row(),
                  "kilo/nvidia/nemotron-3-ultra-550b-a55b:free": row()}, tmp_path)
    e = by_boat(p)
    assert e["nvidia/stepfun-ai/step-5-preview"]["status"] == "matched" and e["nvidia/stepfun-ai/step-5-preview"]["name"] == "nim-step-5-preview"
    assert e["openrouter/nvidia/nemotron-3-ultra-550b-a55b:free"]["name"] == "or-nemotron-3-ultra"
    assert e["kilo/nvidia/nemotron-3-ultra-550b-a55b:free"]["name"] == "kilo-nemotron-3-ultra"
    assert p["boat_candidates"]["extra"] == []


def test_new_host_for_a_known_model_reuses_its_slug_so_m_endpoints_group_hosts(tmp_path):
    p = plan_for({"kilo/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free": row(),
                  "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning": row()}, tmp_path)
    names = {e["name"] for e in p["entries"]}
    assert names == {"kilo-nemotron-nano-omni", "nim-nemotron-nano-omni"}      # existing: or-nemotron-nano-omni
    assert {fp.model_key(n) for n in names} == {fp.model_key("or-nemotron-nano-omni")}
    extra = {c[0]: c for c in p["boat_candidates"]["extra"]}
    assert extra["kilo-nemotron-nano-omni"][1:4] == [fp.KILO, None, "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"]
    assert extra["nim-nemotron-nano-omni"][2] == "NVIDIA_API_KEY"
    assert extra["kilo-nemotron-nano-omni"][4] == 256000                        # window copied from the known twin


def test_unknown_model_gets_prefix_and_slug_and_default_context(tmp_path):
    p = plan_for({"kilo/liquid/lfm-3-1.7b:free": row(), "openrouter/acme/Cool Model_X:free": row()}, tmp_path)
    e = by_boat(p)
    assert e["kilo/liquid/lfm-3-1.7b:free"]["name"] == "kilo-lfm-3-1.7b"
    assert e["openrouter/acme/Cool Model_X:free"]["name"] == "or-cool-model-x"
    assert all(c[4] == sb.DEFAULT_CTX for c in p["boat_candidates"]["extra"])


def test_name_collisions_get_a_suffix_never_a_silent_overwrite(tmp_path):
    p = plan_for({"kilo/a/same:free": row(), "kilo/b/same:free": row()}, tmp_path)
    assert sorted(e["name"] for e in p["entries"]) == ["kilo-same", "kilo-same-2"]


def test_exclusions_carry_a_reason(tmp_path):
    p = plan_for({
        "cerebras/gpt-oss-120b": row(),
        "mystery/some-model": row(),
        "openrouter/openai/gpt-5.5:free": row(),
        "kilo/google/gemma-4-31b:free": row(),
        "kilo/kilo-auto/free": row(),
        "kilo/openrouter/free": row(),
        "kilo/low/quality:free": row(q=0.5),
        "kilo/flaky/model:free": row(rel=0.5),
        "kilo/slow/model:free": row(p50=45),
        "kilo/embed/e5-embedding:free": row(),
        "kilo/no/row:free": None,
        "kilo/good/model:free": row(),
    }, tmp_path)
    e = by_boat(p)
    assert e["kilo/good/model:free"]["status"] == "new"
    why = {k: v["reason"] for k, v in e.items() if v["status"] == "excluded"}
    assert "dead provider" in why["cerebras/gpt-oss-120b"] and "402" in why["cerebras/gpt-oss-120b"]
    assert "unknown provider" in why["mystery/some-model"]
    assert "closed" in why["openrouter/openai/gpt-5.5:free"]
    assert "closed" in why["kilo/google/gemma-4-31b:free"]
    assert "meta-router" in why["kilo/kilo-auto/free"] and "meta-router" in why["kilo/openrouter/free"]
    assert "quality_hard" in why["kilo/low/quality:free"]
    assert "reliability" in why["kilo/flaky/model:free"]
    assert "p50" in why["kilo/slow/model:free"]
    assert "not a chat model" in why["kilo/embed/e5-embedding:free"]
    assert "no complete Boat eval row" in why["kilo/no/row:free"]
    assert p["summary"]["excluded"] == 11 and p["summary"]["new"] == 1


def test_allow_meta_admits_meta_routers(tmp_path):
    p = plan_for({"kilo/kilo-auto/free": row()}, tmp_path, allow_meta=True)
    assert by_boat(p)["kilo/kilo-auto/free"]["name"] == "kilo-kilo-auto-free"


def test_boat_is_authoritative_only_for_providers_it_covers(tmp_path):
    p = plan_for({"openrouter/nvidia/nemotron-3.5-super-vl:free": row()}, tmp_path)
    dropped = {d["name"] for d in p["dropped_existing"]}
    assert "or-dots-3-note" in dropped and "or-flint-v1" in dropped                 # openrouter: Boat did not verify them
    assert "nim-step-5-preview" not in dropped and "groq-gpt-oss-120b" in p["kept_existing"]   # nvidia/groq: Boat has no say
    kept = sb.reconcile(sb.load_best(write_best(tmp_path, {"openrouter/nvidia/nemotron-3.5-super-vl:free": row()})), keep_unverified=True)
    assert "or-dots-3-note" in kept["kept_existing"]


def test_router_pool_exempts_an_unscored_but_served_model(tmp_path):
    entries = {"nvidia/nvidia/nemotron-3-ultra-550b-a55b": row()}
    plain = plan_for(entries, tmp_path)
    assert "nim-mistral-large-4" in {d["name"] for d in plain["dropped_existing"]}
    served = plan_for(entries, tmp_path, router_pool=["nvidia/mistralai/mistral-large-4-1t-a52b", "nvidia/not/in-router-yet"])
    assert "nim-mistral-large-4" in served["kept_existing"]
    assert served["router_pool_check"]["only_in_router_pool"] == ["nvidia/mistralai/mistral-large-4-1t-a52b", "nvidia/not/in-router-yet"]


def test_over_the_32_ref_cap_the_best_boat_scores_survive(tmp_path):
    entries = {f"kilo/vendor/m{i:02d}:free": row(q=1.0 - i / 1000, p50=1 + i / 10) for i in range(45)}
    p = plan_for(entries, tmp_path)
    budget = fp.MAX_REFS - len(fp.LOCAL)
    kept = [e for e in p["entries"] if e["status"] == "new"]
    assert len(kept) == budget and p["policy"]["boat_budget"] == budget
    assert {e["boat"] for e in kept} == {f"kilo/vendor/m{i:02d}:free" for i in range(budget)}      # best quality first
    cut = [e for e in p["entries"] if e["status"] == "excluded"]
    assert len(cut) == 45 - budget and all("cap" in e["reason"] for e in cut)
    assert p["kept_existing"] == []                                                     # no room left for unverified ones


def test_rows_prefer_a_real_tool_probe_and_synthesize_otherwise(tmp_path):
    p = plan_for({"nvidia/stepfun-ai/step-5-preview": row(p50=6.34), "kilo/new/model:free": row(p50=3.0)}, tmp_path)
    probed = p["pool_rows"]["nim-step-5-preview"]
    assert probed["tool_call"] is True and "boat_verified" not in probed and probed["boat"]["total_p50"] == 6.34
    synth = p["pool_rows"]["kilo-model"]
    assert synth["boat_verified"] is True and synth["tool_call"] is False and synth["tool_s"] == 3.0
    assert synth["boat"]["cycle"] == "srfree-c00001"
    assert fp.alive(synth) and not fp.alive({**synth, "boat": {"total_p50": 99}})


def test_a_matched_model_whose_committed_probe_died_is_revived_by_fresh_boat_evidence(tmp_path):
    dead = {"name": "kilo-nemotron-3-ultra", "tool_status": 429, "tool_call": False,
            "error": '{"error":{"code":"PROMOTION_MODEL_LIMIT_REACHED"}}'}
    assert not fp.alive(dead)
    p = plan_for({"kilo/nvidia/nemotron-3-ultra-550b-a55b:free": row()}, tmp_path, pool={"kilo-nemotron-3-ultra": dead})
    assert p["pool_rows"]["kilo-nemotron-3-ultra"]["boat_verified"] is True


def test_plan_is_deterministic_and_carries_no_secret_shaped_values(tmp_path):
    entries = {"kilo/a/one:free": row(), "openrouter/b/two:free": row(), "nvidia/c/three": row()}
    a, b = plan_for(entries, tmp_path), plan_for(entries, tmp_path)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    text = json.dumps(a)
    assert "Bearer" not in text and "sk-" not in text and "nvapi-" not in text and "_token" not in text
    # key *names* appear (needed), key values never exist in this module
    assert {c[2] for c in a["boat_candidates"]["extra"]} <= {None, "OPENROUTER_API_KEY", "NVIDIA_API_KEY"}


def test_bucket_and_limit_metadata_follow_the_router_naming(tmp_path):
    p = plan_for({"kilo/a/one:free": row(), "openrouter/b/two:free": row(), "nvidia/c/three": row()}, tmp_path)
    e = by_boat(p)
    assert (e["kilo/a/one:free"]["bucket"], e["kilo/a/one:free"]["keyless"]) == ("kilo", True)
    assert (e["openrouter/b/two:free"]["bucket"], e["openrouter/b/two:free"]["keyless"]) == ("openrouter", False)
    assert e["nvidia/c/three"]["bucket"] == "nim"
    assert e["nvidia/c/three"]["rpm_cap"] == fp.limits("nim").get("req", {}).get(fp.MIN)


# ---- rendering and validation ----

def test_candidate_config_renders_valid_and_applies_the_plan(tmp_path):
    entries = {"kilo/liquid/lfm-3-1.7b:free": row(), "nvidia/stepfun-ai/step-5-preview": row(),
               "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free": row()}
    p = plan_for(entries, tmp_path)
    cfg, text, pool_doc = sb.render_candidate(p, tmp_path)
    assert sb.validate_config(cfg, text) == []
    names = [m["name"] for m in cfg["providers"]["models"]]
    assert "kilo-lfm-3-1.7b" in names and "or-dots-3-note" not in names and "groq-gpt-oss-120b" in names
    assert names[-1] == "local-qwen3-8b" or not fp.LOCAL
    assert all(len(d["modelRefs"]) <= fp.MAX_REFS for d in cfg["routing"]["decisions"])
    assert any(r["name"] == "kilo-lfm-3-1.7b" and r["boat_verified"] for r in pool_doc["rows"])
    committed = {r["name"] for r in json.loads((fp.HERE / "pool.json").read_text())["rows"]}
    assert committed <= {r["name"] for r in pool_doc["rows"]}                     # rows are merged, none lost


def test_validate_config_catches_the_failures_that_would_break_the_router(tmp_path):
    p = plan_for({"kilo/liquid/lfm-3-1.7b:free": row()}, tmp_path)
    cfg, text, _ = sb.render_candidate(p, tmp_path)
    broken = json.loads(json.dumps(cfg))
    m = broken["providers"]["models"]
    m.append(dict(m[0]))                                                             # duplicate name
    m[1]["backend_refs"][0]["base_url"] = "https://api.cerebras.ai/v1"               # dead provider
    m[2]["backend_refs"][0]["api_key_env"] = "MYSTERY_KEY"
    d = broken["routing"]["decisions"][0]
    d["modelRefs"] = d["modelRefs"] * 4 + [{"model": "ghost"}]
    bad = " | ".join(sb.validate_config(broken, text + "\n  model: gemini-3-pro\n"))
    for needle in ("duplicate", "Cerebras", "unknown key env MYSTERY_KEY", "> 32", "undefined refs", "Google/Gemini"):
        assert needle in bad, bad


def test_fp_render_with_boat_file_adds_extras_and_honours_exclude(tmp_path, monkeypatch):
    p = plan_for({"kilo/liquid/lfm-3-1.7b:free": row(), "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free": row()}, tmp_path)
    pool_doc = sb.apply_to_pool(p, json.loads((fp.HERE / "pool.json").read_text()))
    boat = tmp_path / "boat_candidates.json"
    boat.write_text(json.dumps(p["boat_candidates"]))
    monkeypatch.setattr(fp, "BOAT", boat)
    monkeypatch.setattr(fp, "pool_rows", lambda: {r["name"]: r for r in pool_doc["rows"]})
    assert "kilo-lfm-3-1.7b" in [c[0] for c in fp.candidates()]
    out = tmp_path / "c.yaml"
    fp.render(out=out)
    names = [m["name"] for m in yaml.safe_load(out.read_text())["providers"]["models"]]
    assert "kilo-lfm-3-1.7b" in names and "or-dots-3-note" not in names
    boat.write_text("{not json")                                                        # a corrupt file is no file
    assert fp.boat() == {"extra": [], "exclude": []}


def test_fp_boat_extras_dedupe_against_discovery(monkeypatch, tmp_path):
    boat = tmp_path / "b.json"
    boat.write_text(json.dumps({"extra": [["kilo-x", fp.KILO, None, "vendor/x:free", 1000], ["bad"]], "exclude": ["a", 3]}))
    monkeypatch.setattr(fp, "BOAT", boat)
    monkeypatch.setattr(fp, "discovered", lambda: [("kilo-x-dup", fp.KILO, None, "vendor/x:free", 1), ("kilo-y", fp.KILO, None, "vendor/y:free", 1)])
    names = [c[0] for c in fp.candidates()]
    assert "kilo-x" in names and "kilo-x-dup" not in names and "kilo-y" in names
    assert fp.boat()["exclude"] == ["a"]


# ---- CLI ----

@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """A copy of the committed pool.json/config.yaml so --apply never touches the repo."""
    d = tmp_path / "sr"
    d.mkdir()
    for f in ("pool.json", "config.yaml", "boat_candidates.json"):
        shutil.copy(fp.HERE / f, d / f)
    monkeypatch.setattr(sb, "HERE", d)
    return d


def test_cli_dry_run_writes_nothing(sandbox, tmp_path, capsys):
    best = write_best(tmp_path, {"kilo/liquid/lfm-3-1.7b:free": row()})
    before = {f.name: f.read_bytes() for f in sandbox.iterdir()}
    assert sb.main(["--best-json", str(best), "--router-pool", str(tmp_path / "none.json")]) == 0
    out = capsys.readouterr().out
    assert "NEW" in out and "validation: ok" in out and "dry run: nothing written" in out
    assert {f.name: f.read_bytes() for f in sandbox.iterdir()} == before


def test_cli_out_writes_artifacts_but_not_the_repo_files(sandbox, tmp_path, capsys):
    best = write_best(tmp_path, {"kilo/acme/probe-model-9:free": row()})
    before = {f.name: f.read_bytes() for f in sandbox.iterdir()}
    art = tmp_path / "art"
    assert sb.main(["--best-json", str(best), "--out", str(art), "--router-pool", str(tmp_path / "none.json")]) == 0
    assert sorted(f.name for f in art.iterdir()) == ["boat-sync-plan.json", "boat_candidates.json", "config.yaml", "pool.json"]
    plan = json.loads((art / "boat-sync-plan.json").read_text())
    assert plan["validation"] == [] and plan["config_diff"]["added"] == ["kilo-probe-model-9"]
    assert {f.name: f.read_bytes() for f in sandbox.iterdir()} == before


def test_cli_apply_updates_only_this_directory_and_is_idempotent(sandbox, tmp_path):
    best = write_best(tmp_path, {"kilo/liquid/lfm-3-1.7b:free": row(), "nvidia/stepfun-ai/step-5-preview": row()})
    args = ["--best-json", str(best), "--router-pool", str(tmp_path / "none.json"), "--apply"]
    assert sb.main(args) == 0
    first = {f: (sandbox / f).read_text() for f in ("boat_candidates.json", "pool.json")}
    assert json.loads(first["boat_candidates.json"])["extra"][0][0] == "kilo-lfm-3-1.7b"
    assert sb.main(args) == 0
    assert {f: (sandbox / f).read_text() for f in first} == first
    assert (sandbox / "config.yaml").read_text() == (fp.HERE / "config.yaml").read_text()   # render is a separate, reviewed step


def test_cli_bad_input_exits_1_with_a_message(tmp_path, capsys):
    assert sb.main(["--best-json", str(tmp_path / "missing.json")]) == 1
    assert "cannot read" in capsys.readouterr().err
