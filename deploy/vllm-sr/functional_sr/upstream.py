"""Minimal OpenAI-compatible chat client over http.client: cancellable (closing the socket aborts an in-flight call), stdlib only."""
from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .registry import Endpoint

# Our own control fields never reach a provider.
CONTROL_KEYS = ("tier", "privacy_tier", "sanitized", "allow_paid", "lanes", "functional_sr", "turbo")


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


def upstream_body(ep: Endpoint, body: dict) -> dict:
    out = {k: v for k, v in body.items() if k not in CONTROL_KEYS}
    out["model"] = ep.model
    return out


def _headers(ep: Endpoint, extra: dict | None = None) -> dict:
    h = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "functional-sr/1", **ep.headers}
    key = os.environ.get(ep.api_key_env or "")
    if key:
        h["Authorization"] = f"Bearer {key}"
    h.update(extra or {})
    return h


def _conn(url: str, timeout: float):
    u = urlsplit(url)
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    return cls(u.hostname, u.port, timeout=timeout), u.path.rstrip("/")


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
