"""Minimal OpenAI-compatible chat client over http.client: cancellable (closing the socket aborts an in-flight call), stdlib only."""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import direct
from .registry import Endpoint

# Our own control fields never reach a provider.
CONTROL_KEYS = ("tier", "privacy_tier", "sanitized", "allow_paid", "lanes", "functional_sr", "turbo")

# Mechanical / structured / local routes where reasoning/thinking tokens burn 80-89% of budget for zero gain.
NO_THINK_ROUTES = frozenset({
    "vllm-sr/free-classify",
    "vllm-sr/free-extract",
    "vllm-sr/free-format",
    "vllm-sr/local",
})
NO_THINK_MAX_TOKENS = 256
# gpt-oss style reasoning models spend max_tokens on reasoning first; below this budget they can return content="".
REASONING_MIN_MAX_TOKENS = 1024

# Backends that accept `chat_template_kwargs={"enable_thinking": False}` (Qwen3/3.5, GLM, Nemotron, DeepSeek, Kimi, llama.cpp).
_CHAT_TEMPLATE_THINK_RE = re.compile(
    r"(?i)(?:qwen-?3|qwq|glm|nemotron|deepseek|kimi|moonshot|step-?5|minimax|ernie|r1\b|reasoning)"
)
# OpenAI-reasoning / gpt-oss backends that use `reasoning_effort="low"` (and reject `chat_template_kwargs`).
_REASONING_EFFORT_RE = re.compile(
    r"(?i)(?:gpt-oss|\bo[134](?:-mini|-pro|-preview)?\b|gpt-5|gpt-6|codex)"
)
# Groq Qwen3 backends reject `chat_template_kwargs` (HTTP 400) and accept `reasoning_effort="none"`.
_GROQ_QWEN_RE = re.compile(r"(?i)groq[^/\s]*qwen")
# Strict OpenAI/Anthropic/Cohere/Mistral/Groq endpoints that must never receive `chat_template_kwargs`.
_STRICT_NO_CTK_RE = re.compile(
    r"(?i)(?:claude|anthropic|cohere|command-a|north-mini|mistral|openai|gpt-|groq)"
)


class Cancel:
    """Cooperative cancel token. cancel() also closes any socket currently attached, which aborts a blocking read."""

    def __init__(self, parent: "Cancel | None" = None):
        self.event = threading.Event()
        self._conns: set = set()
        self._kids: list = []
        self._lock = threading.Lock()
        if parent is not None:
            with parent._lock:
                parent._kids.append(self)
            if parent.cancelled:
                self.event.set()

    def child(self) -> "Cancel":
        return Cancel(self)

    @property
    def cancelled(self) -> bool:
        return self.event.is_set()

    def attach(self, conn):
        with self._lock:
            self._conns.add(conn)
        if self.cancelled:
            self._close(conn)

    def detach(self, conn):
        with self._lock:
            self._conns.discard(conn)

    @staticmethod
    def _close(conn):
        try:
            if conn.sock is not None:
                conn.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass

    def cancel(self):
        self.event.set()
        with self._lock:
            conns, kids = list(self._conns), list(self._kids)
        for c in conns:
            self._close(c)
        for k in kids:
            k.cancel()


@dataclass
class Reply:
    status: int
    body: dict | None = None
    raw: bytes = b""
    headers: dict = field(default_factory=dict)
    elapsed: float = 0.0
    error: str | None = None
    endpoint: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 200 and self.error is None

    @property
    def text(self) -> str:
        try:
            c = (self.body or {})["choices"][0]
            return (c.get("message") or {}).get("content") or c.get("text") or ""
        except (KeyError, IndexError, TypeError, AttributeError):
            return ""

    @property
    def retryable(self) -> bool:
        return self.status in (0, 408, 413, 429, 500, 502, 503, 504, 529)


def _caller_set_thinking(body: dict) -> bool:
    """True when the caller explicitly specified a thinking / reasoning knob."""
    ctk = body.get("chat_template_kwargs")
    if isinstance(ctk, dict) and "enable_thinking" in ctk:
        return True
    if body.get("reasoning_effort") is not None:
        return True
    if body.get("reasoning") is not None:
        return True
    if body.get("thinking") is not None:
        return True
    return False


def _small_token_budget(body: dict) -> bool:
    for tok_key in ("max_tokens", "max_completion_tokens"):
        val = body.get(tok_key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and 0 < val < REASONING_MIN_MAX_TOKENS:
            return True
    return False


def should_suppress_thinking(ep: Endpoint, body: dict, requested_model: str | None = None) -> bool:
    """True on mechanical/structured/local routes or constrained payloads unless caller explicitly opted in."""
    if _caller_set_thinking(body):
        return False
    req = (requested_model if requested_model is not None else body.get("model") or "").strip().lower()
    if req in NO_THINK_ROUTES or ep.kind == "local":
        return True
    rf = body.get("response_format")
    if rf is not None:
        if not (isinstance(rf, dict) and str(rf.get("type") or "").strip().lower() == "text" and len(rf) == 1):
            return True
    grammar = body.get("grammar")
    if isinstance(grammar, str) and grammar.strip():
        return True
    for tok_key in ("max_tokens", "max_completion_tokens"):
        val = body.get(tok_key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and 0 < val <= NO_THINK_MAX_TOKENS:
            return True
    return False


def apply_thinking_suppression(ep: Endpoint, out: dict, requested_model: str | None = None) -> dict:
    """Inject backend-safe thinking suppression into `out` without sending unsupported params to strict endpoints."""
    ident = f"{ep.id} {ep.model} {ep.family}"
    # gpt-oss / OpenAI-reasoning: a sub-1024 token budget can be fully eaten by reasoning (empty content).
    if (ep.kind != "local" and not _caller_set_thinking(out) and _small_token_budget(out)
            and _REASONING_EFFORT_RE.search(ident)):
        out["reasoning_effort"] = "low"
        return out
    if not should_suppress_thinking(ep, out, requested_model=requested_model):
        return out
    if ep.kind == "local":
        ctk = dict(out["chat_template_kwargs"]) if isinstance(out.get("chat_template_kwargs"), dict) else {}
        ctk["enable_thinking"] = False
        out["chat_template_kwargs"] = ctk
        return out
    if _GROQ_QWEN_RE.search(ident):
        out["reasoning_effort"] = "none"
        return out
    if _REASONING_EFFORT_RE.search(ident):
        out["reasoning_effort"] = "low"
        return out
    if ep.kind in ("sr_free", "boat") and not _STRICT_NO_CTK_RE.search(ident):
        if ep.cascade or _CHAT_TEMPLATE_THINK_RE.search(ident):
            ctk = dict(out["chat_template_kwargs"]) if isinstance(out.get("chat_template_kwargs"), dict) else {}
            ctk["enable_thinking"] = False
            out["chat_template_kwargs"] = ctk
    return out


def upstream_body(ep: Endpoint, body: dict) -> dict:
    requested_model = body.get("model") if isinstance(body.get("model"), str) else ""
    out = {k: v for k, v in body.items() if k not in CONTROL_KEYS}
    out["model"] = ep.model
    if (ep.base_url or "").rstrip("/") == direct.OR_URL:
        out["provider"] = direct.openrouter_zero_price_provider()
    return apply_thinking_suppression(ep, out, requested_model=requested_model)


def _headers(ep: Endpoint, extra: dict | None = None) -> dict:
    h = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "functional-sr/1", **ep.headers}
    key = direct.resolve_key(ep.api_key_env, ep.env_file)
    if key:
        h["Authorization"] = f"Bearer {key}"
    h.update(extra or {})
    return h


def _conn(url: str, timeout: float):
    u = urlsplit(url)
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    host = u.hostname or ""
    # Fast fail-over when a Tailscale peer (e.g. sleeping MBP 100.x.y.z) is unreachable on TCP connect.
    connect_t = min(timeout, 4.0) if host.startswith("100.") else timeout
    conn = cls(u.hostname, u.port, timeout=connect_t)
    if connect_t != timeout:
        orig_connect = conn.connect
        def _fast_connect():
            orig_connect()
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
        conn.connect = _fast_connect
    return conn, u.path.rstrip("/")


def chat(ep: Endpoint, body: dict, timeout: float = 120.0, cancel: Cancel | None = None, extra_headers: dict | None = None) -> Reply:
    t0 = time.monotonic()
    if cancel and cancel.cancelled:
        return Reply(0, error="cancelled", endpoint=ep.id)
    if not ep.base_url:
        return Reply(0, error="no base_url configured", endpoint=ep.id)
    conn, base = _conn(ep.base_url, timeout)
    if cancel:
        cancel.attach(conn)
    try:
        payload = json.dumps(upstream_body(ep, body)).encode()
        conn.request("POST", base + "/chat/completions", payload, _headers(ep, extra_headers))
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        return Reply(resp.status, data if isinstance(data, dict) else None, raw, dict(resp.getheaders()), time.monotonic() - t0, endpoint=ep.id)
    except (OSError, http.client.HTTPException) as e:
        why = "cancelled" if cancel and cancel.cancelled else f"{type(e).__name__}: {e}"
        return Reply(0, error=why, elapsed=time.monotonic() - t0, endpoint=ep.id)
    finally:
        if cancel:
            cancel.detach(conn)
        try:
            conn.close()
        except OSError:
            pass


def open_stream(ep: Endpoint, body: dict, timeout: float = 120.0):
    """POST with stream passthrough. Returns (conn, response); caller reads and closes. Raises OSError on connect failure."""
    conn, base = _conn(ep.base_url, timeout)
    conn.request("POST", base + "/chat/completions", json.dumps(upstream_body(ep, body)).encode(),
                 _headers(ep, {"Accept": "text/event-stream"}))
    return conn, conn.getresponse()


def get_json(url: str, timeout: float = 2.0) -> dict:
    """Reachability probe: {ok, status, ms, error}. Never raises."""
    t0 = time.monotonic()
    try:
        conn, base = _conn(url, timeout)
        try:
            conn.request("GET", base or "/", headers={"User-Agent": "functional-sr/1"})
            r = conn.getresponse()
            raw = r.read()
        finally:
            conn.close()
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        return {"ok": 200 <= r.status < 300, "status": r.status, "ms": round((time.monotonic() - t0) * 1000), "data": data}
    except (OSError, http.client.HTTPException, ValueError) as e:
        return {"ok": False, "status": 0, "ms": round((time.monotonic() - t0) * 1000), "error": f"{type(e).__name__}: {e}", "data": None}
