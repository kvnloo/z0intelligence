"""HTTP control plane: OpenAI-compatible proxy with a fail-closed privacy gate, /v1/lanes, topology run/compile, /health.

Stdlib http.server + threads, so it runs under launchd with no installed packages. Binds 127.0.0.1:8749 by default
(FUNCTIONAL_SR_PORT / FUNCTIONAL_SR_HOST). Request bodies are never logged.
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import aodl_bridge, direct, outcomes, quota, saturation, security, shield, tokenomics, upstream
from .config import Config
from .registry import TIERS, Registry, _extract_model_ids, _json, _limit_rows, tier_rank

VIRTUAL = {  # virtual model -> (ceiling tier, description)
    "vllm-sr/local": ("T3", "Studio local SLMs only; nothing leaves the host (T0-T3; thinking auto-suppressed unless opted in)"),
    "vllm-sr/voltron": ("T3", "Studio local Voltron-1.3 Arm C Q4 MLX (:11531); nothing leaves the host (T0-T3, ~280 tok/s B=1)"),
    "vllm-sr/private": ("T1", "paid seats only, needs allow_paid (implied by this model); T0-T1"),
    "vllm-sr/free-private": ("T0", "free pool, T0 public (or T1 attested anonymized); refuses anything more sensitive with 403"),
    "vllm-sr/turbo": ("T0", "fastest free first; session context (brief, tv_state, exchanges) is stripped"),
    "vllm-sr/free": ("T0", "free cascade, best first (Groq-first TPM-aware saturation when enabled)"),
    "vllm-sr/groq": ("T0", "Groq-first saturation cascade (120b/qwen3.8-27b/20b) with seamless NIM/Kilo failover"),
    "vllm-sr/free-saturate": ("T0", "TPM-aware saturation cascade driving Groq, NIM 550B, and Kilo toward 100% daily quota"),
    "vllm-sr/free-code": ("T0", "coding-prioritized free saturation cascade (Groq 120b/qwen3.8 -> NIM 550B -> Kilo Beam)"),
    "vllm-sr/free-classify": ("T0", "free classification cascade; thinking auto-suppressed unless opted in"),
    "vllm-sr/free-extract": ("T0", "free structured extraction cascade; thinking auto-suppressed unless opted in"),
    "vllm-sr/free-format": ("T0", "free formatting cascade; thinking auto-suppressed unless opted in"),
    "vllm-sr/auto": ("T3", "tier-aware: picks the best permitted endpoint by O14"),
}
SNAP_TTL = 3.0


class Response:
    def __init__(self, status=200, body=None, headers=None, stream=None):
        self.status, self.body, self.headers, self.stream = status, body, headers or {}, stream


def err(status: int, code: str, message: str, **extra) -> Response:
    return Response(status, {"error": {"type": "functional_sr_error", "code": code, "message": message, **extra}})


def _h(headers, name, default=None):
    for k, v in headers.items():
        if k.lower() == name.lower():
            return v
    return default


def _truthy(v) -> bool | None:
    if v is None or v == "":
        return None
    return str(v).strip().lower() in ("1", "true", "yes", "on")


class App:
    def __init__(self, cfg: Config, chat=upstream.chat, boat_health_fn=None, shield_backend=None):
        self.cfg, self.chat = cfg, chat
        self._boat_health_fn = boat_health_fn
        self.outcomes = outcomes.OutcomeStore(cfg.outcomes_jsonl)
        self.saturation = saturation.SaturationTracker(cfg.saturation_json)
        self.shield = shield.KnownStateShield(
            store=shield.ShieldStore(cfg.shield_shadow_jsonl),
            backend=shield_backend,
            shadow_only=cfg.shield_shadow_only,
            deadline_ms=cfg.shield_deadline_ms,
            conf_thresh=cfg.shield_conf_thresh,
            temp=cfg.shield_temp,
            trace_dir=cfg.shield_trace_dir,
            model_path=cfg.shield_model_path,
            idle_unload_s=cfg.shield_idle_unload_s,
        )
        self._snap, self._at, self._lock = None, 0.0, threading.Lock()
        self._boat_health, self._boat_health_at = None, 0.0
        self.started = time.time()

    def invalidate_snapshot(self):
        with self._lock:
            self._snap = None
            self._at = 0.0
            self._boat_health = None
            self._boat_health_at = 0.0

    def snapshot(self):
        with self._lock:
            if self._snap is None or time.monotonic() - self._at > SNAP_TTL:
                now = time.time()
                self._snap, self._at = (Registry(self.cfg, now), tokenomics.load_live(self.cfg, now)), time.monotonic()
            return self._snap

    @property
    def proxy_url(self) -> str:
        return f"http://{self.cfg.host}:{self.cfg.port}/v1"

    # -- GET -------------------------------------------------------------------------------------------------------
    def health(self) -> Response:
        reg, live = self.snapshot()
        targets = {"mbp_live": self.cfg.sr_url, "mbp_shadow": self.cfg.sr_shadow_url, "boat": self.cfg.boat_url, "local": self.cfg.local_url}
        if self.cfg.voltron_local_url:
            targets["voltron_local"] = self.cfg.voltron_local_url
        with cf.ThreadPoolExecutor(len(targets)) as ex:
            probes = dict(zip(targets, ex.map(lambda u: upstream.get_json(u + "/models", self.cfg.probe_timeout), targets.values())))
        up = {k: {"url": targets[k], "ok": v["ok"], "status": v["status"], "ms": v["ms"],
                  **({"models": _extract_model_ids(v["data"])} if k in ("local", "voltron_local") and v["ok"] and isinstance(v.get("data"), dict) else {}),
                  **({"error": v["error"]} if v.get("error") else {})}
              for k, v in probes.items()}
        seats = [e for e in reg.endpoints.values() if e.kind == "paid"]
        direct_eps = [e for e in reg.endpoints.values() if e.kind == "sr_free" and direct.is_direct_url(e.base_url)]
        direct_providers = sorted({direct.provider_label(e.base_url) for e in direct_eps})
        groq_direct = sum(1 for e in direct_eps if saturation.is_groq_endpoint(e))
        ignored = {"mbp_shadow", "voltron_local"} | ({"mbp_live"} if direct_eps else set())
        down = [k for k, v in up.items() if not v["ok"] and k not in ignored]
        out_sum = self.outcomes.summary()
        return Response(200, {"status": "ok" if not down else "degraded", "control_plane": "up", "uptime_s": round(time.time() - self.started, 1),
                              "upstreams": up,
                              "direct_free": {"enabled": bool(self.cfg.direct_free), "direct_endpoints": len(direct_eps),
                                              "groq_direct": groq_direct, "providers": direct_providers},
                              "live_json": live.public(), "endpoints": len(reg.endpoints),
                              "seats_configured": sum(1 for s in seats if s.configured), "seats": len(seats),
                              "outcomes": {"records": out_sum["records"], "endpoints_measured": out_sum["endpoints_measured"],
                                           "endpoints_verified": out_sum["endpoints_verified"]},
                              "notes": reg.notes})

    def models(self) -> Response:
        reg, _ = self.snapshot()
        data = [{"id": m, "object": "model", "owned_by": "functional-sr", "tier": t, "tiers": list(TIERS[: tier_rank(t) + 1]),
                 "endpoint_kind": "virtual", "description": d} for m, (t, d) in VIRTUAL.items()]
        data += [e.public() for e in sorted(reg.endpoints.values(), key=lambda e: (e.kind, e.id))]
        return Response(200, {"object": "list", "data": data})

    def _fetch_boat_health(self) -> dict | None:
        if self._boat_health_fn is not None:
            return self._boat_health_fn()
        url = quota.boat_health_url(self.cfg.boat_url)
        if not url:
            return None
        with self._lock:
            if self._boat_health is not None and time.monotonic() - self._boat_health_at <= SNAP_TTL:
                return self._boat_health
        res = upstream.get_json(url, min(self.cfg.probe_timeout, 1.5))
        data = res.get("data") if res.get("ok") and isinstance(res.get("data"), dict) else None
        with self._lock:
            self._boat_health = data
            self._boat_health_at = time.monotonic()
        return data

    def quota_snapshot(self) -> Response:
        reg, _ = self.snapshot()
        now_ts = time.time()
        limit_rows = _limit_rows(_json(self.cfg.limits_json), offers_json=self.cfg.offers_json, now=now_ts)
        sat_snap = self.saturation.snapshot_for_quota(list(reg.endpoints.values()), limit_rows, now=now_ts)
        payload = quota.build_quota_snapshot(
            reg,
            self.cfg,
            now=now_ts,
            boat_health=self._fetch_boat_health(),
            outcome_rows=self.outcomes.read_records(),
            saturation_state=sat_snap,
        )
        return Response(200, payload)

    def saturation_snapshot(self) -> Response:
        reg, _ = self.snapshot()
        now_ts = time.time()
        limit_rows = _limit_rows(_json(self.cfg.limits_json), offers_json=self.cfg.offers_json, now=now_ts)
        return Response(200, self.saturation.summary(list(reg.endpoints.values()), limit_rows, now=now_ts))

    # -- POST ------------------------------------------------------------------------------------------------------
    def _tier_args(self, body: dict, headers: dict):
        raw = _h(headers, "X-Privacy-Tier", body.get("tier", body.get("privacy_tier")))
        declared = security.parse_tier(raw)  # ValueError -> 400
        paid = _truthy(_h(headers, "X-Allow-Paid", body.get("allow_paid")))
        return declared, paid, _h(headers, "X-Privacy-Sanitized", body.get("sanitized"))

    def lanes(self, body: dict, headers: dict) -> Response:
        reg, live = self.snapshot()
        try:
            declared, paid, san = self._tier_args(body, headers)
            n = int(body.get("lanes", 1))
            k = body.get("models")
            k = int(k) if k not in (None, "") else None
        except (ValueError, TypeError) as e:
            return err(400, "invalid_request", str(e))
        if not 1 <= n <= 64 or (k is not None and k < 1):
            return err(400, "invalid_request", "lanes must be 1..64 and models >= 1")
        plan = tokenomics.plan_lanes(reg, live, self.cfg, n, k, body.get("family"), declared or "T1", bool(body.get("pinned")),
                                     bool(paid), san, self.proxy_url)
        if not plan["ok"] and "error" in plan:
            return Response(403, {"error": plan["error"]})
        return Response(200 if plan["ok"] else 409, plan)

    def get_outcomes(self) -> Response:
        return Response(200, self.outcomes.summary())

    def post_outcomes(self, body: dict) -> Response:
        items = body.get("outcomes") if isinstance(body.get("outcomes"), list) else [body]
        if not items or len(items) > 256:
            return err(400, "invalid_request", "outcomes batch must contain 1..256 items")
        recorded = []
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                return err(400, "invalid_outcome", f"item {idx} must be a JSON object")
            try:
                rec = self.outcomes.record_verified(
                    endpoint=item.get("endpoint", ""),
                    verified_success=item.get("verified_success"),
                    verification_source=item.get("verification_source", ""),
                    task_type=item.get("task_type", "default"),
                    ttft_s=item.get("ttft_s"),
                    tps=item.get("tps"),
                    receipt_ref=item.get("receipt_ref"),
                    ts=item.get("ts"),
                )
            except ValueError as e:
                return err(400, "invalid_outcome", str(e), index=idx)
            recorded.append(rec)
        self.invalidate_snapshot()
        return Response(200, {"ok": True, "recorded": len(recorded), "outcomes": recorded})

    def classify(self, body: dict, headers: dict) -> Response:
        try:
            declared, _, san = self._tier_args(body, headers)
        except ValueError as e:
            return err(400, "invalid_privacy_tier", str(e))
        return Response(200, security.classify(declared, security.extract_text(body), san).public())

    def shield_status(self) -> Response:
        return Response(200, self.shield.status())

    def shield_resolve(self, body: dict, headers: dict) -> Response:
        try:
            declared, _, san = self._tier_args(body, headers)
        except ValueError as e:
            return err(400, "invalid_privacy_tier", str(e))
        status, payload = self.shield.resolve(body, declared_tier=declared, sanitized=san)
        hdrs = {}
        if status == 200 and isinstance(payload, dict):
            priv = payload.get("privacy") or {}
            hdrs = {
                "X-Functional-SR-Tier": str(priv.get("effective", "")),
                "X-Functional-SR-Shield-Shadow": "true" if payload.get("shadow_only") else "false",
            }
        return Response(status, payload, hdrs)

    def _topology(self, body: dict, headers: dict, compile_only: bool) -> Response:
        reg, live = self.snapshot()
        doc = body.get("topology", body) if isinstance(body, dict) else body
        try:
            if isinstance(doc, dict) and not doc.get("tier") and _h(headers, "X-Privacy-Tier"):
                doc = {**doc, "tier": _h(headers, "X-Privacy-Tier")}
            if isinstance(doc, dict) and "allow_paid" not in doc and _truthy(_h(headers, "X-Allow-Paid")) is not None:
                doc = {**doc, "allow_paid": _truthy(_h(headers, "X-Allow-Paid"))}
            if isinstance(doc, dict) and not doc.get("sanitized") and _h(headers, "X-Privacy-Sanitized"):
                doc = {**doc, "sanitized": _h(headers, "X-Privacy-Sanitized")}
            if compile_only:
                p = aodl_bridge.plan(doc, reg, live, self.cfg)
                out = aodl_bridge.compile_v05(p)
                out["plan"] = p.public()
                return Response(200, out)
            return Response(200, aodl_bridge.run(doc, reg, live, self.cfg, self.chat))
        except aodl_bridge.TopologyError as e:
            return Response(e.status, e.payload())

    def chat_completions(self, body: dict, headers: dict) -> Response:
        reg, live = self.snapshot()
        model = body.get("model")
        if not isinstance(model, str) or not model:
            return err(400, "invalid_request", "`model` is required")
        route = security.parse_model(model)
        if route is None:
            return err(404, "unknown_model", f"unknown model {model!r}; GET /v1/models lists vllm-sr/{{local,private,free-private,turbo,free,auto,m/<model>,b/<backend>}} "
                                             "and endpoint ids", models=list(VIRTUAL))
        d = security.check_request_model(model, model.startswith("vllm-sr/"))
        if not d.allow:
            return Response(d.status, d.error(lane=route.kind))
        try:
            declared, paid, san = self._tier_args(body, headers)
        except ValueError as e:
            return err(400, "invalid_privacy_tier", str(e))
        allow_paid = route.implies_paid if paid is None else paid
        removed: list = []
        if (route.kind == "turbo" or body.get("turbo") is True) and declared == "T0":
            body, removed = security.strip_to_bare_request(body)  # bare request: scan what will actually leave
        cls = security.classify(declared, security.extract_text(body), san, route.floor)
        if cls.effective == "T4":
            return Response(403, security.Decision(False, 403, "secret_refused", "T4 (secret) content is never sent to any model").error(cls, route.kind))
        est_tokens = saturation.estimate_request_tokens(body)
        cands, refused = tokenomics.select_candidates(
            route, cls, allow_paid, reg, live, self.cfg, est_tokens=est_tokens, sat_tracker=self.saturation
        )
        meta = {"X-Functional-SR-Tier": cls.effective, "X-Functional-SR-Lane": route.kind,
                "X-Functional-SR-Est-Tokens": str(est_tokens),
                **({"X-Functional-SR-Stripped": ",".join(removed)} if removed else {})}
        if not cands:
            order = ("secret_refused", "tier_exceeds_lane", "google_banned_on_free", "paid_via_sr_forbidden", "paid_spill_blocked", "seat_unconfigured")
            refused.sort(key=lambda r: order.index(r[1].code) if r[1].code in order else len(order))
            dec = refused[0][1] if refused else security.Decision(False, 404, "unknown_model", f"no endpoint serves {model!r}")
            lanes = security.allowed_lanes(cls.effective, allow_paid, cls.free_tier == "T0")
            return Response(dec.status, dec.error(cls, route.kind, allowed_lanes=lanes,
                                                  refused=[{"endpoint": e, "code": x.code} for e, x in refused[:12]]), meta)
        return self._dispatch(cands, body, meta, bool(body.get("stream")), est_tokens=est_tokens)

    def _record_exec(self, ep, *, ok: bool, status: int, ttft_s: float | None = None, total_s: float | None = None,
                     completion_tokens: int | None = None, error_code: str | None = None):
        if self.cfg.outcomes_jsonl is None:
            return
        try:
            self.outcomes.record_execution(
                endpoint=ep.id, model=ep.model, endpoint_kind=ep.kind, ok=ok, status=status,
                ttft_s=ttft_s, total_s=total_s, completion_tokens=completion_tokens, error_code=error_code,
            )
            if not ok or not ep.measured:
                self.invalidate_snapshot()
        except (OSError, ValueError):
            pass

    def _dispatch(self, cands, body, meta, stream: bool, est_tokens: int = 256) -> Response:
        attempts, last = [], None
        for ep in cands[: self.cfg.fallback_attempts]:
            meta = {**meta, "X-Functional-SR-Endpoint": ep.id, "X-Functional-SR-Kind": ep.kind, "X-Functional-SR-Attempts": str(len(attempts) + 1)}
            if stream:
                t0 = time.monotonic()
                try:
                    conn, resp = upstream.open_stream(ep, body, self.cfg.request_timeout)
                except OSError as e:
                    self._record_exec(ep, ok=False, status=0, total_s=time.monotonic() - t0, error_code=type(e).__name__)
                    self.saturation.record(ep.id, status=0, is_groq=saturation.is_groq_endpoint(ep))
                    attempts.append({"endpoint": ep.id, "error": f"{type(e).__name__}: {e}"})
                    continue
                resp_hdrs = dict(resp.getheaders())
                if resp.status in (401, 402, 408, 413, 429, 500, 502, 503, 504, 529) and ep is not cands[-1]:
                    self._record_exec(ep, ok=False, status=resp.status, total_s=time.monotonic() - t0, error_code=f"http_{resp.status}")
                    self.saturation.record(ep.id, status=resp.status, headers=resp_hdrs, is_groq=saturation.is_groq_endpoint(ep))
                    attempts.append({"endpoint": ep.id, "status": resp.status})
                    conn.close()
                    continue
                return Response(resp.status, headers=meta | {"Content-Type": resp.getheader("Content-Type", "text/event-stream")},
                                stream=self._relay(conn, resp, ep, t0, est_tokens=est_tokens, resp_headers=resp_hdrs))
            r = self.chat(ep, body, self.cfg.request_timeout)
            toks = outcomes.estimate_completion_tokens(r.body, r.text) if r.ok else None
            usage = (r.body or {}).get("usage") if isinstance(r.body, dict) else None
            p_tok = int(usage.get("prompt_tokens")) if isinstance(usage, dict) and isinstance(usage.get("prompt_tokens"), (int, float)) else est_tokens
            c_tok = int(usage.get("completion_tokens")) if isinstance(usage, dict) and isinstance(usage.get("completion_tokens"), (int, float)) else (toks or 0)
            self._record_exec(ep, ok=r.ok, status=r.status, ttft_s=r.elapsed if r.ok else None, total_s=r.elapsed,
                              completion_tokens=toks, error_code=None if r.ok else (r.error or f"http_{r.status}"))
            err_txt = r.raw[:400].decode("utf-8", "replace") if (r.status == 429 and r.raw) else (r.error or "")
            self.saturation.record(ep.id, status=r.status, prompt_tokens=p_tok if r.ok else 0,
                                   completion_tokens=c_tok if r.ok else 0, headers=r.headers,
                                   is_groq=saturation.is_groq_endpoint(ep), error_text=err_txt)
            retryable_now = r.retryable or (r.status in (401, 402) and ep is not cands[-1])
            if (r.status and not retryable_now) or r.ok:
                return Response(r.status, r.body if r.body is not None else {"raw": r.raw.decode("utf-8", "replace")}, meta)
            attempts.append({"endpoint": ep.id, "status": r.status, "error": r.error})
            last = r
        if last is not None and last.status:
            return Response(last.status, last.body or {"raw": last.raw.decode("utf-8", "replace")}, meta)
        return Response(502, {"error": {"type": "functional_sr_error", "code": "upstream_unavailable",
                                        "message": "every permitted endpoint failed", "attempts": attempts}}, meta)

    def _relay(self, conn, resp, ep=None, t0: float | None = None, est_tokens: int = 256, resp_headers: dict | None = None):
        t_first = None
        text_chars = 0
        usage_tokens = None
        buf = b""
        try:
            while True:
                chunk = resp.read1(8192)
                if not chunk:
                    break
                if t_first is None and t0 is not None:
                    t_first = time.monotonic() - t0
                if ep is not None:
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.strip()
                        if line.startswith(b"data: ") and line != b"data: [DONE]":
                            try:
                                obj = json.loads(line[6:])
                                if isinstance(obj, dict):
                                    u = obj.get("usage")
                                    if isinstance(u, dict) and isinstance(u.get("completion_tokens"), (int, float)):
                                        usage_tokens = int(u["completion_tokens"])
                                    for ch in obj.get("choices") or ():
                                        delta = (ch or {}).get("delta") or {}
                                        c = delta.get("content")
                                        if isinstance(c, str):
                                            text_chars += len(c)
                            except ValueError:
                                pass
                yield chunk
        finally:
            conn.close()
            if ep is not None and t0 is not None:
                total_s = time.monotonic() - t0
                ok = 200 <= resp.status < 300
                toks = usage_tokens if usage_tokens is not None else (max(1, (text_chars + 3) // 4) if ok and text_chars > 0 else None)
                self._record_exec(ep, ok=ok, status=resp.status, ttft_s=t_first if ok else None, total_s=total_s,
                                  completion_tokens=toks, error_code=None if ok else f"http_{resp.status}")
                self.saturation.record(ep.id, status=resp.status, prompt_tokens=est_tokens if ok else 0,
                                       completion_tokens=toks or 0, headers=resp_headers,
                                       is_groq=saturation.is_groq_endpoint(ep))

    # -- dispatch table --------------------------------------------------------------------------------------------
    def handle(self, method: str, path: str, headers: dict, body: dict | None) -> Response:
        path = path.split("?", 1)[0].rstrip("/") or "/"
        # Explicit /t0/v1/* mount lets standard OpenAI clients (which cannot set custom X-Privacy-Tier headers)
        # declare T0 public intent while keeping full fail-closed T2 PII / T4 secret content scanning intact.
        if path.startswith("/t0/"):
            path = path[3:] or "/"
            if _h(headers, "X-Privacy-Tier") is None:
                headers = {**headers, "X-Privacy-Tier": "T0"}
        if method == "GET":
            return {"/health": self.health, "/v1/health": self.health, "/v1/models": self.models,
                    "/v1/outcomes": self.get_outcomes, "/v1/quota": self.quota_snapshot,
                    "/quota": self.quota_snapshot, "/v1/saturation": self.saturation_snapshot,
                    "/saturation": self.saturation_snapshot,
                    "/v1/shield/status": self.shield_status}.get(path, lambda: err(404, "not_found", path))()
        if method == "POST":
            if not isinstance(body, dict):
                return err(400, "invalid_request", "body must be a JSON object")
            table = {"/v1/chat/completions": lambda: self.chat_completions(body, headers),
                     "/v1/lanes": lambda: self.lanes(body, headers),
                     "/v1/classify": lambda: self.classify(body, headers),
                     "/v1/outcomes": lambda: self.post_outcomes(body),
                     "/v1/shield/resolve": lambda: self.shield_resolve(body, headers),
                     "/v1/topology/run": lambda: self._topology(body, headers, False),
                     "/v1/topology/compile": lambda: self._topology(body, headers, True)}
            fn = table.get(path)
            return fn() if fn else err(404, "not_found", path)
        return err(405, "method_not_allowed", method)


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        server_version = "functional-sr/1"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *a):  # one line per request, no bodies, no headers
            sys.stderr.write(f"{self.log_date_time_string()} {self.command} {self.path.split('?')[0]} -> {a[1] if len(a) > 1 else ''}\n")

        def _send(self, r: Response):
            if r.stream is not None:
                self.send_response(r.status)
                for k, v in r.headers.items():
                    self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for chunk in r.stream:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                self.close_connection = True
                return
            data = json.dumps(r.body).encode()
            self.send_response(r.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for k, v in r.headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _do(self, method):
            body = None
            if method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                if n > app.cfg.max_body:
                    self.close_connection = True  # the unread body is dropped with the connection
                    return self._send(err(413, "body_too_large", f"body over {app.cfg.max_body} bytes"))
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    return self._send(err(400, "invalid_json", "body is not valid JSON"))
            try:
                resp = app.handle(method, self.path, dict(self.headers.items()), body)
            except Exception as e:  # fail closed: a bug is a refusal, never a pass-through
                sys.stderr.write(f"internal error: {type(e).__name__}: {e}\n")
                resp = err(500, "internal_error", "control plane error; request not forwarded")
            self._send(resp)

        def do_GET(self):
            self._do("GET")

        def do_POST(self):
            self._do("POST")

    return H


def build_server(cfg: Config, app: App | None = None) -> tuple[ThreadingHTTPServer, App]:
    app = app or App(cfg)
    srv = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(app))
    srv.daemon_threads = True
    if cfg.port == 0:
        cfg.port = srv.server_address[1]
    return srv, app


def serve(cfg: Config | None = None):
    cfg = cfg or Config.from_env()
    srv, app = build_server(cfg)
    print(f"functional-sr listening on http://{cfg.host}:{cfg.port}/v1 (sr={cfg.sr_url} boat={cfg.boat_url} local={cfg.local_url})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        app.shield.close()
