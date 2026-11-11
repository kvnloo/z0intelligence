"""Free-provider adapters for sr:free (router, Boat hill-climb, evals): one table, stdlib only, no network at import.

Providers added 2026-12-06 (kanban default/t_62777d2b): Vercel AI Gateway, Nous Portal, Mistral Experiment,
GitHub Models, Cloudflare Workers AI, OpenCode Zen. Each has
  * a base URL and the env var that holds its key (never a value here),
  * a catalog filter that keeps ONLY models we can call for $0 (`free_models`),
  * for the two credit-bearing hosts (vercel, nous) a $0 proof gate: a model is callable only while a fresh
    catalog read lists it as zero-priced, so the $5 gateway credit / Nous credits are never touched.

Owner rules enforced here (O19): no Google/Gemini id ever passes `free_models`; Cerebras is not a provider here
(it answered 402); nothing in this module reads or prints a secret except `api_key()`, which returns it to its caller.
Imported by free_pool.py (router), profiles/eval_free.py (evals) and boat_shim.py (Boat's cycle.py).
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import datetime
from pathlib import Path

VERCEL = "https://ai-gateway.vercel.sh/v1"
NOUS = "https://inference-api.nousresearch.com/v1"
MISTRAL = "https://api.mistral.ai/v1"
GITHUB = "https://models.github.ai/inference"
OPENCODE = "https://opencode.ai/zen/v1"
CLOUDFLARE = "https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/v1"  # template: see resolve_base()

# provider -> router name prefix, base, key env, Boat provider name == provider, default context, per-provider
# Boat pacing. Limits live in limits.json ("accounts"); GAP/CONC are the Boat eval spacing inside those limits.
PROVIDERS = {
    "vercel": {"prefix": "vercel", "base": VERCEL, "env": "VERCEL_AI_GW_KEY", "ctx": 131072, "gap": 3.0, "conc": 2},
    "nous": {"prefix": "nous", "base": NOUS, "env": "NOUS_API_KEY", "ctx": 131072, "gap": 6.0, "conc": 1},
    "mistral": {"prefix": "mistral", "base": MISTRAL, "env": "MISTRAL_API_KEY", "ctx": 131072, "gap": 1.5, "conc": 1},
    "github": {"prefix": "gh", "base": GITHUB, "env": "GITHUB_MODELS_TOKEN", "ctx": 8000, "gap": 6.0, "conc": 1},
    "cloudflare": {"prefix": "cf", "base": CLOUDFLARE, "env": "CLOUDFLARE_API_TOKEN", "ctx": 32768, "gap": 3.0, "conc": 2},
    "opencode": {"prefix": "zen", "base": OPENCODE, "env": "OPENCODE_ZEN_API_KEY", "ctx": 131072, "gap": 3.0, "conc": 2},
}
GUARDED = ("vercel", "nous")  # providers whose key can spend credit: callable only with a fresh $0 proof
# Every env name a deploy/vault allow-list must carry for these providers (names only, never values).
ENV_ALLOW = ("VERCEL_AI_GW_KEY", "AI_GATEWAY_API_KEY", "NOUS_API_KEY", "MISTRAL_API_KEY", "GITHUB_MODELS_TOKEN",
             "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN", "OPENCODE_ZEN_API_KEY")
ENV_ALIASES = {"VERCEL_AI_GW_KEY": ("VERCEL_AI_GW_KEY", "AI_GATEWAY_API_KEY")}
GOOGLE = re.compile(r"gemini|google|gemma|generativelanguage|aiplatform|vertex|\bpalm\b|\bbard\b", re.I)
PROOF_TTL_S = 24 * 3600
CATALOGS_DEFAULT = Path.home() / ".z0int/state/posture/catalogs.json"


def provider_of_base(base):
    """Provider key for a base URL (the Cloudflare template or any resolved account URL), else None."""
    for k, p in PROVIDERS.items():
        if base == p["base"] or (k == "cloudflare" and str(base).startswith("https://api.cloudflare.com/client/v4/accounts/")):
            return k
    return None


# ---------------------------------------------------------------- keys (values stay in-process)
def _auth_path(path=None):
    if path:
        return Path(path)
    home = os.environ.get("HERMES_HOME")
    return (Path(home).expanduser() if home else Path.home() / ".hermes") / "auth.json"


def nous_oauth_state(auth_path=None, now=None):
    """('valid'|'expired'|'absent', key or None) from Hermes' own `nous` login. Only the short-lived agent key is
    used (it expires within ~30 min, so this serves local probes/evals; the router needs a long-lived NOUS_API_KEY).
    The key is returned to the caller in memory and never logged."""
    try:
        st = json.loads(_auth_path(auth_path).read_text())["providers"]["nous"]
        key, exp = st.get("agent_key"), st.get("agent_key_expires_at")
        if not key or str(st.get("inference_base_url", NOUS)).rstrip("/") != NOUS:
            return "absent", None
        left = datetime.fromisoformat(str(exp)).timestamp() - (now or time.time())
        return ("valid", key) if left > 60 else ("expired", None)
    except (OSError, ValueError, KeyError, TypeError):
        return "absent", None


def api_key(env, auth_path=None, now=None):
    """Key value for an env name: the env var (or its alias), else Hermes' Nous login for NOUS_API_KEY. None if absent."""
    for name in ENV_ALIASES.get(env, (env,)):
        if os.environ.get(name):
            return os.environ[name]
    if env == "NOUS_API_KEY":
        return nous_oauth_state(auth_path, now)[1]
    return None


def has_key(env):
    return bool(api_key(env))


def cloudflare_account(environ=None):
    """The Cloudflare account id from env (32 hex chars; anything else is refused so it cannot reshape the URL)."""
    acct = ((environ if environ is not None else os.environ).get("CLOUDFLARE_ACCOUNT_ID") or "").strip().lower()
    return acct if re.fullmatch(r"[0-9a-f]{32}", acct) else None


def resolve_base(base, environ=None):
    """The callable base URL: the Cloudflare template filled with the account id (None when it is unset)."""
    if "{CLOUDFLARE_ACCOUNT_ID}" in base:
        acct = cloudflare_account(environ)
        return base.replace("{CLOUDFLARE_ACCOUNT_ID}", acct) if acct else None
    return base


# ---------------------------------------------------------------- $0 proof for credit-bearing hosts
_PROOF = {}  # provider -> (epoch, frozenset of model ids a catalog read listed as zero-priced)


def record_proof(provider, ids, at=None):
    _PROOF[provider] = (at if at is not None else time.time(), frozenset(ids))


def free_proven(provider, model, catalogs=None, now=None):
    """True when a catalog read within PROOF_TTL_S listed *model* as zero-priced on *provider* (in process or in the
    catalogs file written by free_pool.refresh_catalogs). Providers outside GUARDED need no proof."""
    if provider not in GUARDED:
        return True
    now = time.time() if now is None else now
    p = _PROOF.get(provider)
    if p and now - p[0] <= PROOF_TTL_S and model in p[1]:
        return True
    try:
        doc = json.loads(Path(catalogs or CATALOGS_DEFAULT).read_text())
        at, ids = (doc.get("_at") or {}).get(provider), doc.get(provider)
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(at, (int, float)) and now - at <= PROOF_TTL_S and isinstance(ids, list) and model in ids


# ---------------------------------------------------------------- catalog filters (pure: payload in, ids out)
def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) and x >= 0 else None


def all_zero(node):
    """True when every number found anywhere in a pricing structure is 0 (an unparseable value is not zero)."""
    if isinstance(node, dict):
        return all(all_zero(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return all(all_zero(v) for v in node)
    if isinstance(node, bool) or node is None:
        return True
    if isinstance(node, (int, float, str)):
        try:
            return float(node) == 0  # nan, negative and any non-zero price are not free
        except ValueError:
            return True  # free text ("per token") carries no price
    return False


def zero_priced(pricing, required):
    """Strict $0: every *required* price key is present and 0, and no other number in the structure is above 0.
    A missing price, a non-dict, a nan/negative or an unparseable value is NOT free."""
    if not isinstance(pricing, dict) or not pricing:
        return False
    if any(k not in pricing or _num(pricing[k]) != 0 for k in required):
        return False
    return all_zero(pricing)


def _data(payload):
    if isinstance(payload, dict):
        d = payload.get("data", payload.get("result", payload.get("models", [])))
    else:
        d = payload
    return [m for m in d if isinstance(m, dict)] if isinstance(d, list) else []


def vercel_free(m):
    return m.get("type") == "language" and isinstance(m.get("id"), str) and zero_priced(m.get("pricing"), ("input", "output"))


def nous_free(m):
    """Zero prompt+completion price, not billed to a subscription, text out. Hermes treats subscription rows as free;
    sr:free does not (a subscription is still Kevin's money), so billing_mode of any value rejects."""
    out = (m.get("architecture") or {}).get("output_modalities")
    return (isinstance(m.get("id"), str) and not m.get("billing_mode") and not m.get("generation")
            and (out is None or "text" in out) and zero_priced(m.get("pricing"), ("prompt", "completion")))


MISTRAL_OPEN = re.compile(r"^(mistral-small|codestral|devstral-small|ministral|pixtral|open-mistral|open-mixtral|magistral-small)", re.I)
MISTRAL_NOT_CHAT = re.compile(r"embed|moderation|ocr|voxtral|transcri|tts|classif", re.I)
_DATED = re.compile(r"-(\d{4}|\d{6}|\d{4}-\d{2}-\d{2})$")


def mistral_free(m, ids=frozenset()):
    mid = m.get("id")
    if not isinstance(mid, str) or not MISTRAL_OPEN.search(mid) or MISTRAL_NOT_CHAT.search(mid):
        return False
    if (m.get("capabilities") or {}).get("completion_chat") is False:
        return False
    return not (_DATED.search(mid) and _DATED.sub("", mid) + "-latest" in ids)  # the -latest alias covers its dated twin


GITHUB_OPEN = re.compile(r"^(meta|deepseek|mistral-ai|microsoft|cohere|qwen|ai21-labs|core42)/", re.I)


def github_free(m):
    """Open-weight publishers only (Llama, DeepSeek, Mistral, Phi, Qwen, Cohere); GitHub's own free tier has no price
    field, so the publisher allowlist is the filter. Closed (OpenAI, xAI) and Google ids never match."""
    out = m.get("supported_output_modalities")
    return (isinstance(m.get("id"), str) and bool(GITHUB_OPEN.search(m["id"]))
            and (out is None or "text" in out) and not (set(map(str, out or ())) & {"embeddings", "embedding"}))


def cloudflare_free(m):
    task = (m.get("task") or {}).get("name") if isinstance(m.get("task"), dict) else None
    return isinstance(m.get("name"), str) and m["name"].startswith("@cf/") and task == "Text Generation"


def opencode_free(m):
    """Zen publishes no price in /models; the free SKUs are the ones named *-free (stealth rows without the suffix,
    e.g. big-pickle, are left out until a price is published)."""
    return isinstance(m.get("id"), str) and m["id"].endswith("-free")


def free_models(provider, payload, reject=None):
    """Model ids of *provider*'s catalog *payload* that are free to call. *reject(id) -> bool* adds the caller's own
    closed/non-chat rules; Google/Gemini ids are dropped regardless."""
    rows = _data(payload)
    ids = frozenset(m.get("id") for m in rows if isinstance(m.get("id"), str))
    pick = {"vercel": vercel_free, "nous": nous_free, "github": github_free, "cloudflare": cloudflare_free,
            "opencode": opencode_free, "mistral": lambda m: mistral_free(m, ids)}[provider]
    out = []
    for m in rows:
        mid = m.get("name") if provider == "cloudflare" else m.get("id")
        if isinstance(mid, str) and pick(m) and not GOOGLE.search(mid) and not (reject and reject(mid)) and mid not in out:
            out.append(mid)
    return out


def catalog_request(provider, environ=None):
    """(url, headers) for the provider's model list, or None when its credentials are missing. Vercel and Zen
    publish /models without a key, so none is sent there."""
    h = {"User-Agent": "vllm-sr-free/1", "Accept": "application/json"}
    if provider == "vercel":
        return VERCEL + "/models", h
    if provider == "opencode":
        return OPENCODE + "/models", h
    env = PROVIDERS[provider]["env"]
    key = api_key(env)
    if not key:
        return None
    h["Authorization"] = f"Bearer {key}"
    if provider == "nous":
        return NOUS + "/models", h
    if provider == "mistral":
        return MISTRAL + "/models", h
    if provider == "github":
        return "https://models.github.ai/catalog/models", {**h, "Accept": "application/vnd.github+json",
                                                          "X-GitHub-Api-Version": "2022-11-28"}
    acct = cloudflare_account(environ)
    if not acct:
        return None
    return f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/models/search?task=Text%20Generation&per_page=100", h


def slug(mid):
    """Router-safe model slug: last path segment, no :free, lowercase, [a-z0-9.-] only."""
    s = mid.split("/")[-1].removesuffix(":free").lstrip("@")
    return re.sub(r"[^a-z0-9.\-]+", "-", s.lower()).strip("-")


def paid_usage(resp):
    """A chat response whose usage reports a cost above 0 (Vercel/Nous report `usage.cost`). Missing = not proven paid."""
    u = resp.get("usage") if isinstance(resp, dict) else None
    c = u.get("cost") if isinstance(u, dict) else None
    return isinstance(c, (int, float)) and not isinstance(c, bool) and c > 0
