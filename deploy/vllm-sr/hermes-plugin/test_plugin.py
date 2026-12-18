"""Behaviour tests for the sr Hermes plugin (no network, no real stores)."""
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("sr_plugin", HERE / "__init__.py")
sr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sr)


def test_tiers_are_cumulative_and_all_covers_every_keyed_backend():
    t = sr.tiers()
    assert set(t["minimal"]) < set(t["poweruser"]) < set(t["all"])
    keyed = {c[2] for c in sr.free_pool().CANDIDATES if c[2]}
    assert keyed <= set(t["all"])                       # a new provider in free_pool lands in `all`
    assert set(t["all"]) <= set(sr.PROVIDERS)           # ...and must be given a signup URL here


def test_onboard_prompts_only_for_missing_and_never_returns_values(monkeypatch):
    monkeypatch.setattr(sr, "present", lambda keys, store, project=None: {k: k == "GROQ_API_KEY" for k in keys})
    saved, asked = {}, []
    monkeypatch.setattr(sr, "store_key", lambda k, v, s, p=None: saved.setdefault(k, v) and "saved")

    def prompt(msg):
        asked.append(msg)
        return "sk-secret-value" if "OpenRouter" in msg else ""
    rows = sr.onboard("minimal", "hermes", prompt=prompt)
    assert len(asked) == 1 and "OpenRouter" in asked[0]  # GROQ is already set: not asked
    assert saved == {"OPENROUTER_API_KEY": "sk-secret-value"}
    assert "sk-secret-value" not in json.dumps(rows)
    by = {r["key"]: r["status"] for r in rows}
    assert by["GROQ_API_KEY"] == "set" and by["OPENROUTER_API_KEY"] == "saved"


def test_check_only_never_prompts(monkeypatch):
    monkeypatch.setattr(sr, "present", lambda keys, store, project=None: {k: False for k in keys})
    rows = sr.onboard("all", "hermes", prompt=lambda m: (_ for _ in ()).throw(AssertionError("prompted")),
                      check_only=True)
    assert {r["status"] for r in rows if r["key"] != "(none)"} == {"missing"}


def test_bws_store_needs_project_and_token(monkeypatch):
    monkeypatch.delenv("BWS_PROJECT_ID", raising=False)
    monkeypatch.delenv("BWS_ACCESS_TOKEN", raising=False)
    try:
        sr.present(["GROQ_API_KEY"], "bws")
    except SystemExit as e:
        assert "project id" in str(e)
    else:
        raise AssertionError("bws without config must refuse")


def test_ledger_counts_only_scored_free_trials():
    base = {"suite": "skillsbench", "clean": True, "smoke": False, "error_class": None, "finished_at": "2026-11-16T10:00"}
    rows = [
        {**base, "combo": "free/a", "model": "vllm-sr/m/a", "reward": 1.0},
        {**base, "combo": "free/a", "model": "vllm-sr/m/a", "reward": 0.0},
        {**base, "combo": "free/a", "model": "vllm-sr/m/a", "reward": 0.0, "error_class": "infra:docker"},  # not the model's fault
        {**base, "combo": "free/a", "model": "vllm-sr/m/a", "reward": 1.0, "smoke": True},
        {**base, "combo": "free/a", "model": "vllm-sr/m/a", "reward": 1.0, "clean": False},
        {**base, "combo": "opus/x", "model": "claude", "reward": 1.0},                               # not free
    ]
    assert sr.ledger_rows(rows) == [{"model": "a", "source": "skillsbench", "score0to1": 0.5, "n": 2, "date": "2026-11-16"}]
    assert sr.ledger_rows([rows[2]]) == []                                                          # infra-only: no score
    # 11-16 matrix: a model that burns its whole time budget failed the task; dropping it inflated the score.
    slow = {**base, "combo": "free/a", "model": "vllm-sr/m/a", "reward": 0.0, "error_class": "timeout"}
    late = {**base, "combo": "free/a", "model": "vllm-sr/m/a", "reward": 1.0, "error_class": "timeout"}
    skip = {**base, "combo": "free/a", "model": "vllm-sr/m/a", "reward": None, "error_class": "skipped:lane_x"}
    nore = {**base, "combo": "free/a", "model": "vllm-sr/m/a", "reward": None, "error_class": "verifier_no_reward"}
    assert sr.ledger_rows([slow, late, skip, nore])[0] | {"date": 0} == \
        {"model": "a", "source": "skillsbench", "score0to1": 0.5, "n": 2, "date": 0}


def test_status_reports_router_down_instead_of_guessing(monkeypatch):
    monkeypatch.setattr(sr, "BASE", "http://127.0.0.1:9/v1")
    s = sr.status()
    assert s["up"] is False and "error" in s and "models" not in s


def test_router_base_is_mbp_by_default_and_env_overrides_normalize(monkeypatch):
    for k in ("VLLM_SR_BASE", "VLLM_SR_URL", "ROUTER_BASE"):
        monkeypatch.delenv(k, raising=False)
    assert sr._base() == "http://100.78.215.21:30899/v1" and "100.113.138.100" not in sr._base()
    monkeypatch.setenv("ROUTER_BASE", "h:1/v1/chat/completions")
    assert sr._base() == "http://h:1/v1"
    monkeypatch.setenv("VLLM_SR_URL", "http://u:2/")
    assert sr._base() == "http://u:2/v1"
    monkeypatch.setenv("VLLM_SR_BASE", "http://b:3/v1")
    assert sr._base() == "http://b:3/v1"


def test_llm7_needs_a_key_so_it_has_a_signup_row_and_is_not_listed_as_keyless():
    assert "LLM7_API_KEY" in sr.PROVIDERS and "LLM7_API_KEY" in sr.tiers()["all"]
    rows = sr.onboard("all", "hermes", prompt=lambda m: "", check_only=True)
    assert "LLM7" not in [r for r in rows if r["key"] == "(none)"][0]["provider"]


NEW_KEYS = ["VERCEL_AI_GW_KEY", "NOUS_API_KEY", "MISTRAL_API_KEY", "GITHUB_MODELS_TOKEN", "CLOUDFLARE_API_TOKEN",
            "CLOUDFLARE_ACCOUNT_ID", "OPENCODE_ZEN_API_KEY"]


def test_every_t_62777d2b_key_is_in_all_tier_with_a_signup_row_and_a_note():
    t = sr.tiers()
    for k in NEW_KEYS:
        assert k in t["all"] and k in sr.PROVIDERS and k in sr.NOTES, k
        assert sr.PROVIDERS[k][1].startswith("https://")
    assert not any(k in t["minimal"] + t["poweruser"] for k in NEW_KEYS)       # opt-in: the default tiers stay as they were
    assert not any("GOOGLE" in k or "GEMINI" in k or "CEREBRAS" in k for k in t["all"])


def test_providers_lists_names_only_guards_and_refuses_google_and_cerebras(monkeypatch):
    monkeypatch.setattr(sr, "present", lambda keys, store, project=None: {k: k == "MISTRAL_API_KEY" for k in keys})
    rows = sr.providers()
    by = {r["key"]: r for r in rows}
    assert by["VERCEL_AI_GW_KEY"]["guard"].startswith("$0 proof") and by["NOUS_API_KEY"]["guard"].startswith("$0 proof")
    assert by["MISTRAL_API_KEY"]["guard"] == "catalog filter" and by["MISTRAL_API_KEY"]["set"] is True
    assert by["NOUS_API_KEY"]["set"] is False and by["GROQ_API_KEY"]["guard"] == "pool candidate"
    refused = {r["provider"]: r["guard"] for r in rows if r["guard"].startswith("REFUSED")}
    assert set(refused) == {"Google/Gemini", "Cerebras"} and "O19" in refused["Google/Gemini"]
    assert all(set(r) == {"provider", "key", "set", "backends", "guard", "signup", "note"} for r in rows)
    assert all(isinstance(r["set"], bool) for r in rows)                         # presence only, never a value


def test_backends_per_key_counts_catalog_discovered_models(monkeypatch, tmp_path):
    fp = sr.free_pool()
    monkeypatch.setattr(fp, "CATALOGS", tmp_path / "c.json")
    monkeypatch.setattr(fp, "INVENTORY", tmp_path / "none")
    (tmp_path / "c.json").write_text(json.dumps({"opencode": ["glm-5-free", "kimi-free"], "github": ["google/gemma-3"]}))
    n = sr.backends_per_key(fp)
    assert n["OPENCODE_ZEN_API_KEY"] == 2 and "GITHUB_MODELS_TOKEN" not in n       # Google model dropped at discovery


def test_status_reports_nous_login_state_only(monkeypatch):
    monkeypatch.setattr(sr, "BASE", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(sr, "present", lambda keys, store, project=None: {k: False for k in keys})
    monkeypatch.setattr(sr.free_pool().sp, "nous_oauth_state", lambda *a, **k: ("valid", "agent-key-that-must-not-leak"))
    s = sr.status()
    assert s["nous_oauth"] == "valid" and "agent-key-that-must-not-leak" not in json.dumps(s)


def test_register_wires_turbo_without_semantic_router():
    cli_cmds, slash_cmds = {}, {}

    class _Ctx:
        def register_cli_command(self, name, **kw):
            cli_cmds[name] = kw

        def register_command(self, name, **kw):
            slash_cmds[name] = kw

    sr.register(_Ctx())
    assert "turbo" in cli_cmds and "turbo" in slash_cmds
    status_out = json.loads(sr.slash_turbo("status"))
    assert status_out["semantic_router_used"] is False
    assert status_out["vllm_sr_bypassed"] is True

    import argparse
    p = argparse.ArgumentParser()
    sr.setup_turbo_parser(p)
    ns1 = p.parse_args(["--gcp", "--lanes", "16", "hello"])
    assert sr._reconstruct_turbo_argv(ns1) == ["--lanes", "16", "--gcp", "hello"]
    ns2 = p.parse_args(["gcp", "plan", "--accel", "a100"])
    assert sr._reconstruct_turbo_argv(ns2) == ["gcp", "plan", "--accel", "a100"]
