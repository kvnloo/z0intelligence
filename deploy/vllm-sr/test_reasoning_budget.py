"""gpt-oss reasoning must not exhaust a small max_tokens (empty content)."""
from __future__ import annotations

import sys
from pathlib import Path

SR_DIR = Path(__file__).resolve().parent
if str(SR_DIR) not in sys.path:
    sys.path.insert(0, str(SR_DIR))

import free_pool as fp  # noqa: E402
from functional_sr import registry, upstream  # noqa: E402


def _ep(**kw):
    base = dict(base_url="http://x/v1", id="vllm-sr/b/groq-gpt-oss-20b", model="openai/gpt-oss-20b", family="gpt-oss", kind="sr_free")
    base.update(kw)
    return registry.Endpoint(**base) if hasattr(registry, "Endpoint") else None


def _body(**kw):
    return {"model": "vllm-sr/auto", "messages": [{"role": "user", "content": "x"}], **kw}


def test_gpt_oss_small_budget_gets_low_effort_even_without_structured_hint():
    out = upstream.upstream_body(_ep(), _body(max_tokens=512))
    assert out["reasoning_effort"] == "low"
    assert "chat_template_kwargs" not in out


def test_gpt_oss_adequate_budget_untouched():
    out = upstream.upstream_body(_ep(), _body(max_tokens=upstream.REASONING_MIN_MAX_TOKENS))
    assert "reasoning_effort" not in out


def test_caller_reasoning_effort_respected():
    out = upstream.upstream_body(_ep(), _body(max_tokens=512, reasoning_effort="high"))
    assert out["reasoning_effort"] == "high"


def test_non_reasoning_endpoint_untouched_at_512():
    ep = _ep(id="vllm-sr/b/groq-llama", model="llama-3.3-70b", family="llama")
    assert "reasoning_effort" not in upstream.upstream_body(ep, _body(max_tokens=512))


def test_free_pool_broadcast_helper():
    assert fp.reasoning_effort_for("openai/gpt-oss-120b", 512)
    assert not fp.reasoning_effort_for("openai/gpt-oss-120b", 2048)
    assert not fp.reasoning_effort_for("llama-3.3-70b", 512)
