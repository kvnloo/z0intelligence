from __future__ import annotations

import json
from pathlib import Path
import sys

SR_DIR = Path(__file__).resolve().parent
if str(SR_DIR) not in sys.path:
    sys.path.insert(0, str(SR_DIR))

from functional_sr import direct, registry, server, upstream
from functional_sr.config import Config


def test_load_direct_specs_parses_config_yaml_and_enforces_zero_cost_allowlist(tmp_path):
    specs = direct.load_direct_specs(SR_DIR / "config.yaml")
    assert specs["groq-gpt-oss-120b"] == (direct.GROQ_URL, "openai/gpt-oss-120b", "GROQ_API_KEY")
    assert specs["groq-qwen3.8-27b"] == (direct.GROQ_URL, "qwen/qwen3.8-27b", "GROQ_API_KEY")
    assert specs["groq-gpt-oss-20b"] == (direct.GROQ_URL, "openai/gpt-oss-20b", "GROQ_API_KEY")
    assert specs["groq-gpt-oss-safeguard-20b"] == (direct.GROQ_URL, "openai/gpt-oss-safeguard-20b", "GROQ_API_KEY")
    assert specs["nim-nemotron-3-ultra"] == (direct.NIM_URL, "nvidia/nemotron-3-ultra-550b-a55b", "NVIDIA_API_KEY")
    assert specs["kilo-beam-contributor"] == (direct.KILO_URL, "reflection/beam-contributor", "KILO_API_KEY")
    assert specs["or-nemotron-3-ultra"][0] == direct.OR_URL
    assert ":free" in specs["or-nemotron-3-ultra"][1]

    # Reject credit/paid/Google/non-free OpenRouter specs.
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(
        """providers:
  models:
    - name: or-paid-model
      provider_model_id: openai/gpt-5
      backend_refs:
        - base_url: https://openrouter.ai/api/v1
          api_key_env: OPENROUTER_API_KEY
    - name: nim-gemma-banned
      provider_model_id: google/gemma-4-31b
      backend_refs:
        - base_url: https://integrate.api.nvidia.com/v1
          api_key_env: NVIDIA_API_KEY
    - name: cerebras-credit
      provider_model_id: llama-3.3-70b
      backend_refs:
        - base_url: https://api.cerebras.ai/v1
          api_key_env: CEREBRAS_API_KEY
""",
        encoding="utf-8",
    )
    filtered = direct.load_direct_specs(bad_yaml)
    assert "or-paid-model" not in filtered
    assert "nim-gemma-banned" not in filtered
    assert "cerebras-credit" not in filtered


def test_direct_free_registry_and_upstream_headers_and_openrouter_zero_price(tmp_path, monkeypatch):
    for var in ("GROQ_API_KEY", "NVIDIA_API_KEY", "KILO_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        'GROQ_API_KEY="gsk_test_secret_123"\nNVIDIA_API_KEY=nvapi_test_456\nOPENROUTER_API_KEY=sk_or_test_789\n',
        encoding="utf-8",
    )
    pool_file = tmp_path / "pool.json"
    pool_file.write_text(
        json.dumps(
            {
                "rows": [
                    {"name": "groq-gpt-oss-120b", "tool_status": 200, "tool_call": True, "tool_s": 0.3},
                    {"name": "groq-qwen3.8-27b", "tool_status": 200, "tool_call": True, "tool_s": 0.3},
                    {"name": "groq-gpt-oss-20b", "tool_status": 200, "tool_call": True, "tool_s": 0.3},
                    {"name": "nim-nemotron-3-ultra", "tool_status": 200, "tool_call": True, "tool_s": 0.8},
                    {"name": "kilo-beam-contributor", "tool_status": "boat-verified", "boat_verified": True, "tool_s": 1.2},
                    {"name": "or-nemotron-3-ultra", "tool_status": 200, "tool_call": True, "tool_s": 1.1},
                ]
            }
        ),
        encoding="utf-8",
    )
    cfg = Config(
        pool_json=pool_file,
        limits_json=SR_DIR / "limits.json",
        sr_config_yaml=SR_DIR / "config.yaml",
        boat_best=tmp_path / "missing_best.json",
        live_json=tmp_path / "missing_live.json",
        pace_json=tmp_path / "missing_pace.json",
        direct_free=True,
        env_file=env_file,
    )
    reg = registry.Registry(cfg, now=1_800_000_000.0)

    # All 4 Groq models (including builtin safeguard-20b) are wired directly to api.groq.com.
    for name, expected_model in (
        ("groq-gpt-oss-120b", "openai/gpt-oss-120b"),
        ("groq-qwen3.8-27b", "qwen/qwen3.8-27b"),
        ("groq-gpt-oss-20b", "openai/gpt-oss-20b"),
        ("groq-gpt-oss-safeguard-20b", "openai/gpt-oss-safeguard-20b"),
    ):
        ep = reg.get(f"vllm-sr/b/{name}")
        assert ep is not None
        assert ep.base_url == direct.GROQ_URL
        assert ep.model == expected_model
        assert "gsk_test_secret_123" not in json.dumps(ep.public())
        hdrs = upstream._headers(ep)
        assert hdrs["Authorization"] == "Bearer gsk_test_secret_123"

    # groq-qwen3.8-27b still suppresses thinking via reasoning_effort="none" without chat_template_kwargs.
    qwen_ep = reg.get("vllm-sr/b/groq-qwen3.8-27b")
    qwen_body = upstream.upstream_body(qwen_ep, {"model": "vllm-sr/groq", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 64})
    assert qwen_body["model"] == "qwen/qwen3.8-27b"
    assert qwen_body.get("reasoning_effort") == "none"
    assert "chat_template_kwargs" not in qwen_body

    # OpenRouter direct body ALWAYS forces max_price=0.
    or_ep = reg.get("vllm-sr/b/or-nemotron-3-ultra")
    assert or_ep is not None and or_ep.base_url == direct.OR_URL
    or_body = upstream.upstream_body(or_ep, {"model": "vllm-sr/free", "messages": [{"role": "user", "content": "hi"}]})
    assert or_body["provider"]["max_price"] == {"prompt": 0, "completion": 0, "request": 0}

    # Kilo works keyless without sending "Bearer anonymous".
    kilo_ep = reg.get("vllm-sr/b/kilo-beam-contributor")
    assert kilo_ep is not None and kilo_ep.base_url == direct.KILO_URL
    assert "Authorization" not in upstream._headers(kilo_ep)

    # /health stays status="ok" even when mbp_live is unreachable because direct_free endpoints are live.
    def fake_get_json(url, timeout=2.0):
        if "30899" in url or "30898" in url:
            return {"ok": False, "status": 0, "ms": 2000, "error": "TimeoutError", "data": None}
        return {"ok": True, "status": 200, "ms": 2, "data": {"data": [{"id": "qwen3-1.7b-local"}]}}

    monkeypatch.setattr(upstream, "get_json", fake_get_json)
    app = server.App(cfg)
    h = app.health().body
    assert h["status"] == "ok"
    assert h["direct_free"]["enabled"] is True
    assert h["direct_free"]["groq_direct"] == 4
    assert "groq" in h["direct_free"]["providers"]
    assert "gsk_test_secret_123" not in json.dumps(h)


def test_groq_daily_tpd_429_uses_long_cooldown():
    from functional_sr import saturation

    tracker = saturation.SaturationTracker()
    now = 1_800_000_000.0
    st = tracker.record(
        "vllm-sr/b/groq-qwen3.8-27b",
        status=429,
        is_groq=True,
        now=now,
        error_text="Rate limit reached on tokens per day (TPD): Limit 200000, Used 199895. Please try again in 42m10s.",
    )
    assert st["cooldown_until"] >= now + 2500.0

