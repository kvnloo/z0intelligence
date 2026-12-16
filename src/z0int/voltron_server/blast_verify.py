"""blast_verify: high-B ephemeral-context verification engine.

A frontier model writes an ephemeral context: a SPEC (what to produce) and a VERIFIER
(Python source defining ``verify(ns)``, usually with an input generator and a brute-force
oracle inside). ``blast_verify`` asks a small local or remote model for ``n_trials``
candidates in parallel chunks, extracts the Python from each, dedups by AST, runs every
unique candidate in its own subprocess against the verifier, and stops at the first
candidate the verifier accepts. It returns a packet under 300 tokens.

Verifier contract
-----------------
``verifier_code`` must define ``verify(ns: dict) -> bool | tuple[bool, str]``.
``ns`` is the namespace the candidate's code was executed in. ``True`` means the
candidate is mechanically confirmed: a correct solution in ``witness`` mode, or an input
that breaks the target in ``counterexample`` mode (the verifier decides what that means).
The optional string is a short detail (for example the failing input) put in the packet.

Only verified results are cached, and a cached result is re-verified before reuse.
The subprocess sandbox protects the host (timeouts, CPU/file limits, temp cwd, ``-I``);
it does not stop a hostile candidate from tampering with the verifier in-process.
"""
from __future__ import annotations

import ast
import hashlib
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Any

PACKET_TOKEN_CAP = 300
DEFAULT_MODEL = "voltron-1.3-mini"
MODES = ("witness", "counterexample")

SYSTEM_PROMPTS = {
    "witness": (
        "You write Python 3 code. Reply with exactly one ```python code block and nothing "
        "else. The code must define what the SPEC asks for. Standard library only. "
        "No input(), no prints, no tests, no explanations."
    ),
    "counterexample": (
        "You find bugs. Reply with exactly one ```python code block and nothing else. "
        "Define counterexample() that returns ONE input on which the TARGET described in "
        "the SPEC gives a wrong answer, in the format the SPEC asks for. Standard library "
        "only. No prose."
    ),
}

# Runs inside the sandbox subprocess. Limits are set here so no preexec_fn is needed.
_RUNNER = r'''
import json, os, resource, sys
_cpu = int(sys.argv[3]) + 1
for _lim, _val in ((resource.RLIMIT_CPU, (_cpu, _cpu + 1)),
                   (resource.RLIMIT_FSIZE, (16 << 20, 16 << 20)),
                   (resource.RLIMIT_CORE, (0, 0))):
    try:
        resource.setrlimit(_lim, _val)
    except (ValueError, OSError):
        pass
_tag = sys.argv[4]
_cand_src = open(sys.argv[1]).read()
_ver_src = open(sys.argv[2]).read()
sys.argv = ["candidate"]
_out = sys.stdout
sys.stdout = open(os.devnull, "w")
try:
    _cand = {"__name__": "candidate"}
    exec(compile(_cand_src, "candidate.py", "exec"), _cand)
    _ver = {"__name__": "verifier"}
    exec(compile(_ver_src, "verifier.py", "exec"), _ver)
    _r = _ver["verify"](_cand)
    if isinstance(_r, tuple):
        _ok = bool(_r[0]) if _r else False
        _detail = str(_r[1]) if len(_r) > 1 else ""
    else:
        _ok, _detail = bool(_r), ""
    _res = {"ok": _ok, "detail": _detail[:400]}
except BaseException as _e:
    _res = {"ok": False, "detail": (type(_e).__name__ + ": " + str(_e))[:200]}
_out.write("\n" + _tag + json.dumps(_res) + "\n")
_out.flush()
'''

_VERIFIED_CACHE: dict[str, dict[str, Any]] = {}
_CACHE_LOCK = threading.Lock()


# ---------------------------------------------------------------- token accounting

def count_tokens(text: str) -> int:
    """Conservative token estimate: words, punctuation and newlines each count as one.

    BPE tokenizers merge most identifiers and spaces, so this overestimates for prose
    and roughly matches for code. The packet cap is enforced against this count.
    """
    return len(re.findall(r"\w+|[^\w\s]", text)) + text.count("\n")


def packet_tokens(packet: dict[str, Any]) -> int:
    return count_tokens(json.dumps(packet, separators=(",", ":")))


# ---------------------------------------------------------------- candidate handling

_FENCE = re.compile(r"```(?:python|py|python3)?[ \t]*\n(.*?)(?:```|\Z)", re.S | re.I)
_THINK = re.compile(r"<think>.*?(?:</think>|\Z)", re.S)


def extract_code(text: str) -> str | None:
    """Return the Python code in a model reply, or None if nothing parses."""
    if not text:
        return None
    text = _THINK.sub("", text)
    blocks = [b.strip() for b in _FENCE.findall(text) if b.strip()]
    if not blocks and "```" not in text:
        blocks = [text.strip()]
    for block in sorted(blocks, key=len, reverse=True):
        try:
            ast.parse(block)
            return block
        except SyntaxError:
            continue
    return None


def _strip_docstrings(tree: ast.AST) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                node.body = body[1:] or [ast.Pass()]
    return tree


def canonical_code(code: str) -> str:
    """Code with comments, docstrings and formatting normalised (used for dedup and packets)."""
    try:
        return ast.unparse(_strip_docstrings(ast.parse(code)))
    except (SyntaxError, ValueError, RecursionError):
        return code.strip()


def code_key(code: str) -> str:
    return hashlib.sha256(canonical_code(code).encode()).hexdigest()


class _ProcRegistry:
    """Tracks live sandbox processes so a short-circuit can kill them."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen[Any]] = set()
        self.closed = False

    def add(self, p: subprocess.Popen[Any]) -> bool:
        with self._lock:
            if self.closed:
                return False
            self._procs.add(p)
            return True

    def remove(self, p: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._procs.discard(p)

    def kill_all(self) -> None:
        with self._lock:
            self.closed = True
            procs = list(self._procs)
        for p in procs:
            _killpg(p)


def _killpg(p: subprocess.Popen[Any]) -> None:
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def run_candidate(code: str, verifier_code: str, timeout_s: float = 2.0,
                  registry: _ProcRegistry | None = None) -> dict[str, Any]:
    """Execute one candidate against the verifier in an isolated subprocess.

    Returns {"ok", "detail", "status", "ms"} where status is one of
    pass / fail / timeout / crash / killed.
    """
    t0 = time.perf_counter()
    tag = "@@BV" + os.urandom(8).hex() + "@@"
    with tempfile.TemporaryDirectory(prefix="bv_") as td:
        paths = {}
        for name, src in (("cand.py", code), ("ver.py", verifier_code), ("run.py", _RUNNER)):
            paths[name] = os.path.join(td, name)
            with open(paths[name], "w", encoding="utf-8") as f:
                f.write(src)
        out_path = os.path.join(td, "out.txt")
        cpu = max(1, int(timeout_s + 0.999))
        with open(out_path, "wb") as out_f:
            p = subprocess.Popen(
                [sys.executable, "-I", paths["run.py"], paths["cand.py"], paths["ver.py"], str(cpu), tag],
                stdin=subprocess.DEVNULL, stdout=out_f, stderr=subprocess.DEVNULL,
                cwd=td, start_new_session=True, env={"PATH": "/usr/bin:/bin", "PYTHONHASHSEED": "0"},
            )
            if registry is not None and not registry.add(p):
                _killpg(p)
                p.wait()
                return {"ok": False, "detail": "", "status": "killed", "ms": _ms(t0)}
            try:
                p.wait(timeout=timeout_s)
                timed_out = False
            except subprocess.TimeoutExpired:
                timed_out = True
                _killpg(p)
                p.wait()
            finally:
                if registry is not None:
                    registry.remove(p)
        if timed_out:
            return {"ok": False, "detail": f"timeout>{timeout_s}s", "status": "timeout", "ms": _ms(t0)}
        with open(out_path, "rb") as f:
            raw = f.read(1 << 20).decode("utf-8", "replace")
    idx = raw.rfind(tag)
    if idx < 0:
        status = "killed" if p.returncode in (-signal.SIGKILL,) else "crash"
        return {"ok": False, "detail": f"exit={p.returncode}", "status": status, "ms": _ms(t0)}
    try:
        res = json.loads(raw[idx + len(tag):].splitlines()[0])
    except (ValueError, IndexError):
        return {"ok": False, "detail": "bad result line", "status": "crash", "ms": _ms(t0)}
    ok = bool(res.get("ok"))
    return {"ok": ok, "detail": str(res.get("detail", "")), "status": "pass" if ok else "fail", "ms": _ms(t0)}


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 1)


# ---------------------------------------------------------------- generation

class _ConnRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns: set[http.client.HTTPConnection] = set()
        self.closed = False

    def add(self, c: http.client.HTTPConnection) -> bool:
        with self._lock:
            if self.closed:
                return False
            self._conns.add(c)
            return True

    def remove(self, c: http.client.HTTPConnection) -> None:
        with self._lock:
            self._conns.discard(c)

    def close_all(self) -> None:
        """Drop in-flight requests; vLLM aborts a request when its client disconnects."""
        with self._lock:
            self.closed = True
            conns = list(self._conns)
        for c in conns:
            try:
                if c.sock is not None:
                    c.sock.shutdown(2)
                c.close()
            except OSError:
                pass


def build_messages(context_spec: str, mode: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPTS[mode]},
        {"role": "user", "content": "SPEC:\n" + context_spec.strip() + "\n\nReply with one ```python block only."},
    ]


def generate_chunk(backend_url: str, model_id: str, messages: list[dict[str, str]], n: int,
                   temperature: float, seed: int, max_tokens: int, timeout_s: float,
                   conns: _ConnRegistry | None = None) -> dict[str, Any]:
    """One OpenAI-compatible chat request with ``n`` samples and thinking off."""
    u = urllib.parse.urlparse(backend_url.rstrip("/") + "/chat/completions")
    body = json.dumps({
        "model": model_id,
        "messages": messages,
        "n": n,
        "temperature": temperature,
        "top_p": 0.95,
        "seed": seed,
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": False},
    })
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = cls(u.hostname or "127.0.0.1", u.port, timeout=timeout_s)
    if conns is not None and not conns.add(conn):
        return {"texts": [], "completion_tokens": 0, "error": "cancelled"}
    try:
        conn.request("POST", u.path, body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = resp.read()
        if resp.status != 200:
            return {"texts": [], "completion_tokens": 0, "error": f"http {resp.status}: {data[:200]!r}"}
        obj = json.loads(data)
        texts = [(c.get("message") or {}).get("content") or "" for c in obj.get("choices", [])]
        usage = obj.get("usage") or {}
        return {"texts": texts, "completion_tokens": int(usage.get("completion_tokens") or 0),
                "model": obj.get("model"), "error": None}
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return {"texts": [], "completion_tokens": 0, "error": f"{type(exc).__name__}: {exc}"[:200]}
    finally:
        if conns is not None:
            conns.remove(conn)
        conn.close()


def plan_chunks(n_trials: int, chunk_size: int) -> list[int]:
    chunk_size = max(1, chunk_size)
    full, rem = divmod(n_trials, chunk_size)
    return [chunk_size] * full + ([rem] if rem else [])


# ---------------------------------------------------------------- packet

def _fit_packet(packet: dict[str, Any], cap: int = PACKET_TOKEN_CAP) -> dict[str, Any]:
    """Shrink free-text fields until the packet is under ``cap`` tokens."""
    for field in ("detail", "fail_hint", "witness_or_counterexample"):
        while packet_tokens(packet) > cap and packet.get(field):
            s = packet[field]
            keep = max(0, int(len(s) * 0.8) - 8)
            packet[field] = (s[:keep] + "…") if keep > 0 else ""
    while packet_tokens(packet) > cap and packet.get("backend"):
        packet.pop("backend")
    return packet


def _cache_key(mode: str, context_spec: str, verifier_code: str) -> str:
    return hashlib.sha256(json.dumps([mode, context_spec, verifier_code]).encode()).hexdigest()


def clear_cache() -> None:
    with _CACHE_LOCK:
        _VERIFIED_CACHE.clear()


def cache_size() -> int:
    with _CACHE_LOCK:
        return len(_VERIFIED_CACHE)


# ---------------------------------------------------------------- engine

def blast_verify(context_spec: str, verifier_code: str, n_trials: int = 64, mode: str = "witness",
                 backend_url: str = "http://127.0.0.1:11531/v1", model_id: str = DEFAULT_MODEL,
                 enable_thinking: bool = False, max_tokens: int = 512, timeout_s: float = 15.0,
                 *, chunk_size: int = 16, exec_timeout_s: float = 2.0, exec_workers: int | None = None,
                 gen_concurrency: int | None = None, temperatures: tuple[float, ...] = (0.7, 1.0, 0.4, 1.2),
                 seed: int = 1, short_circuit: bool = True, use_cache: bool = True,
                 return_trace: bool = False) -> dict[str, Any]:
    """Blast ``n_trials`` context-conditioned samples through the verifier.

    Returns a packet {status, mode, witness_or_counterexample, detail, n_generated,
    n_unique, n_executed, n_passed, wall_ms, gen_ms, tok_s, ...} under 300 tokens.
    status: verified / exhausted (all candidates failed) / timeout / no_candidates / error.
    """
    if enable_thinking:
        raise ValueError("enable_thinking=True is banned on Voltron tool/code bursts")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if n_trials < 1:
        raise ValueError("n_trials must be >= 1")
    if "def verify" not in verifier_code:
        raise ValueError("verifier_code must define verify(ns)")

    t0 = time.perf_counter()
    deadline = t0 + timeout_s
    key = _cache_key(mode, context_spec, verifier_code)

    if use_cache:
        with _CACHE_LOCK:
            hit = _VERIFIED_CACHE.get(key)
        if hit is not None:
            r = run_candidate(hit["code"], verifier_code, exec_timeout_s)
            if r["ok"]:
                pkt = {"status": "verified", "mode": mode, "cached": True,
                       "witness_or_counterexample": canonical_code(hit["code"]), "detail": r["detail"],
                       "n_generated": 0, "n_unique": 0, "n_executed": 1, "n_passed": 1,
                       "wall_ms": _ms(t0), "gen_ms": 0.0, "tok_s": 0.0}
                return _fit_packet(pkt)
            with _CACHE_LOCK:
                _VERIFIED_CACHE.pop(key, None)

    messages = build_messages(context_spec, mode)
    chunks = plan_chunks(n_trials, chunk_size)
    exec_workers = exec_workers or min(32, (os.cpu_count() or 4) * 2)
    gen_concurrency = gen_concurrency or len(chunks)
    procs, conns = _ProcRegistry(), _ConnRegistry()
    gen_pool = ThreadPoolExecutor(max_workers=gen_concurrency, thread_name_prefix="bv-gen")
    exec_pool = ThreadPoolExecutor(max_workers=exec_workers, thread_name_prefix="bv-exec")

    gen_futs: dict[Future[Any], int] = {}
    for i, n in enumerate(chunks):
        temp = temperatures[i % len(temperatures)]
        f = gen_pool.submit(generate_chunk, backend_url, model_id, messages, n, temp, seed + i,
                            max_tokens, max(1.0, deadline - time.perf_counter()) + 0.5, conns)
        gen_futs[f] = n
    exec_futs: dict[Future[Any], str] = {}
    codes: dict[str, str] = {}
    results: dict[str, dict[str, Any]] = {}
    n_generated = 0
    completion_tokens = 0
    errors: list[str] = []
    observed_models: set[str] = set()
    gen_end = None
    winner: str | None = None
    status = None
    pending: set[Future[Any]] = set(gen_futs)
    n_extract_fail = 0

    try:
        while pending:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                status = "timeout"
                break
            done, pending = wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
            for f in done:
                if f in gen_futs:
                    res = f.result()
                    if res.get("error"):
                        errors.append(res["error"])
                    if res.get("model"):
                        observed_models.add(res["model"])
                    completion_tokens += res["completion_tokens"]
                    n_generated += len(res["texts"])
                    for text in res["texts"]:
                        code = extract_code(text)
                        if code is None:
                            n_extract_fail += 1
                            continue
                        k = code_key(code)
                        if k in codes:
                            continue
                        codes[k] = code
                        ef = exec_pool.submit(run_candidate, code, verifier_code, exec_timeout_s, procs)
                        exec_futs[ef] = k
                        pending.add(ef)
                    if all(g.done() for g in gen_futs):
                        gen_end = time.perf_counter()
                else:
                    k = exec_futs[f]
                    r = f.result()
                    results[k] = r
                    if r["ok"] and winner is None:
                        winner = k
            if winner is not None and short_circuit:
                status = "verified"
                break
    finally:
        procs.kill_all()
        conns.close_all()
        exec_pool.shutdown(wait=False, cancel_futures=True)
        gen_pool.shutdown(wait=False, cancel_futures=True)

    if gen_end is None:
        gen_end = time.perf_counter()
    if status is None:
        if winner is not None:
            status = "verified"
        elif time.perf_counter() >= deadline:
            status = "timeout"
        elif not codes:
            status = "error" if errors and n_generated == 0 else "no_candidates"
        else:
            status = "exhausted"

    executed = {k: r for k, r in results.items() if r["status"] != "killed"}
    gen_s = max(1e-6, gen_end - t0)
    pkt: dict[str, Any] = {
        "status": status,
        "mode": mode,
        "witness_or_counterexample": canonical_code(codes[winner]) if winner else None,
        "detail": results[winner]["detail"] if winner else "",
        "n_generated": n_generated,
        "n_unique": len(codes),
        "n_executed": len(executed),
        "n_passed": sum(1 for r in executed.values() if r["ok"]),
        "wall_ms": _ms(t0),
        "gen_ms": round(gen_s * 1000, 1),
        "tok_s": round(completion_tokens / gen_s, 1),
    }
    if winner is None:
        fails = Counter(_hint(r["detail"]) for r in executed.values() if not r["ok"])
        if fails:
            pkt["fail_hint"] = "; ".join(f"{c}x {d}" for d, c in fails.most_common(2))
        elif errors:
            pkt["fail_hint"] = errors[0][:120]
    if winner and use_cache:
        with _CACHE_LOCK:
            _VERIFIED_CACHE[key] = {"code": codes[winner]}
    pkt = _fit_packet(pkt)
    if return_trace:
        # Kept outside the packet: benchmark loggers want these, frontier callers do not.
        pkt = dict(pkt)
        pkt["_trace"] = {"completion_tokens": completion_tokens, "errors": errors[:5],
                         "observed_models": sorted(observed_models), "n_extract_fail": n_extract_fail,
                         "status_counts": dict(Counter(r["status"] for r in results.values())),
                         "chunks": chunks, "exec_workers": exec_workers}
    return pkt


def _hint(detail: str) -> str:
    return re.sub(r"\s+", " ", detail)[:60]
