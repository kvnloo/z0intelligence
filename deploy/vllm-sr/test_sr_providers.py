"""python3 -m pytest deploy/vllm-sr/test_sr_providers.py  (default/t_62777d2b: synthetic payloads only, no network, no secrets)

Covers the six added free providers: strict $0 filters (Vercel, Nous), discovery parsing (Mistral, GitHub, Cloudflare,
Zen), Google/Cerebras exclusion, the $0 proof gate, the paid-usage tripwire, slugging, limits.json and the Boat shim."""
import json
import math
import sys
import time
import urllib.error
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "profiles"))
import boat_shim as shim  # noqa: E402
import free_pool as fp  # noqa: E402
import sr_providers as sp  # noqa: E402
import sync_boat_pool as sb  # noqa: E402

FAKE_KEY = "test-not-a-real-key"  # synthetic placeholder: tests never touch a real secret
ACCT = "0123456789abcdef0123456789abcdef"  # synthetic 32-hex account id


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    monkeypatch.setattr(fp, "POOL", tmp_path / "no-live-pool.json")
    monkeypatch.setattr(fp, "INVENTORY", tmp_path / "no-inventory")
    monkeypatch.setattr(fp, "CATALOGS", tmp_path / "catalogs.json")
    monkeypatch.setattr(fp, "BOAT", tmp_path / "no-boat.json")
    monkeypatch.setattr(sp, "_PROOF", {})
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "no-hermes"))  # never read this host's Nous login
    for name in sp.ENV_ALLOW:
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------- strict $0: Vercel
def vrow(mid, inp="0", out="0", typ="language", **extra):
    return {"id": mid, "type": typ, "pricing": {"input": inp, "output": out, **extra}}


def test_vercel_keeps_only_zero_priced_language_models():
    payload = {"data": [
        vrow("meta/llama-free"), vrow("alibaba/qwen-free", 0, 0),
        vrow("openai/gpt-paid", "0.000001", "0.000004"),
        vrow("vendor/input-free-output-paid", "0", "0.0000001"),
        vrow("vendor/cache-paid", "0", "0", input_cache_read="0.0000002"),   # any other price above 0 disqualifies
        vrow("vendor/embedder", typ="embedding"), vrow("vendor/image", typ="image"),
        {"id": "vendor/no-pricing", "type": "language"},
        {"id": "vendor/empty-pricing", "type": "language", "pricing": {}},
        vrow("vendor/missing-output", out=None),
    ]}
    # "missing-output" has output None: required key present but not a number -> not free
    assert sp.free_models("vercel", payload) == ["meta/llama-free", "alibaba/qwen-free"]


@pytest.mark.parametrize("bad", ["nan", "NaN", "-1", "-0.0000001", "abc", "", "inf", None, [], {}, True, "1e-9"])
def test_vercel_rejects_nan_negative_unparseable_and_tiny_prices(bad):
    assert sp.free_models("vercel", {"data": [vrow("v/x", bad, "0")]}) == []
    assert sp.free_models("vercel", {"data": [vrow("v/x", "0", bad)]}) == []


def test_zero_priced_requires_every_required_key_and_rejects_non_dicts():
    assert sp.zero_priced({"input": "0", "output": "0"}, ("input", "output"))
    assert not sp.zero_priced({"input": "0"}, ("input", "output"))
    for junk in (None, [], "0", 0, {}):
        assert not sp.zero_priced(junk, ("input",))
    assert not sp.zero_priced({"input": math.nan, "output": 0}, ("input", "output"))
    assert not sp.zero_priced({"input": 0, "output": 0, "tiers": [{"price": "0.1"}]}, ("input", "output"))
    assert sp.zero_priced({"input": 0, "output": 0, "tiers": [{"price": "0"}], "unit": "per token"}, ("input", "output"))


def test_all_zero_handles_negative_strings_nested_and_non_numbers():
    assert sp.all_zero({"a": ["0", 0.0, {"b": "0.000"}]})
    assert not sp.all_zero({"a": "-0.5"}) and not sp.all_zero(["0", "0.01"]) and not sp.all_zero("nan")
    assert not sp.all_zero(object())


# ---------------------------------------------------------------- strict $0: Nous
def nrow(mid, prompt="0", completion="0", **extra):
    return {"id": mid, "pricing": {"prompt": prompt, "completion": completion}, "architecture": {"output_modalities": ["text"]}, **extra}


def test_nous_keeps_only_zero_priced_text_models_not_billed_to_a_subscription():
    payload = {"data": [
        nrow("upstage/solar-mini-4-5:free"), nrow("stealth/tinsel-alpha"),
        nrow("nous/hermes-paid", "0.0000005", "0.000002"),
        nrow("nous/sub-row", billing_mode="subscription"),          # a subscription is still Kevin's money
        nrow("nous/generation-model", generation={"ok": 1}),
        {**nrow("nous/image-out"), "architecture": {"output_modalities": ["image"]}},
        {"id": "nous/no-price"},
        nrow("nous/nan-price", "nan", "0"),
        nrow("nous/negative", "-1", "0"),
        nrow("nous/completion-only-free", "0.000001", "0"),
        {"id": "nous/no-arch", "pricing": {"prompt": "0", "completion": "0"}},
    ]}
    assert sp.free_models("nous", payload) == ["upstage/solar-mini-4-5:free", "stealth/tinsel-alpha", "nous/no-arch"]


def test_nous_billing_mode_of_any_value_rejects():
    for mode in ("subscription", "credits", "metered", "free"):
        assert sp.free_models("nous", {"data": [nrow("n/x", billing_mode=mode)]}) == []


# ---------------------------------------------------------------- discovery parsing: Mistral / GitHub / Cloudflare / Zen
def test_mistral_keeps_open_weight_chat_models_and_prefers_the_latest_alias():
    ids = ["mistral-small-latest", "mistral-small-2506", "mistral-small-2603", "codestral-latest", "codestral-2508",
           "ministral-8b-latest", "devstral-small-2507", "open-mistral-nemo",
           "mistral-large-latest", "mistral-medium-latest", "magistral-medium-latest",    # closed weights: paid tier
           "mistral-embed", "mistral-moderation-latest", "mistral-ocr-latest", "voxtral-small-latest",
           "pixtral-12b-2409"]
    payload = {"data": [{"id": i} for i in ids]}
    payload["data"].append({"id": "mistral-small-chatless", "capabilities": {"completion_chat": False}})
    got = sp.free_models("mistral", payload)
    assert "mistral-small-latest" in got and "mistral-small-2506" not in got and "mistral-small-2603" not in got
    assert "codestral-latest" in got and "codestral-2508" not in got
    assert {"ministral-8b-latest", "devstral-small-2507", "open-mistral-nemo", "pixtral-12b-2409"} <= set(got)
    for bad in ("mistral-large-latest", "mistral-medium-latest", "magistral-medium-latest", "mistral-embed",
                "mistral-moderation-latest", "mistral-ocr-latest", "voxtral-small-latest", "mistral-small-chatless"):
        assert bad not in got


def test_github_keeps_open_weight_publishers_text_out_only():
    payload = [
        {"id": "meta/Llama-3.3-70B-Instruct", "supported_output_modalities": ["text"]},
        {"id": "deepseek/DeepSeek-R1", "supported_output_modalities": ["text"]},
        {"id": "mistral-ai/Mistral-Small-3.1"}, {"id": "microsoft/Phi-4"}, {"id": "cohere/Cohere-command-r"},
        {"id": "openai/gpt-4.1", "supported_output_modalities": ["text"]},       # closed
        {"id": "xai/grok-3"}, {"id": "openai/o3"}, {"id": "google/gemma-3-27b"},   # closed / Google
        {"id": "meta/Llama-embed", "supported_output_modalities": ["embeddings"]},
        {"id": "meta/Llama-vision-gen", "supported_output_modalities": ["image"]},
    ]
    got = sp.free_models("github", payload, reject=lambda m: bool(fp.NOT_CHAT.search(m)))
    assert got == ["meta/Llama-3.3-70B-Instruct", "deepseek/DeepSeek-R1", "mistral-ai/Mistral-Small-3.1", "microsoft/Phi-4",
                   "cohere/Cohere-command-r"]


def test_cloudflare_keeps_text_generation_models_under_cf_namespace():
    payload = {"result": [
        {"name": "@cf/meta/llama-3.3-70b-instruct-fp8-fast", "task": {"name": "Text Generation"}},
        {"name": "@cf/qwen/qwq-32b", "task": {"name": "Text Generation"}},
        {"name": "@cf/baai/bge-large-en-v1.5", "task": {"name": "Text Embeddings"}},
        {"name": "@cf/openai/whisper", "task": {"name": "Automatic Speech Recognition"}},
        {"name": "@hf/thebloke/mistral-7b-instruct-v0.1-awq", "task": {"name": "Text Generation"}},  # not the free @cf set
        {"name": "@cf/google/gemma-7b-it", "task": {"name": "Text Generation"}},                      # Google: never
        {"name": "@cf/vendor/no-task"}, {"name": "@cf/vendor/str-task", "task": "Text Generation"},
    ]}
    assert sp.free_models("cloudflare", payload) == ["@cf/meta/llama-3.3-70b-instruct-fp8-fast", "@cf/qwen/qwq-32b"]


def test_opencode_zen_keeps_only_the_free_skus():
    payload = {"data": [{"id": "glm-5-free"}, {"id": "grok-code-fast-1-free"}, {"id": "gpt-5"}, {"id": "claude-sonnet-4"},
                        {"id": "big-pickle"}, {"id": "kimi-k2"}, {"id": "gemini-3-pro-free"}]}
    assert sp.free_models("opencode", payload) == ["glm-5-free", "grok-code-fast-1-free"]  # gemini-*-free: Google, dropped


@pytest.mark.parametrize("provider", list(sp.PROVIDERS))
def test_bad_payloads_yield_nothing_never_raise(provider):
    for junk in (None, {}, [], "html", {"data": "x"}, {"data": [None, 3, "a"]}, {"data": [{"id": 5}]}, {"result": {"a": 1}}):
        assert sp.free_models(provider, junk) == []


@pytest.mark.parametrize("provider", list(sp.PROVIDERS))
def test_google_and_gemini_ids_never_pass_any_filter(provider):
    names = ["gemini-2.5-pro", "google/gemini-flash", "gemma-3-27b", "@cf/google/gemma-7b", "models/gemini-pro-free",
             "meta/gemma-3", "vertex-ai/foo", "vendor/generativelanguage"]
    rows = []
    for n in names:
        rows.append({"id": n, "name": n, "type": "language", "task": {"name": "Text Generation"},
                     "pricing": {"input": "0", "output": "0", "prompt": "0", "completion": "0"}})
    for gid in ("google/gemini-free", "meta/gemini-3", "mistral-small-gemini"):
        rows.append({"id": gid, "name": gid, "type": "language", "task": {"name": "Text Generation"},
                     "pricing": {"input": "0", "output": "0", "prompt": "0", "completion": "0"}})
    assert sp.free_models(provider, {"data": rows, "result": rows}) == []


def test_reject_callback_adds_the_callers_rules():
    payload = {"data": [vrow("meta/llama-free"), vrow("vendor/embed-free"), vrow("vendor/claude-free")]}
    assert sp.free_models("vercel", payload, reject=lambda m: "embed" in m or "claude" in m) == ["meta/llama-free"]


def test_cerebras_is_not_a_provider_anywhere():
    assert "cerebras" not in sp.PROVIDERS
    assert "cerebras" not in json.dumps(shim.prov_extra()).lower() and "cerebras" not in json.dumps(shim.free_router_extra()).lower()
    assert not any("cerebras" in str(v).lower() for v in sp.PROVIDERS.values())
    assert fp.CREDIT == [] and all("gemini" not in str(c).lower() for c in fp.CANDIDATES)
    assert shim.check() == []


# ---------------------------------------------------------------- keys, account id, base URLs
def test_api_key_alias_and_never_reads_a_google_name(monkeypatch):
    assert sp.api_key("VERCEL_AI_GW_KEY") is None and not sp.has_key("VERCEL_AI_GW_KEY")
    monkeypatch.setenv("AI_GATEWAY_API_KEY", FAKE_KEY)
    assert sp.api_key("VERCEL_AI_GW_KEY") == FAKE_KEY and sp.has_key("VERCEL_AI_GW_KEY")
    monkeypatch.setenv("VERCEL_AI_GW_KEY", "primary")
    assert sp.api_key("VERCEL_AI_GW_KEY") == "primary"                       # primary name wins over the alias
    assert not any(sp.GOOGLE.search(n) for n in sp.ENV_ALLOW)


def _auth(tmp_path, base=sp.NOUS, key="agent-key-synthetic", exp_in=1800, now=1_800_000_000.0):
    from datetime import datetime, timezone
    exp = datetime.fromtimestamp(now + exp_in, timezone.utc).isoformat()
    p = tmp_path / "auth.json"
    p.write_text(json.dumps({"providers": {"nous": {"agent_key": key, "agent_key_expires_at": exp, "inference_base_url": base}}}))
    return p, now


def test_nous_oauth_state_valid_expired_absent_and_wrong_host(tmp_path):
    p, now = _auth(tmp_path)
    assert sp.nous_oauth_state(p, now) == ("valid", "agent-key-synthetic")
    assert sp.nous_oauth_state(p, now + 1790)[0] == "expired"                 # inside the 60 s margin
    assert sp.nous_oauth_state(p, now + 5000) == ("expired", None)
    assert sp.nous_oauth_state(tmp_path / "missing.json", now) == ("absent", None)
    p2, _ = _auth(tmp_path, base="https://evil.example/v1")
    assert sp.nous_oauth_state(p2, now) == ("absent", None)                   # a key is only sent to the Nous host
    (tmp_path / "bad.json").write_text("{nope")
    assert sp.nous_oauth_state(tmp_path / "bad.json", now) == ("absent", None)
    (tmp_path / "shape.json").write_text(json.dumps({"providers": {"nous": {"agent_key": "k", "agent_key_expires_at": "not-a-date"}}}))
    assert sp.nous_oauth_state(tmp_path / "shape.json", now) == ("absent", None)


def test_nous_key_falls_back_to_the_oauth_agent_key_only_for_nous(tmp_path, monkeypatch):
    p, now = _auth(tmp_path, now=time.time())
    monkeypatch.setenv("HERMES_HOME", str(p.parent))
    assert sp.api_key("NOUS_API_KEY") == "agent-key-synthetic"
    assert sp.api_key("MISTRAL_API_KEY") is None
    monkeypatch.setenv("NOUS_API_KEY", "portal-key")
    assert sp.api_key("NOUS_API_KEY") == "portal-key"


def test_cloudflare_account_must_be_32_hex_and_builds_the_url():
    assert sp.cloudflare_account({"CLOUDFLARE_ACCOUNT_ID": ACCT.upper()}) == ACCT
    for bad in ("", "short", ACCT + "0", "../../evil", ACCT[:-1] + "g", "a/b" + ACCT[3:], None):
        assert sp.cloudflare_account({"CLOUDFLARE_ACCOUNT_ID": bad} if bad is not None else {}) is None
    assert sp.resolve_base(sp.CLOUDFLARE, {"CLOUDFLARE_ACCOUNT_ID": ACCT}) == f"https://api.cloudflare.com/client/v4/accounts/{ACCT}/ai/v1"
    assert sp.resolve_base(sp.CLOUDFLARE, {}) is None
    assert sp.resolve_base(sp.MISTRAL, {}) == sp.MISTRAL


def test_provider_of_base_maps_every_base_and_resolved_cloudflare_url():
    for prov, v in sp.PROVIDERS.items():
        assert sp.provider_of_base(v["base"]) == prov
    assert sp.provider_of_base(f"https://api.cloudflare.com/client/v4/accounts/{ACCT}/ai/v1") == "cloudflare"
    assert sp.provider_of_base("https://openrouter.ai/api/v1") is None and sp.provider_of_base(None) is None


def test_catalog_request_needs_credentials_except_for_the_keyless_catalogs(monkeypatch):
    assert sp.catalog_request("vercel")[0] == sp.VERCEL + "/models" and "Authorization" not in sp.catalog_request("vercel")[1]
    assert sp.catalog_request("opencode")[0] == sp.OPENCODE + "/models" and "Authorization" not in sp.catalog_request("opencode")[1]
    for prov in ("nous", "mistral", "github", "cloudflare"):
        assert sp.catalog_request(prov, {}) is None                           # no key -> no request at all
    monkeypatch.setenv("MISTRAL_API_KEY", FAKE_KEY)
    url, h = sp.catalog_request("mistral")
    assert url == sp.MISTRAL + "/models" and h["Authorization"] == f"Bearer {FAKE_KEY}"
    monkeypatch.setenv("GITHUB_MODELS_TOKEN", FAKE_KEY)
    assert sp.catalog_request("github")[0] == "https://models.github.ai/catalog/models"
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", FAKE_KEY)
    assert sp.catalog_request("cloudflare", {}) is None                       # token alone is not enough
    url, _ = sp.catalog_request("cloudflare", {"CLOUDFLARE_ACCOUNT_ID": ACCT})
    assert f"/accounts/{ACCT}/ai/models/search" in url and "Text%20Generation" in url


def test_slug_is_router_safe():
    assert sp.slug("meta/Llama-3.3-70B-Instruct") == "llama-3.3-70b-instruct"
    assert sp.slug("@cf/meta/llama-3.3-70b-instruct-fp8-fast") == "llama-3.3-70b-instruct-fp8-fast"
    assert sp.slug("upstage/solar-mini-4-5:free") == "solar-mini-4-5"
    assert sp.slug("glm-5-free") == "glm-5-free"
    assert sp.slug("weird/Name With_Spaces!") == "name-with-spaces"
    assert sp.slug("@cf/qwen/qwq-32b") == "qwq-32b"


# ---------------------------------------------------------------- the $0 proof gate
def test_free_proven_requires_a_fresh_read_for_guarded_providers_only(tmp_path):
    cat = tmp_path / "c.json"
    assert sp.free_proven("mistral", "anything", cat)                          # not credit-bearing: no proof needed
    assert not sp.free_proven("vercel", "meta/x", cat)                          # no file, no proof
    now = 1_800_000_000.0
    cat.write_text(json.dumps({"vercel": ["meta/x"], "_at": {"vercel": now - 100}}))
    assert sp.free_proven("vercel", "meta/x", cat, now)
    assert not sp.free_proven("vercel", "meta/paid", cat, now)                  # listed models only
    assert not sp.free_proven("vercel", "meta/x", cat, now + sp.PROOF_TTL_S + 200)   # stale after 24 h
    cat.write_text(json.dumps({"vercel": ["meta/x"]}))
    assert not sp.free_proven("vercel", "meta/x", cat, now)                    # ids without an `_at` stamp prove nothing
    cat.write_text(json.dumps({"vercel": "meta/x", "_at": {"vercel": now}}))
    assert not sp.free_proven("vercel", "meta/x", cat, now)                    # malformed list
    cat.write_text("{broken")
    assert not sp.free_proven("vercel", "meta/x", cat, now)
    cat.write_text(json.dumps({"vercel": ["meta/x"], "_at": {"vercel": "yesterday"}}))
    assert not sp.free_proven("vercel", "meta/x", cat, now)


def test_in_process_proof_expires_and_is_per_provider(tmp_path):
    now = time.time()
    sp.record_proof("nous", ["a/b"], now)
    cat = tmp_path / "none.json"
    assert sp.free_proven("nous", "a/b", cat, now + 10) and not sp.free_proven("nous", "a/c", cat, now + 10)
    assert not sp.free_proven("vercel", "a/b", cat, now + 10)
    assert not sp.free_proven("nous", "a/b", cat, now + sp.PROOF_TTL_S + 5)


def test_paid_usage_tripwire():
    assert sp.paid_usage({"usage": {"cost": 0.0001}}) and sp.paid_usage({"usage": {"cost": 3}})
    for ok in ({"usage": {"cost": 0}}, {"usage": {"cost": 0.0}}, {"usage": {}}, {"usage": None}, {}, None, "x",
               {"usage": {"cost": "0.5"}}, {"usage": {"cost": True}}, {"usage": {"cost": -1}}):
        assert not sp.paid_usage(ok), ok


# ---------------------------------------------------------------- free_pool: refresh, discovery, call guard, render
def _vercel_payload():
    return {"data": [vrow("meta/llama-free"), vrow("openai/gpt-paid", "0.1", "0.2")]}


def fake_get(extra=None):
    """A GET that serves synthetic catalogs; records every URL so tests can assert nothing else was fetched."""
    seen = []

    def get(url, headers, timeout=30):
        seen.append(url)
        if url.startswith(sp.VERCEL):
            return _vercel_payload()
        if url.startswith(sp.OPENCODE):
            return {"data": [{"id": "glm-5-free"}, {"id": "gpt-5"}]}
        if url.startswith(sp.NOUS):
            return {"data": [nrow("stealth/tinsel-alpha"), nrow("nous/paid", "0.1", "0.1")]}
        if url.startswith(sp.MISTRAL):
            return {"data": [{"id": "mistral-small-latest"}, {"id": "mistral-large-latest"}]}
        if "models.github.ai/catalog" in url:
            return [{"id": "meta/Llama-3.3-70B-Instruct"}, {"id": "openai/gpt-4.1"}]
        if "/ai/models/search" in url:
            page = int(url.rsplit("&page=", 1)[1]) if "&page=" in url else 1
            names = {1: ["@cf/meta/llama-3.3-70b-instruct-fp8-fast"], 2: ["@cf/qwen/qwq-32b"]}[page]
            return {"result": [{"name": n, "task": {"name": "Text Generation"}} for n in names],
                    "result_info": {"total_pages": 2}}
        if extra and url in extra:
            return extra[url]
        raise OSError("unexpected url " + url)
    get.seen = seen
    return get


def test_refresh_catalogs_keyless_providers_only_without_credentials():
    get = fake_get()
    out = fp.refresh_catalogs(get)
    assert out == {"vercel": ["meta/llama-free"], "opencode": ["glm-5-free"]}
    assert not any("nousresearch" in u or "mistral" in u or "github" in u or "cloudflare" in u for u in get.seen)
    doc = json.loads(fp.CATALOGS.read_text())
    assert set(doc["_at"]) == {"vercel", "opencode"} and doc["vercel"] == ["meta/llama-free"]
    assert sp.free_proven("vercel", "meta/llama-free", fp.CATALOGS) and not sp.free_proven("vercel", "openai/gpt-paid", fp.CATALOGS)


def test_refresh_catalogs_with_every_credential_reads_all_six(monkeypatch):
    for k in ("NOUS_API_KEY", "MISTRAL_API_KEY", "GITHUB_MODELS_TOKEN", "CLOUDFLARE_API_TOKEN"):
        monkeypatch.setenv(k, FAKE_KEY)
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", ACCT)
    out = fp.refresh_catalogs(fake_get())
    assert out["nous"] == ["stealth/tinsel-alpha"] and out["mistral"] == ["mistral-small-latest"]
    assert out["github"] == ["meta/Llama-3.3-70B-Instruct"]
    assert out["cloudflare"] == ["@cf/meta/llama-3.3-70b-instruct-fp8-fast", "@cf/qwen/qwq-32b"]   # paged
    assert set(json.loads(fp.CATALOGS.read_text())["_at"]) == set(sp.PROVIDERS)


def test_refresh_catalogs_keeps_old_entries_and_swallows_network_errors(monkeypatch):
    fp.CATALOGS.write_text(json.dumps({"nim": ["x/y"], "mistral": ["mistral-small-latest"], "_at": {"mistral": 1.0}}))

    def boom(url, headers, timeout=30):
        raise OSError("network down")
    assert fp.refresh_catalogs(boom) == {}
    assert json.loads(fp.CATALOGS.read_text())["nim"] == ["x/y"]                 # untouched when nothing was read


def test_fetch_free_catalog_returns_none_on_bad_payload_or_error(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", FAKE_KEY)
    assert fp.fetch_free_catalog("mistral", lambda u, h: "<html>stub</html>") == []
    assert fp.fetch_free_catalog("mistral", lambda u, h: (_ for _ in ()).throw(ValueError("not json"))) is None
    assert fp.fetch_free_catalog("nous", lambda u, h: pytest.fail("no key: must not fetch")) is None


def test_discovered_adds_prefixed_candidates_for_each_provider(monkeypatch):
    fp.CATALOGS.write_text(json.dumps({
        "vercel": ["meta/llama-free"], "nous": ["stealth/tinsel-alpha"], "mistral": ["mistral-small-latest"],
        "github": ["meta/Llama-3.3-70B-Instruct"], "cloudflare": ["@cf/qwen/qwq-32b"], "opencode": ["glm-5-free"],
        "_at": {}}))
    by = {c[0]: c for c in fp.discovered()}
    assert by["vercel-llama-free"][1:4] == (sp.VERCEL, "VERCEL_AI_GW_KEY", "meta/llama-free")
    assert by["nous-tinsel-alpha"][2] == "NOUS_API_KEY"
    assert by["mistral-mistral-small-latest"][1] == sp.MISTRAL
    assert by["gh-llama-3.3-70b-instruct"][4] == 8000                              # GitHub's 8k window
    assert by["cf-qwq-32b"][1] == sp.CLOUDFLARE and by["cf-qwq-32b"][4] == 32768
    assert by["zen-glm-5-free"][2] == "OPENCODE_ZEN_API_KEY"
    assert not any(sp.GOOGLE.search(c[0] + c[3]) for c in by.values())


def test_discovered_drops_google_closed_and_malformed_catalog_entries():
    fp.CATALOGS.write_text(json.dumps({"vercel": ["google/gemini-free", "meta/llama-free", "anthropic/claude-free", 7, None],
                                       "mistral": "not-a-list", "github": ["google/gemma-3", "meta/Llama-guard"]}))
    names = [c[0] for c in fp.discovered()]
    assert names == ["vercel-llama-free"]


def test_every_prefix_maps_to_its_quota_bucket_and_limits_exist():
    expect = {"vercel": "vercel-x", "nous": "nous-x", "mistral": "mistral-x", "github": "gh-x", "cloudflare": "cf-x", "opencode": "zen-x"}
    for prov, name in expect.items():
        assert name.startswith(sp.PROVIDERS[prov]["prefix"] + "-")
        assert fp.bucket(name) == prov
        lim = fp.limits(prov)
        assert lim.get("req"), f"{prov}: limits.json has no request window"
        assert all(isinstance(v, (int, float)) and v > 0 for w in lim.values() for v in w.values())
    # one account bucket per provider: two models share it, so a 429 benches the whole provider
    assert fp.bucket("vercel-a") == fp.bucket("vercel-b")
    assert fp.bucket("groq-gpt-oss-20b") != fp.bucket("groq-qwen3.8-27b")          # unchanged behaviour for Groq


def test_limits_json_is_valid_for_the_new_accounts():
    doc = json.loads((HERE / "limits.json").read_text())
    for prov in sp.PROVIDERS:
        acct = doc["accounts"][prov]
        assert isinstance(acct, dict) and acct.get("rpm"), prov
        assert all(isinstance(v, (int, float)) for k, v in acct.items() if k != "basis"), prov
        assert isinstance(acct.get("basis"), str) and acct["basis"], f"{prov}: no basis line"
        assert doc["sources"].get(f"{prov}_docs"), f"{prov}: no provenance line"
    assert doc["accounts"]["mistral"]["rpm"] <= 60 and doc["accounts"]["mistral"].get("gap_s", 1.0) >= 1.0
    assert not any(sp.GOOGLE.search(k) for k in doc["accounts"]) and "cerebras" not in doc["accounts"]
    assert doc["accounts"]["github"]["rpd"] <= 150                                   # worst-case free tier


# ---- call(): the guard is the point
class _Resp:
    def __init__(self, body, status=200):
        self._b, self.status = json.dumps(body).encode(), status
        self.headers = {}

    def read(self, n=-1):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _arm_urlopen(monkeypatch, body, calls):
    def fake(req, timeout=0):
        calls.append(req)
        return _Resp(body)
    monkeypatch.setattr(fp.urllib.request, "urlopen", fake)


def test_call_without_a_key_makes_no_request(monkeypatch):
    calls = []
    _arm_urlopen(monkeypatch, {"choices": []}, calls)
    assert fp.call(sp.MISTRAL, "MISTRAL_API_KEY", "mistral-small-latest", {})[0] == "no-key"
    assert fp.call(sp.CLOUDFLARE, "CLOUDFLARE_API_TOKEN", "@cf/x", {})[0] == "no-key"
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", FAKE_KEY)
    assert fp.call(sp.CLOUDFLARE, "CLOUDFLARE_API_TOKEN", "@cf/x", {})[0] == "no-key"   # token but no account id
    assert calls == []


@pytest.mark.parametrize("prov,env,base", [("vercel", "VERCEL_AI_GW_KEY", sp.VERCEL), ("nous", "NOUS_API_KEY", sp.NOUS)])
def test_guarded_call_without_proof_never_reaches_the_network(monkeypatch, prov, env, base):
    monkeypatch.setenv(env, FAKE_KEY)
    calls = []
    _arm_urlopen(monkeypatch, {"choices": []}, calls)
    status, why, _ = fp.call(base, env, "vendor/free-model", {"messages": []})
    assert status == "no-free-proof" and prov in why and calls == []
    assert FAKE_KEY not in why


def test_guarded_call_with_proof_goes_through_and_a_paid_response_trips_the_wire(monkeypatch):
    monkeypatch.setenv("VERCEL_AI_GW_KEY", FAKE_KEY)
    sp.record_proof("vercel", ["meta/llama-free"])
    calls = []
    _arm_urlopen(monkeypatch, {"choices": [{"message": {"content": "hi"}}], "usage": {"cost": 0}}, calls)
    status, out, _ = fp.call(sp.VERCEL, "VERCEL_AI_GW_KEY", "meta/llama-free", {"messages": []})
    assert status == 200 and out["usage"]["cost"] == 0 and len(calls) == 1
    assert calls[0].full_url == sp.VERCEL + "/chat/completions"
    assert calls[0].headers["Authorization"] == f"Bearer {FAKE_KEY}"
    # a model the catalog did not list is refused even though another model is proven
    assert fp.call(sp.VERCEL, "VERCEL_AI_GW_KEY", "openai/gpt-paid", {"messages": []})[0] == "no-free-proof" and len(calls) == 1
    # the host billed a "free" call: status paid, body withheld
    _arm_urlopen(monkeypatch, {"choices": [], "usage": {"cost": 0.002}}, calls)
    status, why, _ = fp.call(sp.VERCEL, "VERCEL_AI_GW_KEY", "meta/llama-free", {"messages": []})
    assert status == "paid" and "usage.cost" in why


def test_unguarded_provider_call_resolves_cloudflare_and_sends_no_proof_check(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", FAKE_KEY)
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", ACCT)
    calls = []
    _arm_urlopen(monkeypatch, {"choices": []}, calls)
    assert fp.call(sp.CLOUDFLARE, "CLOUDFLARE_API_TOKEN", "@cf/qwen/qwq-32b", {"messages": []})[0] == 200
    assert calls[0].full_url == f"https://api.cloudflare.com/client/v4/accounts/{ACCT}/ai/v1/chat/completions"


def _cands(prov, model="vendor/free-model"):
    spec = sp.PROVIDERS[prov]
    return [(f"{spec['prefix']}-test", spec["base"], spec["env"], model, 131072)]


def _render(tmp_path, cands, proof=None):
    pool = {c[0]: {"name": c[0], "tool_call": True, "tool_s": 1.0, "tool_status": "ok", "max_ok_tokens": 100000} for c in cands}
    out = tmp_path / "c.yaml"
    fp.render(out=out, pool=pool, cands=cands, proof=proof)
    return yaml.safe_load(out.read_text()), out.read_text()


def test_render_omits_credit_bearing_backends_without_proof_and_includes_with_proof(tmp_path):
    cands = _cands("vercel") + _cands("mistral", "mistral-small-latest") + _cands("nous", "stealth/x")
    cfg, _ = _render(tmp_path, cands, proof=lambda prov, mid: False)
    names = {m["name"] for m in cfg["providers"]["models"]}
    assert "mistral-test" in names and "vercel-test" not in names and "nous-test" not in names
    cfg, _ = _render(tmp_path, cands, proof=lambda prov, mid: prov == "vercel")
    names = {m["name"] for m in cfg["providers"]["models"]}
    assert "vercel-test" in names and "nous-test" not in names


def test_render_skips_cloudflare_without_an_account_and_fills_the_url_with_one(tmp_path, monkeypatch):
    cands = _cands("cloudflare", "@cf/qwen/qwq-32b") + _cands("mistral", "mistral-small-latest")
    cfg, text = _render(tmp_path, cands)
    assert "cf-test" not in {m["name"] for m in cfg["providers"]["models"]} and "{CLOUDFLARE" not in text
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", ACCT)
    cfg, text = _render(tmp_path, cands)
    cf = next(m for m in cfg["providers"]["models"] if m["name"] == "cf-test")
    assert cf["backend_refs"][0]["base_url"].startswith(f"https://api.cloudflare.com/client/v4/accounts/{ACCT}/")
    assert cf["backend_refs"][0]["name"] == "cloudflare" and cf["backend_refs"][0]["api_key_env"] == "CLOUDFLARE_API_TOKEN"


def test_rendered_config_never_embeds_a_key_value(tmp_path, monkeypatch):
    for k in ("MISTRAL_API_KEY", "VERCEL_AI_GW_KEY", "CLOUDFLARE_API_TOKEN"):
        monkeypatch.setenv(k, FAKE_KEY)
    cfg, text = _render(tmp_path, _cands("mistral", "mistral-small-latest"))
    assert FAKE_KEY not in text and "MISTRAL_API_KEY" in text


def test_committed_config_and_deploy_script_pass_the_no_google_guard_and_allow_every_new_key():
    import no_google_guard
    assert no_google_guard.main([str(HERE / "config.yaml"), str(HERE / "deploy.sh")]) == 0
    deploy = (HERE / "deploy.sh").read_text()
    for name in ("VERCEL_AI_GW_KEY", "NOUS_API_KEY", "MISTRAL_API_KEY", "GITHUB_MODELS_TOKEN", "CLOUDFLARE_API_TOKEN",
                 "OPENCODE_ZEN_API_KEY"):
        assert f"--allow {name}" in deploy, name
    assert not any(k in deploy for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY"))


# ---------------------------------------------------------------- sync_boat_pool: all providers round-trip
def brow(q=0.9, rel=1.0, p50=3.0, **extra):
    return {"quality_hard": q, "reliability": rel, "total_p50": p50, "cycle": "srfree-c00002", **extra}


def best(entries, tmp_path):
    doc = {"at": "2026-12-06T00:00:00Z", "cycle": "srfree-c00002", "pool": list(entries), "size": len(entries), "rows": dict(entries)}
    p = tmp_path / "best.json"
    p.write_text(json.dumps(doc))
    return sb.load_best(p)


@pytest.mark.parametrize("entry,prefix", [
    ("vercel/meta/llama-free", "vercel-"), ("nous/stealth/tinsel-alpha", "nous-"), ("mistral/mistral-small-latest", "mistral-"),
    ("github/meta/Llama-3.3-70B-Instruct", "gh-"), ("cloudflare/@cf/qwen/qwq-32b", "cf-"), ("opencode/glm-5-free", "zen-")])
def test_reconcile_names_and_maps_every_new_provider(tmp_path, entry, prefix):
    prov = entry.split("/", 1)[0]
    row = brow(price_zero=True) if prov in sp.GUARDED else brow()
    plan = sb.reconcile(best({entry: row}, tmp_path))
    e = plan["entries"][0]
    assert e["status"] == "new" and e["name"].startswith(prefix), e
    name, base, env, mid, ctx = e["candidate"]
    assert base == sp.PROVIDERS[prov]["base"] and env == sp.PROVIDERS[prov]["env"] and mid == entry.split("/", 1)[1]
    assert re_ok(name)
    assert e["bucket"] == prov and e["rpm_cap"] and e["keyless"] is False


def re_ok(name):
    import re
    return re.fullmatch(r"[a-z0-9.\-]+", name) is not None


@pytest.mark.parametrize("prov", sp.GUARDED)
def test_credit_bearing_entries_without_price_zero_are_excluded(tmp_path, prov):
    entries = {f"{prov}/vendor/model-a": brow(), f"{prov}/vendor/model-b": brow(price_zero=False),
               f"{prov}/vendor/model-c": brow(price_zero="true"), f"{prov}/vendor/model-d": brow(price_zero=True)}
    plan = sb.reconcile(best(entries, tmp_path))
    st = {e["model"]: e for e in plan["entries"]}
    assert st["vendor/model-a"]["status"] == st["vendor/model-b"]["status"] == st["vendor/model-c"]["status"] == "excluded"
    assert "no $0 proof" in st["vendor/model-a"]["reason"]
    assert st["vendor/model-d"]["status"] == "new"
    assert plan["pool_rows"][st["vendor/model-d"]["name"]]["boat"]["price_zero"] is True


def test_non_credit_providers_do_not_need_price_zero(tmp_path):
    plan = sb.reconcile(best({"mistral/mistral-small-latest": brow(), "opencode/glm-5-free": brow()}, tmp_path))
    assert [e["status"] for e in plan["entries"]] == ["new", "new"]
    assert "price_zero" not in plan["pool_rows"]["mistral-mistral-small-latest"]["boat"]


@pytest.mark.parametrize("entry", ["gemini/gemini-2.5-pro", "google/gemini-flash", "cerebras/llama-4-scout",
                                   "mistral/gemini-3-proxy", "github/google/gemma-3-27b", "vercel/google/gemini-3-pro",
                                   "opencode/gemini-3-pro-free", "cloudflare/@cf/google/gemma-7b-it"])
def test_google_and_cerebras_boat_entries_are_always_excluded(tmp_path, entry):
    plan = sb.reconcile(best({entry: brow(price_zero=True)}, tmp_path))
    e = plan["entries"][0]
    assert e["status"] == "excluded" and e["reason"], e
    assert plan["boat_candidates"]["extra"] == []


def test_boat_ranking_prefers_quality_then_ttft_then_total(tmp_path, monkeypatch):
    entries = {"mistral/mistral-small-latest": brow(q=0.8, p50=2.0, ttft_p50=1.5),
               "opencode/glm-5-free": brow(q=0.8, p50=3.0, ttft_p50=0.4),      # same quality, faster first token wins
               "github/meta/Llama-3.3-70B-Instruct": brow(q=0.95, p50=9.0)}
    monkeypatch.setattr(fp, "MAX_REFS", len(fp.LOCAL) + 2)                    # budget of two: the worst-ranked one is cut
    plan = sb.reconcile(best(entries, tmp_path))
    st = {e["boat"]: e["status"] for e in plan["entries"]}
    assert st["github/meta/Llama-3.3-70B-Instruct"] == st["opencode/glm-5-free"] == "new"
    assert st["mistral/mistral-small-latest"] == "excluded"


def test_thirty_two_ref_cap_still_holds_with_many_new_provider_entries(tmp_path):
    entries = {f"mistral/open-mistral-{i}": brow(q=0.9 + i / 1000) for i in range(60)}
    plan = sb.reconcile(best(entries, tmp_path))
    kept = [e for e in plan["entries"] if e["status"] != "excluded"]
    assert len(kept) == fp.MAX_REFS - len(fp.LOCAL)
    over = [e for e in plan["entries"] if e["status"] == "excluded"]
    assert len(over) == 60 - len(kept) and all("cap" in e["reason"] for e in over)
    assert min(e["quality_hard"] for e in kept) >= max(e["quality_hard"] for e in over)   # the best rows stay


def test_boat_best_with_all_six_providers_renders_a_valid_guarded_config(tmp_path):
    entries = {"vercel/meta/llama-free": brow(price_zero=True), "nous/stealth/tinsel-alpha": brow(price_zero=True),
               "mistral/mistral-small-latest": brow(), "github/meta/Llama-3.3-70B-Instruct": brow(),
               "opencode/glm-5-free": brow(), "cloudflare/@cf/qwen/qwq-32b": brow()}
    plan = sb.reconcile(best(entries, tmp_path))
    assert {e["status"] for e in plan["entries"]} == {"new"}
    import os
    os.environ["CLOUDFLARE_ACCOUNT_ID"] = ACCT
    try:
        cfg, text, _ = sb.render_candidate(plan, tmp_path)
    finally:
        os.environ.pop("CLOUDFLARE_ACCOUNT_ID", None)
    assert sb.validate_config(cfg, text, proof=sb.zero_proof(plan)) == []
    names = {m["name"] for m in cfg["providers"]["models"]}
    assert {"vercel-llama-free", "nous-tinsel-alpha", "mistral-mistral-small-latest", "gh-llama-3.3-70b-instruct",
            "zen-glm-5-free", "cf-qwq-32b"} <= names
    assert all(len(d["modelRefs"]) <= fp.MAX_REFS for d in cfg["routing"]["decisions"])
    assert fp.sp.GOOGLE.search(text) is None


def test_validate_config_flags_unproven_guarded_backends_and_unresolved_cloudflare(tmp_path):
    plan = sb.reconcile(best({"mistral/mistral-small-latest": brow()}, tmp_path))
    cfg, text, _ = sb.render_candidate(plan, tmp_path)
    broken = json.loads(json.dumps(cfg))
    m = broken["providers"]["models"]
    m[0]["backend_refs"][0]["base_url"] = sp.VERCEL
    m[0]["provider_model_id"] = "openai/gpt-paid"
    m[1]["backend_refs"][0]["base_url"] = sp.CLOUDFLARE
    bad = " | ".join(sb.validate_config(broken, text, proof=lambda p, mid: False))
    assert "vercel backend without a $0 proof" in bad and "unresolved Cloudflare account id" in bad


def test_zero_proof_trusts_only_the_models_boat_marked_price_zero(tmp_path):
    plan = sb.reconcile(best({"vercel/meta/llama-free": brow(price_zero=True), "vercel/openai/gpt-paid": brow()}, tmp_path))
    proof = sb.zero_proof(plan)
    assert proof("vercel", "meta/llama-free") and not proof("vercel", "openai/gpt-paid") and not proof("nous", "meta/llama-free")


def test_every_provider_in_the_boat_map_has_a_key_name_or_is_keyless():
    for prov, (pfx, base, env) in sb.PROVIDERS.items():
        assert pfx and base and (env is None or env.isupper()), prov
    assert set(sp.PROVIDERS) <= set(sb.PROVIDERS)
    assert {"gemini", "google", "cerebras"} <= set(sb.DEAD_PROVIDERS) and not ({"gemini", "google", "cerebras"} & set(sb.PROVIDERS))


# ---------------------------------------------------------------- eval_free refusals and score classes
def _eval_free():
    import eval_free
    return eval_free


def test_eval_free_refuses_google_and_unproven_guarded_models_before_any_request(monkeypatch):
    ef = _eval_free()
    monkeypatch.setenv("VERCEL_AI_GW_KEY", FAKE_KEY)
    monkeypatch.setenv("NOUS_API_KEY", FAKE_KEY)
    opened = []
    monkeypatch.setattr(ef.urllib.request, "urlopen", lambda *a, **k: opened.append(a) or pytest.fail("network"))
    with pytest.raises(PermissionError, match="Google"):
        ef.call("vercel", "google/gemini-3-pro", "hi")
    with pytest.raises(PermissionError, match="\\$0"):
        ef.call("vercel", "openai/gpt-paid", "hi")
    with pytest.raises(PermissionError, match="\\$0"):
        ef.call("nous", "nous/hermes-paid", "hi")
    assert opened == []
    assert not any(sp.GOOGLE.search(k + str(v)) for k, v in ef.BASES.items())
    assert not any(sp.GOOGLE.search(k) for k in ef.MODELS)


def test_eval_free_bases_cover_every_new_provider_with_matching_envs():
    ef = _eval_free()
    for prov, spec in sp.PROVIDERS.items():
        base, env, _ = ef.BASES[prov]
        assert base == spec["base"] and env == spec["env"], prov


def test_score_free_class_covers_every_provider_without_keyerror():
    import score
    for prov in sp.PROVIDERS:
        assert prov in score.FREE_CLASS, prov
    assert score.FREE_CLASS["vercel"] == score.FREE_CLASS["nous"] == "free-credit"
    assert "gemini" not in score.FREE_CLASS and "google" not in score.FREE_CLASS


# ---------------------------------------------------------------- Boat shim
def test_boat_shim_tables_match_the_provider_table_and_pace_within_limits():
    assert set(shim.CONC) == set(shim.GAP) == set(sp.PROVIDERS)
    assert shim.prov_extra()[sp.MISTRAL] == "mistral" and shim.prov_extra()[sp.CLOUDFLARE] == "cloudflare"
    assert shim.free_router_extra()["github"] == (sp.GITHUB, "GITHUB_MODELS_TOKEN")
    assert shim.GAP["mistral"] >= 1.0 and shim.CONC["nous"] == shim.CONC["github"] == shim.CONC["mistral"] == 1
    assert shim.check() == []


def test_boat_shim_inventory_and_catalogs_doc_carry_the_zero_proof(monkeypatch):
    for k in ("NOUS_API_KEY", "MISTRAL_API_KEY"):
        monkeypatch.setenv(k, FAKE_KEY)
    inv = shim.inventory(fp, fake_get())
    assert inv["vercel"] == {"listed": 1, "free": 1, "models": ["meta/llama-free"], "price_zero": True}
    assert inv["mistral"]["price_zero"] is False and inv["opencode"]["models"] == ["glm-5-free"]
    assert "github" not in inv and "cloudflare" not in inv                         # no key: skipped silently
    assert sp.free_proven("vercel", "meta/llama-free", fp.CATALOGS) and not sp.free_proven("vercel", "openai/gpt-paid", fp.CATALOGS)
    assert shim.price_zero_models(inv) == ["nous/stealth/tinsel-alpha", "vercel/meta/llama-free"]
    doc = shim.catalogs_doc(inv, {"nim": ["a/b"]})
    assert doc["nim"] == ["a/b"] and doc["vercel"] == ["meta/llama-free"] and set(doc["_at"]) == {"vercel", "nous", "mistral", "opencode"}
    assert "price_zero" not in doc


def test_boat_shim_inventory_records_errors_without_leaking_the_key(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", FAKE_KEY)

    def broken(prov, get):
        raise RuntimeError("boom")
    monkeypatch.setattr(fp, "fetch_free_catalog", broken)
    inv = shim.inventory(fp, lambda *a: {})
    assert set(inv) == set(sp.PROVIDERS) and all("error" in v for v in inv.values())
    assert FAKE_KEY not in json.dumps(inv)


def _run_shim(cmd, capsys):
    import runpy
    old = sys.argv
    sys.argv = ["boat_shim.py", cmd]
    try:
        runpy.run_path(str(HERE / "boat_shim.py"), run_name="__main__")
    except SystemExit as e:
        assert e.code in (0, None), e.code
    finally:
        sys.argv = old
    return capsys.readouterr().out


def test_boat_shim_cli_env_tables_check(capsys):
    env = _run_shim("env", capsys).split()
    assert "NOUS_API_KEY" in env and "CLOUDFLARE_ACCOUNT_ID" in env and not any(sp.GOOGLE.search(n) for n in env)
    tables = json.loads(_run_shim("tables", capsys))
    assert set(tables) == {"PROV", "CONC", "GAP", "free_router_PROV"} and tables["PROV"][sp.VERCEL] == "vercel"
    assert _run_shim("check", capsys).strip() == "ok"


def test_boat_sync_patch_adds_no_secret_google_or_cerebras_line():
    import re
    added = [ln[1:] for ln in (HERE / "boat-sync.patch").read_text().splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    body = "\n".join(added)
    assert "boat_shim" in body and "free_proven" in body or "PROOF" in body
    assert not sp.GOOGLE.search(body) and "cerebras" not in body.lower()
    assert not re.search(r"(sk-|ghp_|github_pat_|xox[bp]-|AIza)[A-Za-z0-9_\-]{10,}", body)
    assert not re.search(r"[0-9a-f]{32}", body) and str(Path.home()) not in body
