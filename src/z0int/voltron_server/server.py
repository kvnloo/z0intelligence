"""OpenAI-compatible + native B=1..16 racing HTTP daemon for Voltron-1.3-mini Arm C Q4 MLX.

Listens on 127.0.0.1:11531 by default (alongside llama-server on :11530) with zero external web
framework dependencies (stdlib ThreadingHTTPServer).

Endpoints:
  GET  /health               -> live GPU UMA, bit_exact load receipt, memguard tier, Engram L1-A stats, tok/s
  GET  /v1/models            -> OpenAI model list (voltron-1.3-armc-q4 + aliases)
  GET  /v1/engram/stats      -> Engram L1-A mechanical-verified cache telemetry
  POST /v1/chat/completions  -> OpenAI chat completions (supports `n` for B=1..16 lockstep racing!)
  POST /v1/race              -> Native shared-prefix B=1..16 racing with calm-close + exact tok/s breakdown
  POST /v1/unload            -> Immediately release GPU weights back to 0 GiB UMA
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import DEFAULT_CACHE_DB, DEFAULT_HOST, DEFAULT_MODEL_DIR, DEFAULT_MODEL_ID, DEFAULT_PORT, MODEL_ALIASES
from .engine import VoltronMlxEngine


class VoltronHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], engine: VoltronMlxEngine) -> None:
        self.engine = engine
        self.started_at = time.time()
        super().__init__(addr, _Handler)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Quiet structured stderr logging
        sys.stderr.write(f"[voltron-11531] {self.address_string()} {fmt % args}\n")
        sys.stderr.flush()

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 8 * 1024 * 1024:
            raise ValueError(f"invalid Content-Length: {length}")
        body = self.rfile.read(length)
        data = json.loads(body.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:  # noqa: N802
        eng: VoltronMlxEngine = self.server.engine  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/v1/health"):
            info = eng.health()
            info["uptime_s"] = round(time.time() - self.server.started_at, 1)  # type: ignore[attr-defined]
            self._send_json(200, info)
            return
        if path == "/v1/models":
            now = int(time.time())
            self._send_json(
                200,
                {
                    "object": "list",
                    "data": [
                        {
                            "id": eng.model_id,
                            "object": "model",
                            "created": now,
                            "owned_by": "voltron-mlx",
                            "aliases": list(MODEL_ALIASES),
                            "meta": {
                                "quantization": "Arm C On-Policy + 24-Step STE Q4 g64",
                                "bit_exact": bool(eng._load_report.get("bit_exact", True)),
                                "max_context": eng.max_t,
                                "engine": "lfm3-mlx-metal4",
                            },
                        }
                    ],
                },
            )
            return
        if path == "/v1/engram/stats":
            self._send_json(200, eng.cache.stats())
            return
        self._send_json(404, {"error": {"message": f"unknown path {path}", "type": "not_found"}})

    def do_POST(self) -> None:  # noqa: N802
        eng: VoltronMlxEngine = self.server.engine  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        if path == "/v1/unload":
            unloaded = eng.unload()
            self._send_json(200, {"ok": True, "unloaded": unloaded})
            return

        try:
            body = self._read_json()
        except Exception as exc:
            self._send_json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
            return

        if path == "/v1/race":
            self._handle_race(eng, body)
            return
        if path == "/v1/chat/completions":
            self._handle_chat(eng, body)
            return
        self._send_json(404, {"error": {"message": f"unknown path {path}", "type": "not_found"}})

    def _parse_common_params(self, body: dict[str, Any]) -> dict[str, Any]:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ValueError("`messages` must be a non-empty list")
        ctk = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else {}
        if "enable_thinking" in body:
            enable_thinking = bool(body["enable_thinking"])
        elif "enable_thinking" in ctk:
            enable_thinking = bool(ctk["enable_thinking"])
        else:
            enable_thinking = True

        n = int(body.get("n", 1))
        max_tokens = int(body.get("max_tokens") or body.get("max_completion_tokens") or 512)
        temperature = float(body.get("temperature", 0.0 if n == 1 else 0.6))
        top_p = float(body.get("top_p", 0.95))
        think_budget = int(body.get("think_budget", min(384, max(64, max_tokens // 2)) if enable_thinking else 0))
        calm_close = bool(body.get("calm_close", enable_thinking))
        seed = int(body.get("seed") or 1)
        raw_stop = body.get("stop")
        if isinstance(raw_stop, str):
            stop = (raw_stop,)
        elif isinstance(raw_stop, list):
            stop = tuple(str(x) for x in raw_stop if x)
        else:
            stop = ()
        return {
            "messages": messages,
            "n": n,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": top_p,
            "enable_thinking": enable_thinking,
            "think_budget": think_budget,
            "calm_close": calm_close,
            "seed": seed,
            "stop": stop,
        }

    def _handle_race(self, eng: VoltronMlxEngine, body: dict[str, Any]) -> None:
        try:
            params = self._parse_common_params(body)
            res = eng.generate_batch(**params)
        except ValueError as exc:
            self._send_json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
            return
        except RuntimeError as exc:
            self._send_json(503, {"error": {"message": str(exc), "type": "service_unavailable"}})
            return
        except Exception as exc:
            self._send_json(500, {"error": {"message": f"{type(exc).__name__}: {exc}", "type": "server_error"}})
            return

        self._send_json(
            200,
            {
                "model": res.model_id,
                "prompt_tokens": res.prompt_tokens,
                "total_tokens_out": res.total_tokens_out,
                "prefill_ms": res.prefill_ms,
                "decode_ms": res.decode_ms,
                "total_ms": res.total_ms,
                "agg_tok_s": res.agg_tok_s,
                "per_lane_tok_s": res.per_lane_tok_s,
                "memguard_tier": res.memguard_tier,
                "lanes": [l.__dict__ for l in res.lanes],
            },
        )

    def _handle_chat(self, eng: VoltronMlxEngine, body: dict[str, Any]) -> None:
        try:
            params = self._parse_common_params(body)
            res = eng.generate_batch(**params)
        except ValueError as exc:
            self._send_json(400, {"error": {"message": str(exc), "type": "invalid_request_error"}})
            return
        except RuntimeError as exc:
            self._send_json(503, {"error": {"message": str(exc), "type": "service_unavailable"}})
            return
        except Exception as exc:
            self._send_json(500, {"error": {"message": f"{type(exc).__name__}: {exc}", "type": "server_error"}})
            return

        choices = []
        for l in res.lanes:
            msg: dict[str, Any] = {"role": "assistant", "content": l.content}
            if l.reasoning:
                msg["reasoning_content"] = l.reasoning
            choices.append(
                {
                    "index": l.index,
                    "message": msg,
                    "finish_reason": "stop" if l.finish_reason in ("stop", "calm_closed") else "length",
                    "voltron_meta": {"closed": l.closed, "calm_closed": l.calm_closed, "tokens_out": l.tokens_out},
                }
            )

        self._send_json(
            200,
            {
                "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": res.model_id,
                "choices": choices,
                "usage": {
                    "prompt_tokens": res.prompt_tokens,
                    "completion_tokens": res.total_tokens_out,
                    "total_tokens": res.prompt_tokens + res.total_tokens_out,
                },
                "timings": {
                    "prefill_ms": res.prefill_ms,
                    "decode_ms": res.decode_ms,
                    "total_ms": res.total_ms,
                    "agg_tok_s": res.agg_tok_s,
                    "per_lane_tok_s": res.per_lane_tok_s,
                },
            },
        )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Local Voltron-1.3 Arm C Q4 MLX OpenAI-compatible HTTP server")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--model-dir", default=str(DEFAULT_MODEL_DIR))
    ap.add_argument("--model-id", default=DEFAULT_MODEL_ID)
    ap.add_argument("--max-t", type=int, default=4096)
    ap.add_argument("--idle-unload-s", type=float, default=1800.0)
    ap.add_argument("--cache-db", default=str(DEFAULT_CACHE_DB))
    ap.add_argument("--no-warmup", action="store_true")
    ap.add_argument("--skip-sha-verify", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    eng = VoltronMlxEngine(
        model_dir=Path(args.model_dir),
        model_id=args.model_id,
        max_t=args.max_t,
        idle_unload_s=args.idle_unload_s,
        verify_manifest_sha=not args.skip_sha_verify,
        cache_db=Path(args.cache_db),
    )
    if not args.no_warmup:
        try:
            warm = eng.warmup()
            print(f"[voltron-11531] warmup OK: {json.dumps(warm)}", flush=True)
        except RuntimeError as exc:
            print(f"[voltron-11531] deferred warmup (will lazy-load once memguard admits): {exc}", flush=True)
    eng.start_watchdog()

    srv = VoltronHttpServer((args.host, args.port), eng)

    def _shutdown(_signum: int, _frame: Any) -> None:
        eng.stop()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(
        f"[voltron-11531] listening on http://{args.host}:{args.port}/v1 (model={args.model_id}, maxT={args.max_t})",
        flush=True,
    )
    try:
        srv.serve_forever()
    finally:
        eng.stop()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
