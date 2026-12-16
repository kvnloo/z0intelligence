"""Zero-dependency stdio MCP server (`voltron-fast`) for Gemini, Claude, and Codex inside T3 Code.

Starts in <25ms using stdlib only (no MLX import inside the MCP worker) and dispatches over
loopback HTTP to the persistent local Voltron-1.3 Arm C Q4 server on 127.0.0.1:11531.

Exposes the 8 receipt-proven Voltron fast lanes + live telemetry:
  1. voltron_status
  2. voltron_summarize_grounded
  3. voltron_format_strict
  4. voltron_route_or_spec
  5. voltron_code_verified
  6. voltron_race_b8
  7. voltron_exp_registry
  8. voltron_blast_verify
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any

from . import DEFAULT_CACHE_DB
from .blast_verify import DEFAULT_MODEL as BLAST_DEFAULT_MODEL
from .blast_verify import blast_verify
from .engine import VerifiedEngramCache
from .exp_registry import DEFAULT_REGISTRY_DB, ExperimentRegistry
from .lanes import (
    DEFAULT_BASE_URL,
    VoltronHttpClient,
    code_verified,
    format_strict,
    race_b8,
    route_or_spec,
    summarize_grounded,
)

SERVER_INFO = {"name": "voltron-fast", "version": "0.1.0"}
SUPPORTED_PROTOCOL = "2025-03-26"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "voltron_status",
        "description": "Inspect local Voltron-1.3 Arm C Q4 MLX server health, live tok/s, GPU UMA, memguard tier, and mechanical-verified Engram L1-A cache stats.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "voltron_summarize_grounded",
        "description": "Fast local grounded summary/Q&A over files, logs, or diffs (95.5% strict / 0% cite hallucination regime). Mechanically checks verbatim quotes against source text.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "What to summarize or extract from the grounded files/text."},
                "files": {"type": "array", "items": {"type": "string"}, "description": "Absolute local file paths to ground into context."},
                "text": {"type": "string", "description": "Optional inline log/diff/document text."},
                "max_tokens": {"type": "integer", "default": 512},
                "think_budget": {"type": "integer", "default": 192},
                "verify_citations": {"type": "boolean", "default": True},
            },
            "required": ["question"],
        },
    },
    {
        "name": "voltron_format_strict",
        "description": "Sub-200ms deterministic strict JSON/schema/CSV/IFEval transform and PII redaction with mechanical verification and Engram L1-A caching (verified hits only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Input text to transform or redact."},
                "instruction": {"type": "string", "description": "Formatting or extraction instruction."},
                "expect_json": {"type": "boolean", "default": True},
                "required_keys": {"type": "array", "items": {"type": "string"}},
                "json_schema": {"type": "object"},
                "redact_pii": {"type": "boolean", "default": False},
                "max_tokens": {"type": "integer", "default": 512},
                "max_retries": {"type": "integer", "default": 2},
            },
            "required": ["text", "instruction"],
        },
    },
    {
        "name": "voltron_route_or_spec",
        "description": "Fast local classification (`mode='triage'`) OR P3 typed spec extraction -> exact deterministic cost-optimal solver (`mode='aodl_spec'`, 0.15ms exact floor).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["triage", "aodl_spec"], "default": "triage"},
                "text": {"type": "string", "description": "Input text to classify or parse."},
                "labels": {"type": "array", "items": {"type": "string"}, "description": "Allowed class labels for triage mode."},
                "spec": {"type": "object", "description": "Optional already-parsed AODL spec dict for instant exact solving."},
            },
        },
    },
    {
        "name": "voltron_code_verified",
        "description": "Race parallel Voltron candidates (B=4..8) to write utility Python/regex/TIR and mechanically verify via isolated Python unittest execution. Caches ONLY passing code in Engram L1-A.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Coding/utility function specification."},
                "test_code": {"type": "string", "description": "Python assertions / unittest code executed against each candidate."},
                "lanes": {"type": "integer", "default": 4, "minimum": 1, "maximum": 8},
                "max_tokens": {"type": "integer", "default": 768},
                "think_budget": {"type": "integer", "default": 256},
                "timeout_s": {"type": "number", "default": 5.0},
            },
            "required": ["task", "test_code"],
        },
    },
    {
        "name": "voltron_race_b8",
        "description": "Parallel B=4..16 candidate racing on Metal 4 (~1.7k-3.3k tok/s) with P1 vote-margin + closed-fraction auto-escalation. Returns ACCEPT_LOCAL or ESCALATE_TO_FRONTIER with compact residual packet (never caches consensus).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "system_prompt": {"type": "string", "default": ""},
                "mode": {"type": "string", "enum": ["math", "short_answer", "code", "freeform"], "default": "math"},
                "lanes": {"type": "integer", "default": 8, "minimum": 2, "maximum": 16},
                "max_tokens": {"type": "integer", "default": 640},
                "think_budget": {"type": "integer", "default": 320},
                "min_margin": {"type": "number", "default": 0.25},
                "min_closed": {"type": "number", "default": 0.75},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "voltron_exp_registry",
        "description": "Query or gate against the host-wide Zer0 Experiment Registry & Falsified Graveyard (`action='check'|'audit_active'|'list'`). ALWAYS call `check` before launching any new model eval or training run to prevent duplicates and reuse cached baselines.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["check", "audit_active", "list"], "default": "audit_active"},
                "model_id": {"type": "string"},
                "intervention_family": {"type": "string"},
                "dataset_id": {"type": "string"},
                "decoding_mode": {"type": "string", "default": "default"},
                "hardware_tier": {"type": "string", "default": "any"},
                "new_mechanism_diff": {"type": "string", "default": ""},
                "status": {"type": "string"},
            },
        },
    },
    {
        "name": "voltron_blast_verify",
        "description": "High-B ephemeral-context verification engine (B=16..512, enable_thinking=False). Blasts parallel Voltron candidates against an executable Python `verify(ns)` oracle in isolated subprocesses with AST dedup and short-circuit on first verified witness or counterexample (<300-token packet).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "context_spec": {"type": "string", "description": "Short specification of what candidate code must define or break."},
                "verifier_code": {"type": "string", "description": "Python source defining verify(ns) -> bool | (bool, str)."},
                "n_trials": {"type": "integer", "default": 64, "minimum": 1, "maximum": 512},
                "mode": {"type": "string", "enum": ["witness", "counterexample"], "default": "witness"},
                "backend_url": {"type": "string", "description": "Optional OpenAI-compatible /v1 URL (defaults to VOLTRON_BLAST_URL or local :11531/v1)."},
                "model_id": {"type": "string", "default": "voltron-1.3-mini"},
                "max_tokens": {"type": "integer", "default": 512},
                "timeout_s": {"type": "number", "default": 15.0},
                "chunk_size": {"type": "integer", "default": 16, "minimum": 1, "maximum": 128},
                "exec_timeout_s": {"type": "number", "default": 2.0},
                "short_circuit": {"type": "boolean", "default": True},
                "use_cache": {"type": "boolean", "default": True},
            },
            "required": ["context_spec", "verifier_code"],
        },
    },
]


class VoltronMcpDispatcher:
    def __init__(self, base_url: str | None = None, cache_db: str | None = None, registry_db: str | None = None) -> None:
        self.client = VoltronHttpClient(base_url or os.environ.get("VOLTRON_LOCAL_URL") or DEFAULT_BASE_URL)
        self.cache = VerifiedEngramCache(cache_db or os.environ.get("VOLTRON_CACHE_DB") or DEFAULT_CACHE_DB)
        self.registry = ExperimentRegistry(registry_db or os.environ.get("Z0_EXP_REGISTRY_DB") or DEFAULT_REGISTRY_DB)

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "voltron_status":
            return self.client.health()
        if name == "voltron_summarize_grounded":
            return summarize_grounded(
                self.client,
                question=str(args["question"]),
                files=list(args.get("files") or ()),
                text=str(args.get("text") or ""),
                max_tokens=int(args.get("max_tokens", 512)),
                think_budget=int(args.get("think_budget", 192)),
                verify_citations=bool(args.get("verify_citations", True)),
            )
        if name == "voltron_format_strict":
            return format_strict(
                self.client,
                text=str(args["text"]),
                instruction=str(args["instruction"]),
                expect_json=bool(args.get("expect_json", True)),
                required_keys=list(args.get("required_keys") or ()),
                json_schema=args.get("json_schema"),
                redact_pii=bool(args.get("redact_pii", False)),
                max_tokens=int(args.get("max_tokens", 512)),
                max_retries=int(args.get("max_retries", 2)),
                cache=self.cache,
            )
        if name == "voltron_route_or_spec":
            return route_or_spec(
                self.client,
                mode=str(args.get("mode", "triage")),
                text=str(args.get("text") or ""),
                labels=list(args.get("labels") or ()),
                spec=args.get("spec"),
                cache=self.cache,
            )
        if name == "voltron_code_verified":
            return code_verified(
                self.client,
                task=str(args["task"]),
                test_code=str(args["test_code"]),
                lanes=int(args.get("lanes", 4)),
                max_tokens=int(args.get("max_tokens", 768)),
                think_budget=int(args.get("think_budget", 256)),
                timeout_s=float(args.get("timeout_s", 5.0)),
                cache=self.cache,
            )
        if name == "voltron_race_b8":
            return race_b8(
                self.client,
                prompt=str(args["prompt"]),
                system_prompt=str(args.get("system_prompt") or ""),
                mode=str(args.get("mode", "math")),
                lanes=int(args.get("lanes", 8)),
                max_tokens=int(args.get("max_tokens", 640)),
                think_budget=int(args.get("think_budget", 320)),
                min_margin=float(args.get("min_margin", 0.25)),
                min_closed=float(args.get("min_closed", 0.75)),
            )
        if name == "voltron_exp_registry":
            act = str(args.get("action") or "audit_active").strip().lower()
            if act == "check":
                return self.registry.check_launch(
                    model_id=str(args["model_id"]),
                    intervention_family=str(args["intervention_family"]),
                    dataset_id=str(args["dataset_id"]),
                    decoding_mode=str(args.get("decoding_mode") or "default"),
                    hardware_tier=str(args.get("hardware_tier") or "any"),
                    new_mechanism_diff=str(args.get("new_mechanism_diff") or ""),
                )
            if act == "list":
                return self.registry.list_all(args.get("status"))
            return self.registry.audit_active()
        if name == "voltron_blast_verify":
            default_v1 = self.client.base_url.rstrip("/")
            if not default_v1.endswith("/v1"):
                default_v1 = default_v1 + "/v1"
            backend_url = str(args.get("backend_url") or os.environ.get("VOLTRON_BLAST_URL") or default_v1)
            return blast_verify(
                context_spec=str(args["context_spec"]),
                verifier_code=str(args["verifier_code"]),
                n_trials=int(args.get("n_trials", 64)),
                mode=str(args.get("mode", "witness")),
                backend_url=backend_url,
                model_id=str(args.get("model_id") or BLAST_DEFAULT_MODEL),
                enable_thinking=bool(args.get("enable_thinking", False)),
                max_tokens=int(args.get("max_tokens", 512)),
                timeout_s=float(args.get("timeout_s", 15.0)),
                chunk_size=int(args.get("chunk_size", 16)),
                exec_timeout_s=float(args.get("exec_timeout_s", 2.0)),
                short_circuit=bool(args.get("short_circuit", True)),
                use_cache=bool(args.get("use_cache", True)),
            )
        raise KeyError(f"unknown tool {name!r}")

    def handle_jsonrpc(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "notifications/initialized" or (req_id is None and str(method or "").startswith("notifications/")):
            return None
        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or SUPPORTED_PROTOCOL)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") or {}
            try:
                res = self.call_tool(tname, targs)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, indent=2, ensure_ascii=False)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})}],
                        "isError": True,
                    },
                }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def main() -> int:
    disp = VoltronMcpDispatcher()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        resp = disp.handle_jsonrpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
