"""Receipt-proven local Voltron fast lanes with mechanical verifiers, P1 escalation, and P3 solver.

Pure Python + stdlib (zero MLX import), callable from the HTTP server, MCP server, or Python SDK:
  1. summarize_grounded — Grounded file/log/diff Q&A with verbatim citation verification
  2. format_strict      — Deterministic JSON/schema/CSV/IFEval & PII redaction + verified L1-A cache
  3. route_or_spec      — Deterministic triage OR P3 spec extraction -> exact cost-optimal solver
  4. code_verified      — Batched B=4..8 code synthesis + isolated Python unittest execution + L1-A cache
  5. race_b8            — Batched B=4..16 candidate racing + P1 vote-margin auto-escalation (NO consensus cache!)
"""
from __future__ import annotations

import collections
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import DEFAULT_CACHE_DB, DEFAULT_HOST, DEFAULT_MODEL_ID, DEFAULT_PORT
from .engine import VerifiedEngramCache

DEFAULT_BASE_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"

# Conservative PII & secret patterns for mechanical redaction verification
_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("phone_us", re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")),
    ("api_key", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16})\b")),
)


class VoltronHttpClient:
    """Minimal stdlib HTTP client for local Voltron-1.3 Arm C Q4 server (127.0.0.1:11531)."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL, *, timeout_s: float = 120.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = float(timeout_s)

    def _req(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = self.base_url + path
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Voltron HTTP {exc.code} on {path}: {body[:300]}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Voltron server unreachable at {self.base_url}: {exc}") from exc

    def health(self) -> dict[str, Any]:
        return self._req("GET", "/health")

    def race(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        n: int = 1,
        max_tokens: int = 512,
        temperature: float = 0.0,
        top_p: float = 0.95,
        enable_thinking: bool = True,
        think_budget: int = 320,
        calm_close: bool = True,
        seed: int = 1,
        stop: Sequence[str] = (),
    ) -> dict[str, Any]:
        return self._req(
            "POST",
            "/v1/race",
            {
                "messages": list(messages),
                "n": int(n),
                "max_tokens": int(max_tokens),
                "temperature": float(temperature),
                "top_p": float(top_p),
                "enable_thinking": bool(enable_thinking),
                "think_budget": int(think_budget),
                "calm_close": bool(calm_close),
                "seed": int(seed),
                "stop": list(stop),
            },
        )


# --------------------------------------------------------------------------- Lane 1: Grounded Summary
def _verify_quotes(answer: str, source_corpus: str) -> dict[str, Any]:
    """Check whether quoted spans in answer appear verbatim in source_corpus (whitespace-normalized)."""
    norm_src = re.sub(r"\s+", " ", source_corpus)
    raw_quotes = re.findall(r'"([^"\n]{8,200})"', answer)
    verified = 0
    unverified: list[str] = []
    for q in raw_quotes:
        nq = re.sub(r"\s+", " ", q).strip()
        if len(nq) < 8:
            continue
        if nq in norm_src or nq.lower() in norm_src.lower():
            verified += 1
        else:
            unverified.append(q)
    total = verified + len(unverified)
    return {
        "total_quotes": total,
        "verified_quotes": verified,
        "unverified_quotes": unverified[:5],
        "hallucination_rate": round(len(unverified) / total, 4) if total else 0.0,
    }


def summarize_grounded(
    client: VoltronHttpClient,
    *,
    question: str,
    files: Sequence[str] = (),
    text: str = "",
    max_tokens: int = 512,
    think_budget: int = 192,
    max_source_chars: int = 10000,
    verify_citations: bool = True,
) -> dict[str, Any]:
    """Lane 1: Grounded doc/log/diff summarization with mechanical verbatim-quote verification."""
    chunks: list[str] = []
    loaded_files: list[str] = []
    remaining = int(max_source_chars)

    for fp in files:
        p = Path(fp).expanduser()
        if not p.is_file():
            chunks.append(f"[FILE NOT FOUND: {fp}]")
            continue
        raw = p.read_text(encoding="utf-8", errors="replace")
        if len(raw) > remaining:
            raw = raw[: max(256, remaining)] + "\n...[TRUNCATED]"
        remaining = max(0, remaining - len(raw))
        numbered = "\n".join(f"{i+1}: {ln}" for i, ln in enumerate(raw.splitlines()))
        chunks.append(f"=== FILE: {p} ===\n{numbered}")
        loaded_files.append(str(p))

    if text:
        body = text[: max(256, remaining)] if remaining else text[:2000]
        chunks.append(f"=== INLINE TEXT ===\n{body}")

    corpus = "\n\n".join(chunks).strip()
    if not corpus:
        raise ValueError("summarize_grounded requires at least one readable file or non-empty `text`")

    sys_prompt = (
        "You are a strictly grounded analyst. Answer ONLY from the provided source text. "
        "Include short verbatim quotes in double quotes \"...\" and file/line references when available. "
        "If a fact is absent from the source text, explicitly state 'Not present in provided source.'"
    )
    user_prompt = f"{corpus}\n\nQUESTION:\n{question.strip()}"
    messages = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}]

    res = client.race(
        messages,
        n=1,
        max_tokens=max_tokens,
        temperature=0.0,
        enable_thinking=think_budget > 0,
        think_budget=think_budget,
        calm_close=True,
    )
    lane = res["lanes"][0]
    answer = lane["content"]
    cites = _verify_quotes(answer, corpus) if verify_citations else None
    ok = bool(lane["closed"] and answer and (cites is None or cites["hallucination_rate"] == 0.0))
    return {
        "lane": "summarize_grounded",
        "decision": "ACCEPT_LOCAL" if ok else "ESCALATE_TO_FRONTIER",
        "answer": answer,
        "closed": lane["closed"],
        "calm_closed": lane["calm_closed"],
        "loaded_files": loaded_files,
        "citation_check": cites,
        "prompt_tokens": res["prompt_tokens"],
        "tokens_out": lane["tokens_out"],
        "tok_s": res["agg_tok_s"],
        "latency_ms": res["total_ms"],
    }


# --------------------------------------------------------------------------- Lane 2: Strict Format / PII
def _extract_json_blob(text: str) -> str:
    s = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", s, re.S | re.I)
    if m:
        s = m.group(1).strip()
    if s.startswith("{") or s.startswith("["):
        return s
    for open_c, close_c in (("{", "}"), ("[", "]")):
        i, j = s.find(open_c), s.rfind(close_c)
        if i != -1 and j > i:
            return s[i : j + 1]
    return s


def _check_json_schema(obj: Any, schema: Mapping[str, Any] | None, required_keys: Sequence[str]) -> list[str]:
    errs: list[str] = []
    if required_keys:
        if not isinstance(obj, dict):
            errs.append(f"expected JSON object for required_keys, got {type(obj).__name__}")
            return errs
        for k in required_keys:
            if k not in obj:
                errs.append(f"missing required key {k!r}")
    if schema:
        expected_type = schema.get("type")
        type_map = {
            "object": dict,
            "array": list,
            "string": str,
            "integer": int,
            "number": (int, float),
            "boolean": bool,
        }
        if expected_type in type_map:
            t = type_map[expected_type]
            if expected_type == "integer" and isinstance(obj, bool):
                errs.append("expected integer, got boolean")
            elif not isinstance(obj, t):
                errs.append(f"expected type {expected_type}, got {type(obj).__name__}")
        if isinstance(obj, dict):
            for rk in schema.get("required") or ():
                if rk not in obj:
                    errs.append(f"schema missing required key {rk!r}")
            props = schema.get("properties") or {}
            for pk, pspec in props.items():
                if pk in obj and isinstance(pspec, Mapping) and pspec.get("type") in type_map:
                    pt = type_map[pspec["type"]]
                    val = obj[pk]
                    if pspec["type"] == "integer" and isinstance(val, bool):
                        errs.append(f"key {pk!r} expected integer, got boolean")
                    elif val is not None and not isinstance(val, pt):
                        errs.append(f"key {pk!r} expected {pspec['type']}, got {type(val).__name__}")
    return errs


def scan_pii_residuals(text: str) -> list[dict[str, str]]:
    hits: list[dict[str, str]] = []
    for kind, pat in _PII_PATTERNS:
        for m in pat.finditer(text):
            hits.append({"kind": kind, "sample_len": str(len(m.group(0)))})
    return hits


def format_strict(
    client: VoltronHttpClient,
    *,
    text: str,
    instruction: str,
    expect_json: bool = True,
    required_keys: Sequence[str] = (),
    json_schema: Mapping[str, Any] | None = None,
    redact_pii: bool = False,
    max_tokens: int = 512,
    max_retries: int = 2,
    cache: VerifiedEngramCache | None = None,
) -> dict[str, Any]:
    """Lane 2: Deterministic JSON/schema/CSV/PII transform with mechanical verification & Engram L1-A."""
    cache_obj = cache if cache is not None else VerifiedEngramCache(DEFAULT_CACHE_DB)
    sys_prompt = (
        "You are a deterministic structured-output transformer. Output ONLY the requested formatted result "
        "with zero preamble, zero explanation, and zero markdown fences."
    )
    extra_rules: list[str] = []
    if expect_json or required_keys or json_schema:
        extra_rules.append("Output strictly valid JSON only.")
    if required_keys:
        extra_rules.append(f"Required top-level JSON keys: {list(required_keys)}.")
    if json_schema:
        extra_rules.append(f"Must conform to JSON schema: {json.dumps(dict(json_schema), sort_keys=True)}.")
    if redact_pii:
        extra_rules.append(
            "Replace ALL personal/secret data (emails, SSNs, phone numbers, API keys/tokens) with [REDACTED]."
        )
    rule_block = ("\nConstraints:\n- " + "\n- ".join(extra_rules)) if extra_rules else ""
    base_messages: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": f"Instruction: {instruction.strip()}{rule_block}\n\nInput:\n{text}"},
    ]
    salt = {
        "expect_json": bool(expect_json or required_keys or json_schema),
        "required_keys": list(required_keys),
        "json_schema": dict(json_schema) if json_schema else None,
        "redact_pii": bool(redact_pii),
    }

    hit = cache_obj.get_verified(
        model_id=DEFAULT_MODEL_ID,
        lane_id="format_strict",
        messages=base_messages,
        temperature=0.0,
        extra_salt=salt,
    )
    if hit is not None:
        rec, kind = hit
        return {**rec, "cache_hit": kind, "latency_ms": 0.5}

    messages = list(base_messages)
    last_errors: list[str] = []
    last_output = ""
    total_ms = 0.0
    total_tok = 0
    last_tok_s = 0.0

    for attempt in range(max_retries + 1):
        res = client.race(
            messages,
            n=1,
            max_tokens=max_tokens,
            temperature=0.0,
            enable_thinking=False,
            think_budget=0,
            calm_close=False,
        )
        lane = res["lanes"][0]
        raw_out = lane["content"].strip()
        last_output = raw_out
        total_ms += float(res["total_ms"])
        total_tok += int(lane["tokens_out"])
        last_tok_s = float(res["agg_tok_s"])

        errs: list[str] = []
        parsed: Any = None
        if expect_json or required_keys or json_schema:
            blob = _extract_json_blob(raw_out)
            try:
                parsed = json.loads(blob)
            except Exception as exc:
                errs.append(f"invalid JSON: {exc}")
            else:
                errs.extend(_check_json_schema(parsed, json_schema, required_keys))
        if redact_pii:
            pii_hits = scan_pii_residuals(raw_out)
            if pii_hits:
                errs.append(f"unredacted PII residuals detected: {pii_hits}")
        if not raw_out:
            errs.append("empty output")

        if not errs:
            verifier_name = "json_schema_pii_check" if redact_pii else ("json_schema_check" if (expect_json or required_keys or json_schema) else "nonempty_format_check")
            result = {
                "lane": "format_strict",
                "decision": "ACCEPT_LOCAL",
                "verified": True,
                "verifier_name": verifier_name,
                "output": raw_out,
                "parsed": parsed,
                "attempts": attempt + 1,
                "tokens_out": total_tok,
                "tok_s": last_tok_s,
                "latency_ms": round(total_ms, 2),
                "cache_hit": None,
            }
            cache_obj.put_verified(
                model_id=DEFAULT_MODEL_ID,
                lane_id="format_strict",
                messages=base_messages,
                temperature=0.0,
                response=result,
                verifier_name=verifier_name,
                verified=True,
                tokens_saved=max(16, int(res["prompt_tokens"]) + total_tok),
                extra_salt=salt,
            )
            return result

        last_errors = errs
        messages = list(base_messages) + [
            {"role": "assistant", "content": raw_out},
            {
                "role": "user",
                "content": f"Your output failed mechanical verification: {'; '.join(errs)}. "
                "Fix every error and output ONLY the corrected final result.",
            },
        ]

    return {
        "lane": "format_strict",
        "decision": "ESCALATE_TO_FRONTIER",
        "verified": False,
        "errors": last_errors,
        "output": last_output,
        "attempts": max_retries + 1,
        "tokens_out": total_tok,
        "tok_s": last_tok_s,
        "latency_ms": round(total_ms, 2),
        "cache_hit": None,
    }


# --------------------------------------------------------------------------- Lane 3: Triage & P3 Exact Solver
def solve_aodl_spec_exact(spec: Mapping[str, Any]) -> dict[str, Any]:
    """P3 Deterministic Exact Solver: picks global minimum-cost feasible (env, per-stage models).

    Pure stdlib, ~0.15 ms/plan, zero LLM arithmetic errors.
    Expected spec keys:
      - models: {name: {mem_gib, usd_per_call, skills: [...], backends?: [...], tpu_ok?: bool, remote?: bool, frontier?: bool}}
      - envs: {name: {mem_gib, usd_per_hour, backend?: str, throughput_per_hour?: float|None, on_device_allowed?: bool}}
      - stages: [{id, role?, skill, width}]
      - on_device?: bool, hours?: float, pattern?: str, cache?: dict|None, pruning?: dict|None
    """
    t0 = time.perf_counter()
    models = dict(spec.get("models") or {})
    envs = dict(spec.get("envs") or {})
    stages = list(spec.get("stages") or [])
    on_device = bool(spec.get("on_device", False))
    hours = float(spec.get("hours", 1.0))
    pattern = str(spec.get("pattern") or "pipeline")
    total_width = sum(int(st.get("width", 1)) for st in stages)

    if not models or not envs or not stages:
        raise ValueError("aodl_spec requires non-empty models, envs, and stages")

    def _model_fits_env(mmeta: Mapping[str, Any], emeta: Mapping[str, Any]) -> bool:
        if on_device and (mmeta.get("remote") or mmeta.get("frontier")):
            return False
        if not mmeta.get("remote") and float(mmeta.get("mem_gib", 0.0)) > float(emeta.get("mem_gib", 0.0)) + 1e-9:
            return False
        eback = str(emeta.get("backend") or "any").lower()
        if "backends" in mmeta:
            bks = [str(b).lower() for b in mmeta["backends"]]
            if eback != "any" and eback not in bks and "any" not in bks and not mmeta.get("remote"):
                return False
        elif eback == "tpu" and not mmeta.get("tpu_ok", True) and not mmeta.get("remote"):
            return False
        return True

    def _has_skill(mmeta: Mapping[str, Any], skill: str) -> bool:
        skills = [str(s) for s in (mmeta.get("skills") or ())]
        return "*" in skills or skill in skills

    best_plan: dict[str, Any] | None = None
    for ename, emeta in sorted(envs.items()):
        if on_device and not emeta.get("on_device_allowed", False):
            continue
        tcap = emeta.get("throughput_per_hour")
        if tcap is not None and total_width > float(tcap) * hours + 1e-9:
            continue
        stage_picks: list[dict[str, Any]] = []
        call_cost = 0.0
        feasible = True
        for st in stages:
            sk = str(st["skill"])
            w = int(st.get("width", 1))
            cands = [
                (float(mm.get("usd_per_call", 0.0)), mname)
                for mname, mm in models.items()
                if _has_skill(mm, sk) and _model_fits_env(mm, emeta)
            ]
            if not cands:
                feasible = False
                break
            cands.sort(key=lambda x: (x[0], x[1]))
            unit_cost, chosen = cands[0]
            call_cost += unit_cost * w
            stage_picks.append(
                {
                    "id": st["id"],
                    "role": st.get("role", "worker"),
                    "skill": sk,
                    "width": w,
                    "model": chosen,
                    "stage_usd": round(unit_cost * w, 6),
                }
            )
        if not feasible:
            continue
        env_cost = float(emeta.get("usd_per_hour", 0.0)) * hours
        total_cost = round(env_cost + call_cost, 6)
        cand_plan = {
            "env": ename,
            "pattern": pattern,
            "hours": hours,
            "on_device": on_device,
            "stages": stage_picks,
            "cache": spec.get("cache"),
            "pruning": spec.get("pruning"),
            "env_cost_usd": round(env_cost, 6),
            "call_cost_usd": round(call_cost, 6),
            "total_cost_usd": total_cost,
        }
        if best_plan is None or total_cost < best_plan["total_cost_usd"]:
            best_plan = cand_plan

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    if best_plan is None:
        return {
            "lane": "route_or_spec",
            "mode": "aodl_spec",
            "decision": "ESCALATE_TO_FRONTIER",
            "feasible": False,
            "error": "no feasible (env, stage-model) assignment satisfies constraints",
            "solver_ms": elapsed_ms,
        }
    return {
        "lane": "route_or_spec",
        "mode": "aodl_spec",
        "decision": "ACCEPT_LOCAL",
        "feasible": True,
        "verified": True,
        "verifier_name": "p3_exact_solver",
        "plan": best_plan,
        "solver_ms": elapsed_ms,
    }


def route_or_spec(
    client: VoltronHttpClient,
    *,
    mode: str = "triage",
    text: str = "",
    labels: Sequence[str] = (),
    spec: Mapping[str, Any] | None = None,
    cache: VerifiedEngramCache | None = None,
) -> dict[str, Any]:
    """Lane 3: Fast deterministic label triage OR P3 spec -> exact deterministic solver."""
    m = mode.strip().lower()
    if m == "aodl_spec":
        if spec is not None:
            return solve_aodl_spec_exact(spec)
        # Use Voltron strictly as a JSON spec extractor, then hand to exact deterministic solver!
        extract = format_strict(
            client,
            text=text,
            instruction="Extract the job spec as JSON with keys models, envs, stages, on_device, hours, pattern.",
            expect_json=True,
            required_keys=("models", "envs", "stages"),
            cache=cache,
        )
        if not extract.get("verified") or not isinstance(extract.get("parsed"), dict):
            return {
                "lane": "route_or_spec",
                "mode": "aodl_spec",
                "decision": "ESCALATE_TO_FRONTIER",
                "error": f"spec extraction failed: {extract.get('errors')}",
            }
        solved = solve_aodl_spec_exact(extract["parsed"])
        solved["extraction_latency_ms"] = extract.get("latency_ms")
        return solved

    if not labels:
        raise ValueError("triage mode requires non-empty `labels`")
    clean_labels = [str(lb).strip() for lb in labels if str(lb).strip()]
    cache_obj = cache if cache is not None else VerifiedEngramCache(DEFAULT_CACHE_DB)
    messages = [
        {
            "role": "system",
            "content": "You are a strict classifier. Output ONLY a JSON object {\"label\": \"<one exact allowed label>\", \"confidence\": 0.0..1.0}.",
        },
        {
            "role": "user",
            "content": f"Allowed labels: {json.dumps(clean_labels)}\n\nText:\n{text}",
        },
    ]
    salt = {"labels": clean_labels}
    hit = cache_obj.get_verified(
        model_id=DEFAULT_MODEL_ID,
        lane_id="triage",
        messages=messages,
        temperature=0.0,
        extra_salt=salt,
    )
    if hit is not None:
        rec, kind = hit
        return {**rec, "cache_hit": kind, "latency_ms": 0.5}

    res = client.race(
        messages,
        n=1,
        max_tokens=96,
        temperature=0.0,
        enable_thinking=False,
        think_budget=0,
        calm_close=False,
    )
    lane = res["lanes"][0]
    raw = lane["content"].strip()
    label = None
    conf = None
    try:
        obj = json.loads(_extract_json_blob(raw))
        if isinstance(obj, dict) and str(obj.get("label")) in clean_labels:
            label = str(obj["label"])
            conf = float(obj.get("confidence", 1.0))
    except Exception:
        for cand in clean_labels:
            if raw == cand:
                label = cand
                conf = 1.0
                break

    if label is not None:
        out = {
            "lane": "route_or_spec",
            "mode": "triage",
            "decision": "ACCEPT_LOCAL",
            "verified": True,
            "verifier_name": "allowed_label_enum",
            "label": label,
            "confidence": conf,
            "tokens_out": lane["tokens_out"],
            "tok_s": res["agg_tok_s"],
            "latency_ms": res["total_ms"],
            "cache_hit": None,
        }
        cache_obj.put_verified(
            model_id=DEFAULT_MODEL_ID,
            lane_id="triage",
            messages=messages,
            temperature=0.0,
            response=out,
            verifier_name="allowed_label_enum",
            verified=True,
            tokens_saved=max(16, int(res["prompt_tokens"]) + int(lane["tokens_out"])),
            extra_salt=salt,
        )
        return out

    return {
        "lane": "route_or_spec",
        "mode": "triage",
        "decision": "ESCALATE_TO_FRONTIER",
        "verified": False,
        "raw_output": raw,
        "allowed_labels": clean_labels,
        "latency_ms": res["total_ms"],
    }


# --------------------------------------------------------------------------- Lane 4: Mechanically Verified Code
def _extract_python_code(text: str) -> str:
    m = re.search(r"```(?:python|py)\s*(.*?)```", text, re.S | re.I)
    if m:
        return m.group(1).strip()
    m2 = re.search(r"```\s*(.*?)```", text, re.S)
    if m2:
        return m2.group(1).strip()
    return text.strip()


def _run_python_verifier(code: str, test_code: str, *, timeout_s: float = 5.0) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="voltron_verify_") as tmp:
        script = Path(tmp) / "verify_cand.py"
        script.write_text(f"{code}\n\n# --- MECHANICAL UNIT TESTS ---\n{test_code}\n", encoding="utf-8")
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(script)],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONNOUSERSITE": "1"},
            )
            if proc.returncode == 0:
                return True, (proc.stdout or "PASS").strip()[:400]
            msg = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
            return False, msg[-500:]
        except subprocess.TimeoutExpired:
            return False, f"TimeoutExpired after {timeout_s}s"


def code_verified(
    client: VoltronHttpClient,
    *,
    task: str,
    test_code: str,
    lanes: int = 4,
    max_tokens: int = 768,
    think_budget: int = 256,
    timeout_s: float = 5.0,
    cache: VerifiedEngramCache | None = None,
) -> dict[str, Any]:
    """Lane 4: Batched Voltron Python/TIR generation verified by mechanical unittest execution."""
    if not test_code.strip():
        raise ValueError("code_verified requires non-empty `test_code` for mechanical verification")
    cache_obj = cache if cache is not None else VerifiedEngramCache(DEFAULT_CACHE_DB)
    messages = [
        {
            "role": "system",
            "content": "Write clean, self-contained Python 3 code solving the task. Put the complete solution inside one ```python ... ``` block.",
        },
        {"role": "user", "content": task.strip()},
    ]
    salt = {"test_code": test_code.strip()}
    hit = cache_obj.get_verified(
        model_id=DEFAULT_MODEL_ID,
        lane_id="code_verified",
        messages=messages,
        temperature=0.0,
        extra_salt=salt,
    )
    if hit is not None:
        rec, kind = hit
        return {**rec, "cache_hit": kind, "latency_ms": 0.5}

    n = max(1, min(int(lanes), 8))
    res = client.race(
        messages,
        n=n,
        max_tokens=max_tokens,
        temperature=0.0 if n == 1 else 0.55,
        top_p=0.95,
        enable_thinking=think_budget > 0,
        think_budget=think_budget,
        calm_close=True,
        seed=42,
    )

    failures: list[dict[str, Any]] = []
    for lane in res["lanes"]:
        code = _extract_python_code(lane["content"])
        if not code:
            failures.append({"lane": lane["index"], "error": "empty code"})
            continue
        ok, diag = _run_python_verifier(code, test_code, timeout_s=timeout_s)
        if ok:
            out = {
                "lane": "code_verified",
                "decision": "ACCEPT_LOCAL",
                "verified": True,
                "verifier_name": "python_unittest_exec",
                "winning_lane": lane["index"],
                "code": code,
                "verifier_output": diag,
                "lanes_raced": n,
                "tokens_out": res["total_tokens_out"],
                "tok_s": res["agg_tok_s"],
                "latency_ms": res["total_ms"],
                "cache_hit": None,
            }
            cache_obj.put_verified(
                model_id=DEFAULT_MODEL_ID,
                lane_id="code_verified",
                messages=messages,
                temperature=0.0,
                response=out,
                verifier_name="python_unittest_exec",
                verified=True,
                tokens_saved=max(32, int(res["prompt_tokens"]) + int(res["total_tokens_out"])),
                extra_salt=salt,
            )
            return out
        failures.append({"lane": lane["index"], "error": diag[:240]})

    return {
        "lane": "code_verified",
        "decision": "ESCALATE_TO_FRONTIER",
        "verified": False,
        "lanes_raced": n,
        "failures": failures[:4],
        "tokens_out": res["total_tokens_out"],
        "tok_s": res["agg_tok_s"],
        "latency_ms": res["total_ms"],
        "cache_hit": None,
    }


# --------------------------------------------------------------------------- Lane 5: Parallel B=8 Race + P1 Escalation
def extract_answer_key(text: str, mode: str) -> str:
    s = (text or "").strip()
    if not s:
        return ""
    m = mode.strip().lower()
    if m == "math":
        boxes = re.findall(r"\\boxed\{([^{}]+(?:\{[^{}]*\}[^{}]*)*)\}", s)
        if boxes:
            return re.sub(r"\s+", "", boxes[-1]).strip()
        nums = re.findall(r"-?\d+(?:,\d{3})*(?:\.\d+)?(?:/\d+)?", s)
        if nums:
            return nums[-1].replace(",", "")
        return re.sub(r"\s+", " ", s.splitlines()[-1]).strip().lower()
    if m == "code":
        return re.sub(r"\s+", " ", _extract_python_code(s)).strip()
    if m == "short_answer":
        last = next((ln.strip() for ln in reversed(s.splitlines()) if ln.strip()), s)
        last = re.sub(r"^(?:final\s+answer|answer)\s*[:=-]\s*", "", last, flags=re.I)
        return re.sub(r"\s+", " ", last).strip(" .\"'`").lower()
    # freeform
    first_line = next((ln.strip() for ln in s.splitlines() if ln.strip()), s)
    return re.sub(r"\s+", " ", first_line[:160]).strip().lower()


def score_p1_escalation(
    lanes: Sequence[Mapping[str, Any]],
    *,
    mode: str = "math",
    min_margin: float = 0.25,
    min_closed: float = 0.75,
) -> dict[str, Any]:
    """Pure-Python P1 Vote-Margin + Closed-Fraction escalation rule (Council Day-0 proven)."""
    total = len(lanes)
    if total == 0:
        return {
            "decision": "ESCALATE_TO_FRONTIER",
            "reason": "no_lanes",
            "closed_fraction": 0.0,
            "vote_margin": 0.0,
            "top_candidates": [],
        }

    closed_lanes = [l for l in lanes if l.get("closed") and str(l.get("content") or "").strip()]
    closed_frac = len(closed_lanes) / total
    counts: collections.Counter[str] = collections.Counter()
    samples: dict[str, str] = {}
    for l in closed_lanes:
        key = extract_answer_key(str(l.get("content") or ""), mode)
        if not key:
            continue
        counts[key] += 1
        samples.setdefault(key, str(l.get("content") or ""))

    ranked = counts.most_common(4)
    denom = max(1, sum(counts.values()))
    top1_votes = ranked[0][1] if ranked else 0
    top2_votes = ranked[1][1] if len(ranked) > 1 else 0
    top1_share = top1_votes / total
    top2_share = top2_votes / total
    vote_margin = top1_share - top2_share

    entropy = 0.0
    for _, cnt in counts.items():
        p = cnt / denom
        entropy -= p * math.log2(max(p, 1e-12))

    top_candidates = [
        {"key": k, "votes": v, "share": round(v / total, 4), "sample": samples[k][:400]}
        for k, v in ranked
    ]

    reasons: list[str] = []
    if closed_frac < min_closed:
        reasons.append(f"closed_fraction={closed_frac:.2f} < {min_closed:.2f}")
    if vote_margin < min_margin:
        reasons.append(f"vote_margin={vote_margin:.2f} < {min_margin:.2f}")
    if top1_votes < min(2, total):
        reasons.append(f"top1_votes={top1_votes} < {min(2, total)}")

    accept = not reasons and bool(ranked)
    return {
        "decision": "ACCEPT_LOCAL" if accept else "ESCALATE_TO_FRONTIER",
        "reason": "strong_margin_and_closure" if accept else "; ".join(reasons or ["no_valid_candidates"]),
        "winner_key": ranked[0][0] if ranked else None,
        "winner_answer": samples[ranked[0][0]] if ranked else "",
        "closed_fraction": round(closed_frac, 4),
        "top1_share": round(top1_share, 4),
        "top2_share": round(top2_share, 4),
        "vote_margin": round(vote_margin, 4),
        "entropy_bits": round(entropy, 3),
        "top_candidates": top_candidates,
    }


def race_b8(
    client: VoltronHttpClient,
    *,
    prompt: str,
    system_prompt: str = "",
    mode: str = "math",
    lanes: int = 8,
    max_tokens: int = 640,
    think_budget: int = 320,
    temperature: float = 0.6,
    top_p: float = 0.95,
    min_margin: float = 0.25,
    min_closed: float = 0.75,
    seed: int = 7,
) -> dict[str, Any]:
    """Lane 5: Parallel B=4..16 candidate racing with P1 auto-escalation (NEVER caches consensus!)."""
    default_sys = (
        "Solve carefully and end with the final answer clearly marked (use \\boxed{...} for math)."
        if mode == "math"
        else "Give a concise, direct final answer."
    )
    messages = [
        {"role": "system", "content": system_prompt.strip() or default_sys},
        {"role": "user", "content": prompt.strip()},
    ]
    n = max(2, min(int(lanes), 16))
    res = client.race(
        messages,
        n=n,
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=top_p,
        enable_thinking=think_budget > 0,
        think_budget=think_budget,
        calm_close=True,
        seed=seed,
    )
    p1 = score_p1_escalation(res["lanes"], mode=mode, min_margin=min_margin, min_closed=min_closed)
    out: dict[str, Any] = {
        "lane": "race_b8",
        "mode": mode,
        "lanes_raced": len(res["lanes"]),
        "consensus_cached": False,  # Hard invariant: never write consensus to Engram L1-A
        **p1,
        "prompt_tokens": res["prompt_tokens"],
        "tokens_out": res["total_tokens_out"],
        "agg_tok_s": res["agg_tok_s"],
        "per_lane_tok_s": res["per_lane_tok_s"],
        "latency_ms": res["total_ms"],
    }
    if p1["decision"] != "ACCEPT_LOCAL":
        out["residual_packet"] = {
            "prompt_preview": prompt[:300],
            "reason": p1["reason"],
            "closed_fraction": p1["closed_fraction"],
            "vote_margin": p1["vote_margin"],
            "competing_candidates": p1["top_candidates"][:3],
        }
    return out
