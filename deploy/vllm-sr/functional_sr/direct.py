"""Direct zero-cost provider dispatch for Functional SR on Studio (zero MBP dependency).

Resolves pure-$0 free backends (Groq, NVIDIA NIM, Kilo, OpenRouter :free) directly
over HTTPS when local API keys are available (os.environ or ~/.hermes/.env), so
Studio's :8749 control plane stays 100% live 24/7 even when MBP (:30899) sleeps.

Security invariants:
  - Strict $0 URL allowlist (Groq, NIM, Kilo, OpenRouter :free only).
  - Credit-bearing or paid hosts (Vercel, Nous, Cerebras, OpenAI, Anthropic) are never allowed.
  - OpenRouter direct endpoints require a ':free' model id and inject max_price=0 on every body.
  - Google/Gemini models remain unconditionally banned (O19).
  - Secret values are read lazily in memory and never stored on Endpoint or serialized anywhere.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Mapping

GROQ_URL = "https://api.groq.com/openai/v1"
NIM_URL = "https://integrate.api.nvidia.com/v1"
KILO_URL = "https://api.kilo.ai/api/gateway"
OR_URL = "https://openrouter.ai/api/v1"

ALLOWED_DIRECT_URLS = frozenset({GROQ_URL, NIM_URL, KILO_URL, OR_URL})

_GOOGLE_RE = re.compile(
    r"gemini|google|generativelanguage|aiplatform|vertex|palm|bard|gemma|GOOGLE_API_KEY|GEMINI_API_KEY",
    re.I,
)

# Canonical 4-model Groq free fleet (including safeguard-20b = +1,000 RPD / +200k TPD).
BUILTIN_GROQ_DIRECT: dict[str, tuple[str, str, str]] = {
    "groq-gpt-oss-120b": (GROQ_URL, "openai/gpt-oss-120b", "GROQ_API_KEY"),
    "groq-qwen3.8-27b": (GROQ_URL, "qwen/qwen3.8-27b", "GROQ_API_KEY"),
    "groq-gpt-oss-20b": (GROQ_URL, "openai/gpt-oss-20b", "GROQ_API_KEY"),
    "groq-gpt-oss-safeguard-20b": (GROQ_URL, "openai/gpt-oss-safeguard-20b", "GROQ_API_KEY"),
}

_OPENROUTER_ZERO_PRICE = {
    "max_price": {"prompt": 0, "completion": 0, "request": 0},
    "allow_fallbacks": True,
}


def is_direct_url(url: str) -> bool:
    return (url or "").rstrip("/") in ALLOWED_DIRECT_URLS


def openrouter_zero_price_provider() -> dict:
    return {
        "max_price": dict(_OPENROUTER_ZERO_PRICE["max_price"]),
        "allow_fallbacks": True,
    }


def read_dotenv(path: Path | str | None) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from a local dotenv file. Never raises."""
    if not path:
        return {}
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        out[key] = val
    return out


def resolve_key(
    env_name: str | None,
    env_file: Path | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve an API key from process env first, then optional dotenv. Never logs or raises."""
    if not env_name or env_name == "FREE_ANON_API_KEY":
        return ""
    env = os.environ if environ is None else environ
    val = (env.get(env_name) or "").strip()
    if val:
        return val
    if env_file:
        return (read_dotenv(env_file).get(env_name) or "").strip()
    return ""


def _strip_quotes(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1].strip()
    return val


def _validate_direct_spec(name: str, base_url: str, model_id: str, key_env: str) -> tuple[str, str, str] | None:
    url = base_url.rstrip("/")
    if url not in ALLOWED_DIRECT_URLS:
        return None
    if not model_id or _GOOGLE_RE.search(name) or _GOOGLE_RE.search(model_id):
        return None
    if url == OR_URL and ":free" not in model_id.lower():
        return None
    if url == KILO_URL and (not key_env or key_env == "FREE_ANON_API_KEY"):
        key_env = "KILO_API_KEY"
    return (url, model_id, key_env)


def load_direct_specs(config_yaml: Path | str | None) -> dict[str, tuple[str, str, str]]:
    """Extract {router_name: (base_url, provider_model_id, api_key_env)} from config.yaml + Groq builtins."""
    specs: dict[str, tuple[str, str, str]] = dict(BUILTIN_GROQ_DIRECT)
    if not config_yaml:
        return specs
    try:
        lines = Path(config_yaml).read_text(encoding="utf-8").splitlines()
    except OSError:
        return specs

    in_providers = False
    in_models = False
    models_indent = -1
    item_indent = -1
    cur_name = ""
    cur_model_id = ""
    cur_url = ""
    cur_key = ""

    def flush() -> None:
        nonlocal cur_name, cur_model_id, cur_url, cur_key
        if cur_name and cur_url and cur_model_id:
            valid = _validate_direct_spec(cur_name, cur_url, cur_model_id, cur_key)
            if valid is not None:
                specs[cur_name] = valid
        cur_name = cur_model_id = cur_url = cur_key = ""

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            if in_models:
                flush()
                in_models = False
            in_providers = stripped == "providers:"
            models_indent = -1
            item_indent = -1
            continue
        if not in_providers:
            continue
        if not in_models:
            if stripped == "models:":
                in_models = True
                models_indent = indent
                item_indent = -1
            continue
        if indent <= models_indent and not stripped.startswith("- "):
            flush()
            in_models = False
            continue
        if stripped.startswith("- name:"):
            if item_indent < 0:
                item_indent = indent
            if indent == item_indent:
                flush()
                cur_name = _strip_quotes(stripped.split(":", 1)[1])
            continue
        if not cur_name:
            continue
        if stripped.startswith("provider_model_id:"):
            cur_model_id = _strip_quotes(stripped.split(":", 1)[1])
        elif stripped.startswith("base_url:") and not cur_url:
            cur_url = _strip_quotes(stripped.split(":", 1)[1])
        elif stripped.startswith("api_key_env:") and not cur_key:
            cur_key = _strip_quotes(stripped.split(":", 1)[1])
    flush()
    return specs


def provider_label(url: str) -> str:
    u = (url or "").rstrip("/")
    if u == GROQ_URL:
        return "groq"
    if u == NIM_URL:
        return "nim"
    if u == KILO_URL:
        return "kilo"
    if u == OR_URL:
        return "openrouter"
    return "other"
