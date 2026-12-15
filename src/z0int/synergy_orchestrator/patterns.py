"""Orchestration patterns over a pluggable model client.

Patterns:
  FrontierSolo            Tier 3 answers alone (the baseline the optimizer must beat).
  Tier0Spec2Exec          Tier 1 writes an executable spec, Tier 0 runs it exactly.
  BottomUpP1Cascade       Tier 1 samples B=8, votes; escalate to Tier 3 unless margin and closure clear.
  TopDownFrontierOffload  Tier 3 plans (<400 tok) a DAG, Tier 1/0 execute it, Tier 3 finalizes (<250 tok).
  MassiveContextVerify    Tier 3 plans (<=400 tok), Tier 1.5 A100 swarm runs K context-conditioned trials,
                          the Tier-0 mechanical oracle checks each; first verified witness wins.
  RepoLocalizeAndRace     Line-verified fault packet (<4K chars), reproducer, Tier 2 patch race,
                          DiffProbe property fuzzer, Tier 3 only on the residual.

Clients:
  ScriptedClient   deterministic, CPU-only (tests, replays).
  HttpOpenAIClient OpenAI-compatible HTTP for *local* backends only (:11531 etc). Remote backends
                   are refused with SpendRefused, so this module can never spend money.
"""
from __future__ import annotations

import difflib
import itertools
import json
import math
import random
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

from .inventory import DomainExclusion, L1ACacheGuard, ModelInventory
from .oracles import extract_answer, extract_code, run_python, verify
from .schema import MECHANICAL_ORACLES, ModelProfile, OrchestrationStep, SynergyRun, SynergyTask, build_run, sha256_text

PLAN_CAP_TOK = 400
FINAL_CAP_TOK = 250
FAULT_PACKET_MAX_CHARS = 4000


def est_tokens(text: str) -> int:
    return 0 if not text else max(1, math.ceil(len(text) / 4))


# ---------------------------------------------------------------------------------------------
# Clients
# ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Completion:
    text: str
    in_tok: int
    out_tok: int
    wall_ms: float
    finish_reason: str = "stop"  # "stop" | "length"


class ModelClient(Protocol):
    def complete(self, model_id: str, prompt: str, *, max_tokens: int, n: int = 1,
                 temperature: float = 0.0, extra: Mapping[str, Any] | None = None) -> list[Completion]: ...


Responder = Callable[[str, int], str]  # (prompt, sample_index) -> text


class ScriptedClient:
    """Deterministic client. script[model_id] is a str, a list (indexed by sample), or a callable."""

    def __init__(self, script: Mapping[str, str | Sequence[str] | Responder], *, ms_per_tok: float = 1.0):
        self.script = dict(script)
        self.ms_per_tok = ms_per_tok
        self.calls: list[tuple[str, str, int, int]] = []  # (model_id, prompt, max_tokens, n)
        self.extras: list[Mapping[str, Any] | None] = []  # request payload extras, parallel to calls

    def complete(self, model_id, prompt, *, max_tokens, n=1, temperature=0.0, extra=None):
        if model_id not in self.script:
            raise KeyError(f"ScriptedClient has no script for {model_id}")
        self.calls.append((model_id, prompt, max_tokens, n))
        self.extras.append(dict(extra) if extra else None)
        src = self.script[model_id]
        out = []
        for i in range(n):
            if callable(src):
                text = src(prompt, i)
            elif isinstance(src, str):
                text = src
            else:
                text = src[i % len(src)]
            finish = "stop"
            if est_tokens(text) > max_tokens:
                text, finish = text[: max_tokens * 4], "length"
            o = est_tokens(text)
            out.append(Completion(text, est_tokens(prompt), o, o * self.ms_per_tok, finish))
        return out

    def calls_to(self, model_id: str) -> int:
        return sum(1 for c in self.calls if c[0] == model_id)


class SpendRefused(PermissionError):
    pass


def _is_local_url(url: str) -> bool:
    return url.startswith(("http://127.0.0.1", "http://localhost"))


def resolve_endpoint(profile: ModelProfile, lane: int | None) -> str | None:
    """Deterministically pin lane i to endpoints[i % n] (None when the profile has no replicas)."""
    eps = profile.endpoints
    if not eps or lane is None:
        return None
    return eps[lane % len(eps)]


class HttpOpenAIClient:
    """Live client for local OpenAI-compatible servers. Refuses every non-local backend ($0 spend).

    Profiles may list several replica `endpoints` (e.g. 2x CUDA MPS). Requests carrying a `lane` are
    pinned to endpoints[lane % n] so each replica keeps a warm prefix cache for its lanes; requests
    without a lane use a thread-safe round-robin counter. `ModelProfile.backend_url` stays the default.
    """

    def __init__(self, inventory: ModelInventory, *, timeout_s: float = 120.0):
        self.inventory = inventory
        self.timeout_s = timeout_s
        self._rr = itertools.count()
        self._rr_lock = threading.Lock()

    def select_endpoint(self, model_id: str, lane: int | None = None) -> str:
        p = self.inventory.get(model_id)
        if not p.endpoints:
            return p.backend_url
        pinned = resolve_endpoint(p, lane)
        if pinned is not None:
            return pinned
        with self._rr_lock:
            i = next(self._rr)
        return p.endpoints[i % len(p.endpoints)]

    def endpoint(self, model_id: str, lane: int | None = None, *, preferred: str | None = None) -> str:
        p = self.inventory.get(model_id)
        url = preferred if preferred and preferred in p.endpoints else self.select_endpoint(model_id, lane)
        if not _is_local_url(url):
            raise SpendRefused(f"{model_id} backend {url!r} is not a local HTTP server; live calls refused")
        return url.rstrip("/") + "/chat/completions"

    def complete(self, model_id, prompt, *, max_tokens, n=1, temperature=0.0, extra=None):
        lane = extra.get("lane") if extra else None
        url = self.endpoint(model_id, lane if isinstance(lane, int) else None,
                            preferred=extra.get("endpoint") if extra else None)
        payload = {"model": model_id, "messages": [{"role": "user", "content": prompt}],
                   "max_tokens": max_tokens, "n": n, "temperature": temperature}
        if extra and "enable_thinking" in extra:  # vLLM/Qwen-style chat template switch
            payload["chat_template_kwargs"] = {"enable_thinking": bool(extra["enable_thinking"])}
        body = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=self.timeout_s) as r:  # noqa: S310 - local only
            data = json.loads(r.read())
        ms = (time.perf_counter() - t0) * 1000.0
        usage = data.get("usage") or {}
        choices = data.get("choices") or []
        in_tok = int(usage.get("prompt_tokens", est_tokens(prompt)))
        outs = []
        for c in choices[:n]:
            text = (c.get("message") or {}).get("content") or ""
            outs.append(Completion(text, in_tok, est_tokens(text), ms / max(1, len(choices)),
                                   "length" if c.get("finish_reason") == "length" else "stop"))
        return outs

    def probe(self, model_id: str) -> dict[str, Any]:
        url = self.endpoint(model_id).rsplit("/chat/completions", 1)[0] + "/models"
        try:
            with urllib.request.urlopen(url, timeout=3) as r:  # noqa: S310 - local only
                return {"ok": True, "status": r.status}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)[:200]}


# ---------------------------------------------------------------------------------------------
# Context and recording
# ---------------------------------------------------------------------------------------------

@dataclass
class RunContext:
    inventory: ModelInventory
    client: ModelClient
    guard: L1ACacheGuard | None = None
    _seq: itertools.count = field(default_factory=itertools.count)

    def next_run_id(self, policy_id: str, task_id: str) -> str:
        return sha256_text(f"{policy_id}|{task_id}|{next(self._seq)}|{time.time_ns()}")[:24]


@dataclass
class PatternResult:
    run: SynergyRun
    diagnostics: dict[str, Any]


class _Recorder:
    def __init__(self, ctx: RunContext):
        self.ctx = ctx
        self.steps: list[OrchestrationStep] = []

    def _add(self, role, model_id, direction, in_tok, out_tok, wall_ms, verified_ok, artifact, meta=None):
        p = self.ctx.inventory.get(model_id)
        self.steps.append(OrchestrationStep(
            step_idx=len(self.steps), role=role, model_id=model_id, tier=p.tier, direction=direction,
            in_tok=in_tok, out_tok=out_tok, wall_ms=float(wall_ms),
            usd_cost=p.cost(in_tok, out_tok) + p.gpu_cost(wall_ms),
            verified_ok=verified_ok, artifact_sha=sha256_text(artifact),
            meta=json.dumps(meta, sort_keys=True, separators=(",", ":")) if meta else "",
        ))

    def call(self, role, model_id, direction, prompt, *, max_tokens, n=1, temperature=0.0,
             verified_ok=None, extra=None) -> list[Completion]:
        kw = {"extra": extra} if extra else {}  # only pass extras when used: older clients stay valid
        outs = self.ctx.client.complete(model_id, prompt, max_tokens=max_tokens, n=n, temperature=temperature, **kw)
        return self.record(role, model_id, direction, prompt, outs, verified_ok=verified_ok, meta=extra)

    def record(self, role, model_id, direction, prompt, outs, *, verified_ok=None, meta=None) -> list[Completion]:
        """Record already-obtained completions (used to log concurrent lanes in deterministic order)."""
        if not outs:
            outs = [Completion("", est_tokens(prompt), 0, 0.0, "stop")]
        in_tok = outs[0].in_tok  # one prompt, n samples (shared prefill)
        out_tok = sum(c.out_tok for c in outs)
        wall = max(c.wall_ms for c in outs)
        self._add(role, model_id, direction, in_tok, out_tok, wall, verified_ok, "\n\x1e".join(c.text for c in outs),
                  meta=meta)
        return outs

    def exact(self, role, code: str, direction="bottom_up", *, solver="exact-solver"):
        t0 = time.perf_counter()
        res = run_python(code)
        self._add(role, solver, direction, 0, 0, (time.perf_counter() - t0) * 1000.0, res.ok, code + res.stdout)
        return res

    def mark_last(self, verified_ok: bool | None) -> None:
        if self.steps:
            s = self.steps[-1]
            self.steps[-1] = OrchestrationStep(**{**s.__dict__, "verified_ok": verified_ok})


class Pattern:
    name = "pattern"
    solo_roles: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()

    def __init__(self, **assignment: Any):
        missing = [r for r in self.roles if r not in assignment]
        if missing:
            raise ValueError(f"{self.name} missing role assignment(s): {missing}")
        self.assignment = assignment

    def models(self) -> list[tuple[str, str]]:
        out = []
        for role in self.roles:
            v = self.assignment[role]
            for m in (v if isinstance(v, (list, tuple)) else [v]):
                out.append((role, m))
        return out

    def preflight(self, task: SynergyTask, inventory: ModelInventory) -> None:
        """Hard exclusions are checked before any model call, so a refused route costs nothing."""
        for role, m in self.models():
            inventory.check_route(m, task.domain, solo=role in self.solo_roles)

    def policy_id(self) -> str:
        parts = [f"{r}={','.join(v) if isinstance(v, (list, tuple)) else v}"
                 for r, v in sorted(self.assignment.items()) if r in self.roles]
        return f"{self.name}[{';'.join(parts)}]"

    def run(self, task: SynergyTask, ctx: RunContext) -> PatternResult:
        self.preflight(task, ctx.inventory)
        rec = _Recorder(ctx)
        answer, diag = self._execute(task, ctx, rec)
        ok = verify(task, answer) if answer is not None else (False if task.oracle_kind != "none" else None)
        if "verified" in diag:  # pattern-specific verifier (e.g. repo fuzzer) overrides
            ok = diag["verified"]
        diag.setdefault("pattern", self.name)
        pid = self.policy_id()
        run = build_run(run_id=ctx.next_run_id(pid, task.task_id), policy_id=pid, task=task,
                        final_answer=answer or "", verified_pass=ok is True, steps=rec.steps)
        if ctx.guard is not None and answer is not None:
            last_model = rec.steps[-1].model_id if rec.steps else "none"
            evidence = "mechanical" if ok is not None else diag.get("evidence", "none")
            diag["cache"] = ctx.guard.admit(task, last_model, answer, verified_ok=ok, evidence=evidence,
                                            tokens_saved=run.frontier_tokens).reason
        return PatternResult(run, diag)

    def _execute(self, task, ctx, rec) -> tuple[str | None, dict]:
        raise NotImplementedError


# ---------------------------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------------------------

class FrontierSolo(Pattern):
    name = "FrontierSolo"
    roles = ("solver",)
    solo_roles = ("solver",)

    def _execute(self, task, ctx, rec):
        out = rec.call("solo", self.assignment["solver"], "solo",
                       f"{task.prompt}\n\nEnd with one line: ANSWER: <answer>",
                       max_tokens=self.assignment.get("max_tokens", 2048))
        text = out[0].text
        if task.oracle_kind in ("python_exec", "unit_test"):
            return extract_code(text), {"evidence": "none"}
        return extract_answer(text), {"evidence": "none"}


class Tier0Spec2Exec(Pattern):
    """Tier 1 translates the task into a Python program that prints the answer; Tier 0 runs it."""
    name = "Tier0Spec2Exec"
    roles = ("spec",)
    solo_roles = ("spec",)

    def _execute(self, task, ctx, rec):
        out = rec.call("spec", self.assignment["spec"], "bottom_up",
                       "Translate the problem into a self-contained Python program that prints only the final "
                       f"answer. Do not solve it in prose.\n\n{task.prompt}",
                       max_tokens=self.assignment.get("max_tokens", 768))
        code = extract_code(out[0].text)
        res = rec.exact("solve", code)
        if not res.ok:
            return None, {"exec_error": res.stderr[-300:], "evidence": "none"}
        lines = [ln for ln in res.stdout.strip().splitlines() if ln.strip()]
        return (lines[-1].strip() if lines else None), {"evidence": "none"}


class BottomUpP1Cascade(Pattern):
    """Sample B from Tier 1 and vote. Accept only if the vote margin and closed fraction clear their
    thresholds *and* any mechanical oracle agrees; otherwise escalate once to Tier 3."""
    name = "BottomUpP1Cascade"
    roles = ("proposer", "escalate")
    solo_roles = ("proposer",)

    def __init__(self, *, B: int = 8, margin_tau: float = 0.5, closed_tau: float = 0.75, **assignment):
        super().__init__(**assignment)
        if B < 2:
            raise ValueError("B must be >= 2")
        self.B, self.margin_tau, self.closed_tau = B, margin_tau, closed_tau

    def _execute(self, task, ctx, rec):
        outs = rec.call("propose", self.assignment["proposer"], "bottom_up",
                        f"{task.prompt}\n\nEnd with one line: ANSWER: <answer>",
                        max_tokens=self.assignment.get("max_tokens", 1024), n=self.B, temperature=0.7)
        answers = [extract_answer(c.text) for c in outs]
        closed = [a for a in answers if a is not None]
        closed_frac = len(closed) / self.B
        counts = Counter(" ".join(a.split()).lower() for a in closed).most_common()
        top_n = counts[0][1] if counts else 0
        second_n = counts[1][1] if len(counts) > 1 else 0
        margin = (top_n - second_n) / self.B
        top = next((a for a in closed if " ".join(a.split()).lower() == counts[0][0]), None) if counts else None
        diag = {"B": self.B, "closed_frac": closed_frac, "vote_margin": margin, "escalated": False,
                "evidence": "consensus"}
        accept = top is not None and margin >= self.margin_tau and closed_frac >= self.closed_tau
        if accept and task.reference is not None and task.oracle_kind in ("exact", "numeric", "sympy"):
            # The mechanical check of the vote winner runs locally before we trust it.
            if verify(task, top) is not True:
                accept, diag["vote_failed_oracle"] = False, True
        if accept:
            return top, diag
        diag["escalated"] = True
        summary = ", ".join(f"{a!r}x{n}" for a, n in counts[:3]) or "no closed answers"
        out = rec.call("residual", self.assignment["escalate"], "bottom_up",
                       f"{task.prompt}\n\nA small model's {self.B} samples voted: {summary}. They may be wrong.\n"
                       "End with one line: ANSWER: <answer>",
                       max_tokens=self.assignment.get("escalate_max_tokens", 2048))
        return extract_answer(out[0].text), diag


@dataclass(frozen=True)
class PlanNode:
    node_id: str
    kind: str          # EXTRACT | CHECK | FALSIFY | REPRO | ANSWER
    deps: tuple[str, ...]
    payload: str


class PlanError(ValueError):
    pass


_PLAN_LINE = re.compile(r"^\s*(\w+)\s+(EXTRACT|CHECK|FALSIFY|REPRO|ANSWER)\s*(?:\(([\w,\s]*)\))?\s*:\s*(.*)$")


def parse_plan(text: str) -> list[PlanNode]:
    """Parse `<id> <KIND>(<deps>): payload` lines into a topologically ordered DAG."""
    nodes: dict[str, PlanNode] = {}
    order = []
    for line in (text or "").splitlines():
        m = _PLAN_LINE.match(line)
        if not m:
            continue
        nid, kind, deps, payload = m.group(1), m.group(2), m.group(3), m.group(4).strip()
        if nid in nodes:
            raise PlanError(f"duplicate plan node {nid}")
        dep_t = tuple(d.strip() for d in (deps or "").split(",") if d.strip())
        nodes[nid] = PlanNode(nid, kind, dep_t, payload)
        order.append(nid)
    if not nodes:
        raise PlanError("plan has no nodes")
    for n in nodes.values():
        for d in n.deps:
            if d not in nodes:
                raise PlanError(f"node {n.node_id} depends on unknown {d}")
    out, state = [], {}

    def visit(nid: str) -> None:
        if state.get(nid) == 1:
            raise PlanError(f"cycle at {nid}")
        if state.get(nid) == 2:
            return
        state[nid] = 1
        for d in nodes[nid].deps:
            visit(d)
        state[nid] = 2
        out.append(nodes[nid])

    for nid in order:
        visit(nid)
    return out


class TopDownFrontierOffload(Pattern):
    """Tier 3 writes a short plan; Tier 1 does EXTRACT/REPRO nodes and Tier 0 evaluates CHECK/FALSIFY
    Python expressions (dep results visible as `r`); Tier 3 finalizes in under 250 tokens."""
    name = "TopDownFrontierOffload"
    roles = ("planner", "offload", "finalizer")
    solo_roles = ()  # the frontier planner owns the domain; offload nodes are gated

    def _execute(self, task, ctx, rec):
        plan = rec.call("plan", self.assignment["planner"], "top_down",
                        "PLAN ONLY, under 400 tokens. Emit DAG lines `<id> <KIND>(<deps>): <payload>` with KIND in "
                        "EXTRACT (a sub-question for a small model), CHECK/FALSIFY (a Python expression; dep results "
                        f"are in dict r), REPRO, ANSWER.\n\n{task.prompt}",
                        max_tokens=PLAN_CAP_TOK)[0]
        diag: dict[str, Any] = {"plan_out_tok": plan.out_tok, "evidence": "none"}
        if plan.finish_reason == "length" or plan.out_tok > PLAN_CAP_TOK:
            diag["error"] = "plan exceeded 400-token cap; failing closed"
            return None, diag
        try:
            nodes = parse_plan(plan.text)
        except PlanError as e:
            diag["error"] = f"plan rejected: {e}"
            return None, diag
        results: dict[str, str] = {}
        failed_checks = []
        for n in nodes:
            r = {d: results[d] for d in n.deps}
            if n.kind in ("EXTRACT", "REPRO"):
                ctx_txt = "\n".join(f"[{d}] {v}" for d, v in r.items())
                out = rec.call("offload", self.assignment["offload"], "top_down",
                               f"{ctx_txt}\nAnswer briefly.\nTASK CONTEXT:\n{task.prompt}\nSUBTASK: {n.payload}\n"
                               "End with one line: ANSWER: <answer>",
                               max_tokens=self.assignment.get("offload_max_tokens", 512))[0]
                results[n.node_id] = extract_answer(out.text) or out.text.strip()[:200]
            elif n.kind in ("CHECK", "FALSIFY"):
                code = f"r = {json.dumps(r)}\nprint(repr(({n.payload})))"
                res = rec.exact("verify", code, "top_down")
                results[n.node_id] = res.stdout.strip() if res.ok else f"ERROR: {res.stderr.strip()[-120:]}"
                expect = "True" if n.kind == "CHECK" else "False"
                if results[n.node_id] != expect:
                    failed_checks.append(n.node_id)
            else:  # ANSWER node: a placeholder the finalizer fills
                results[n.node_id] = n.payload
        diag["nodes"] = len(nodes)
        diag["failed_checks"] = failed_checks
        fin = rec.call("finalize", self.assignment["finalizer"], "top_down",
                       "FINALIZE in under 250 tokens using the executed plan.\n"
                       + "\n".join(f"{n.node_id} {n.kind}: {n.payload} => {results[n.node_id]}" for n in nodes)
                       + f"\n\n{task.prompt}\nEnd with one line: ANSWER: <answer>",
                       max_tokens=FINAL_CAP_TOK)[0]
        diag["final_out_tok"] = fin.out_tok
        if fin.finish_reason == "length" or fin.out_tok > FINAL_CAP_TOK:
            diag["error"] = "finalize exceeded 250-token cap; failing closed"
            return None, diag
        return extract_answer(fin.text), diag


# --- RepoLocalizeAndRace ---------------------------------------------------------------------

@dataclass(frozen=True)
class RepoFixture:
    """A small repo under repair. `prop_src` defines `prop(f, x) -> bool`; `gen_src` defines
    `gen(rng) -> x`; `entry` is `module:function` (module path relative to the repo root)."""
    files: Mapping[str, str]
    entry: str
    prop_src: str
    gen_src: str
    fuzz_n: int = 200
    seed: int = 0


_FAULT = re.compile(r"^\s*FAULT:\s*([\w./-]+):(\d+):\s?(.*)$", re.MULTILINE)
_REPRO = re.compile(r"^\s*REPRO:\s*(.+)$", re.MULTILINE)
_SR = re.compile(r"<<<<<<< SEARCH ([\w./-]+)\n(.*?)\n=======\n(.*?)\n>>>>>>> REPLACE", re.DOTALL)


@dataclass(frozen=True)
class FaultPacket:
    citations: tuple[tuple[str, int, str], ...]
    reproducer: str | None
    text: str


def build_fault_packet(fixture: RepoFixture, localizer_text: str) -> tuple[FaultPacket, list[str]]:
    """Keep only citations whose quoted text matches the actual line. Cap the packet at 4K chars."""
    rejected, cites, chunks = [], [], []
    for path, line_s, quoted in _FAULT.findall(localizer_text or ""):
        line = int(line_s)
        src = fixture.files.get(path)
        lines = src.splitlines() if src is not None else []
        if not (1 <= line <= len(lines)) or lines[line - 1].strip() != quoted.strip():
            rejected.append(f"{path}:{line}")
            continue
        cites.append((path, line, lines[line - 1]))
        lo, hi = max(1, line - 2), min(len(lines), line + 2)
        chunks.append(f"--- {path}:{lo}-{hi}\n" + "\n".join(f"{i:>4}| {lines[i - 1]}" for i in range(lo, hi + 1)))
    m = _REPRO.search(localizer_text or "")
    repro = m.group(1).strip() if m else None
    text = "\n".join(chunks) + (f"\nREPRO: {repro}" if repro else "")
    if len(text) > FAULT_PACKET_MAX_CHARS:
        text = text[: FAULT_PACKET_MAX_CHARS - 20] + "\n[...truncated]"
    return FaultPacket(tuple(cites), repro, text), rejected


def apply_patch(files: Mapping[str, str], patch_text: str) -> dict[str, str] | None:
    blocks = _SR.findall(patch_text or "")
    if not blocks:
        return None
    out = dict(files)
    for path, search, replace in blocks:
        if path not in out or out[path].count(search) != 1:
            return None
        out[path] = out[path].replace(search, replace, 1)
    return out


def _runner(files: Mapping[str, str], fx: RepoFixture, body: str) -> str:
    mod, fn = fx.entry.split(":")
    return (
        "import sys, tempfile, os, random, importlib\n"
        f"FILES = {json.dumps(dict(files))}\n"
        "d = tempfile.mkdtemp(prefix='synergy_repo_')\n"
        "for p, s in FILES.items():\n"
        "    fp = os.path.join(d, p); os.makedirs(os.path.dirname(fp), exist_ok=True)\n"
        "    open(fp, 'w').write(s)\n"
        "sys.path.insert(0, d)\n"
        f"f = getattr(importlib.import_module({mod!r}), {fn!r})\n"
        f"{fx.prop_src}\n{fx.gen_src}\n{body}\n"
    )


def run_reproducer(files: Mapping[str, str], fx: RepoFixture, repro: str) -> bool:
    """True iff the property *fails* on the reproducer input (the bug is reproduced)."""
    body = f"x = {repro}\ntry:\n    ok = prop(f, x)\nexcept Exception:\n    ok = False\nsys.exit(0 if not ok else 3)\n"
    return run_python(_runner(files, fx, body)).ok


def diffprobe(files: Mapping[str, str], fx: RepoFixture, repro: str | None) -> tuple[bool, str]:
    """Property fuzzer: the reproducer plus fuzz_n seeded random inputs must all satisfy prop."""
    pre = f"xs = [{repro}]\n" if repro else "xs = []\n"
    body = (pre + f"rng = random.Random({fx.seed})\nxs += [gen(rng) for _ in range({fx.fuzz_n})]\n"
            "for x in xs:\n"
            "    try:\n        ok = prop(f, x)\n    except Exception as e:\n        ok = False\n"
            "    if not ok:\n        print('COUNTEREXAMPLE', repr(x)); sys.exit(4)\n"
            "print('OK', len(xs))\n")
    res = run_python(_runner(files, fx, body))
    return res.ok, (res.stdout.strip() or res.stderr.strip())[-200:]


class RepoLocalizeAndRace(Pattern):
    name = "RepoLocalizeAndRace"
    roles = ("localizer", "racers", "residual")
    solo_roles = ()

    def __init__(self, *, fixture: RepoFixture | None = None, **assignment):
        super().__init__(**assignment)
        self.fixture = fixture

    def run(self, task, ctx, fixture: RepoFixture | None = None):  # type: ignore[override]
        fx = fixture or self.fixture
        if fx is None:
            raise ValueError("RepoLocalizeAndRace needs a RepoFixture")
        self._fx = fx
        return super().run(task, ctx)

    def _patch_prompt(self, task, packet: FaultPacket, extra: str = "") -> str:
        return (f"{task.prompt}\n\nFAULT PACKET (line-verified):\n{packet.text}\n{extra}\n"
                "Reply with search/replace blocks:\n<<<<<<< SEARCH <path>\n<old>\n=======\n<new>\n>>>>>>> REPLACE")

    def _try(self, rec, role, model, direction, task, packet, extra=""):
        out = rec.call(role, model, direction, self._patch_prompt(task, packet, extra),
                       max_tokens=self.assignment.get("patch_max_tokens", 1024))[0]
        patched = apply_patch(self._fx.files, out.text)
        if patched is None:
            rec.mark_last(False)
            return None, out.wall_ms, "patch did not apply"
        ok, msg = diffprobe(patched, self._fx, packet.reproducer)
        rec.mark_last(ok)
        return (patched if ok else None), out.wall_ms, msg

    def _execute(self, task, ctx, rec):
        fx = self._fx
        files_listing = "\n".join(
            f"=== {p}\n" + "\n".join(f"{i + 1:>4}| {ln}" for i, ln in enumerate(s.splitlines()))
            for p, s in sorted(fx.files.items()))
        loc = rec.call("localize", self.assignment["localizer"], "lateral",
                       f"{task.prompt}\n\n{files_listing}\n\nCite faulty lines as `FAULT: <path>:<line>: <exact line>` "
                       "and one failing input as `REPRO: <python literal>`.",
                       max_tokens=self.assignment.get("localize_max_tokens", 512))[0]
        packet, rejected = build_fault_packet(fx, loc.text)
        diag: dict[str, Any] = {"citations": len(packet.citations), "rejected_citations": rejected,
                                "packet_chars": len(packet.text), "residual": False, "evidence": "mechanical"}
        rec.mark_last(bool(packet.citations))
        if packet.reproducer:
            t0 = time.perf_counter()
            reproduced = run_reproducer(fx.files, fx, packet.reproducer)
            rec._add("reproduce", "exact-solver", "lateral", 0, 0, (time.perf_counter() - t0) * 1000.0,
                     reproduced, packet.reproducer)
            diag["reproduced"] = reproduced
            if not reproduced:  # a reproducer that does not fail is not evidence; drop it
                packet = FaultPacket(packet.citations, None, packet.text.rsplit("\nREPRO:", 1)[0])
        winners = []
        attempts = []
        for m in self.assignment["racers"]:
            patched, wall, msg = self._try(rec, "patch", m, "lateral", task, packet)
            attempts.append(f"{m}: {msg}")
            if patched is not None:
                winners.append((wall, m, patched))
        diag["race"] = attempts
        if winners:
            wall, m, patched = min(winners, key=lambda w: (w[0], w[1]))  # fastest verified patch wins
            diag["winner"], diag["verified"] = m, True
        else:
            diag["residual"] = True
            patched, _, msg = self._try(rec, "residual", self.assignment["residual"], "bottom_up", task, packet,
                                        "Tier-2 attempts failed:\n" + "\n".join(attempts))
            diag["winner"] = self.assignment["residual"] if patched else None
            diag["verified"] = patched is not None
            if patched is None:
                return None, diag
        diff = "".join(difflib.unified_diff(
            "".join(fx.files[p] for p in sorted(fx.files)).splitlines(True),
            "".join(patched[p] for p in sorted(patched)).splitlines(True), "a", "b"))
        return diff, diag


class MassiveContextVerify(Pattern):
    """Frontier plan -> K-lane context-conditioned swarm -> mechanical Tier-0 oracle -> witness.

    1. The planner (<=400 out tokens, fail closed) emits the ephemeral context / search template /
       hypothesis / verification-script spec.
    2. voltron-a100-swarm runs up to `fanout_k` trials, one request per lane (the lane id is the only
       varying prompt suffix, so the prefix is shareable), temperature 0, enable_thinking=False
       (graveyard ban_voltron_thinking_on_for_tool_scripts), recorded in each step's meta.
    3. Every trial goes through the task's mechanical oracle. Votes, agreement and LLM judges are
       never evidence; a non-mechanical oracle or K failures abstain (answer None, verified False).
    4. The first verified witness is returned (early_stop_on_verified stops billing further lanes).
       With max_concurrency > 1, lanes run in bounded concurrent waves (e.g. 2x CUDA MPS replicas);
       lanes are recorded in lane order, the first verified lane in a wave is the witness, and a
       verified wave stops later waves. max_concurrency=1 keeps the exact sequential early stop.
       With require_finalizer, a <=250-token frontier finalizer compacts it and is re-verified.
    """
    name = "MassiveContextVerify"
    roles = ("planner", "swarm")
    solo_roles = ()  # frontier planner owns the domain; the swarm is a gated offload worker

    def __init__(self, *, fanout_k: int = 64, early_stop_on_verified: bool = True, enable_thinking: bool = False,
                 cartridge_id: str | None = None, shared_prefix: bool = True, require_finalizer: bool = False,
                 max_concurrency: int = 1, **assignment):
        if require_finalizer:
            self.roles = ("planner", "swarm", "finalizer")
        super().__init__(**assignment)
        if isinstance(fanout_k, bool) or not isinstance(fanout_k, int) or fanout_k < 1:
            raise ValueError("fanout_k must be an integer >= 1")
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or max_concurrency < 1:
            raise ValueError("max_concurrency must be an integer >= 1")
        self.max_concurrency = max_concurrency
        if enable_thinking:
            raise ValueError("enable_thinking must be False for swarm tool/script generation "
                             "(graveyard ban_voltron_thinking_on_for_tool_scripts)")
        self.fanout_k, self.early_stop = fanout_k, early_stop_on_verified
        self.cartridge_id, self.shared_prefix = cartridge_id, bool(shared_prefix)
        self.require_finalizer = require_finalizer

    def preflight(self, task, inventory):
        super().preflight(task, inventory)
        lanes = inventory.get(self.assignment["swarm"]).max_parallel_lanes
        if self.fanout_k > lanes:
            raise ValueError(f"fanout_k {self.fanout_k} exceeds {self.assignment['swarm']} max_parallel_lanes {lanes}")

    def _run_waves(self, task, ctx, rec, diag, meta, prefix, ask, code_task, max_tok):
        model = self.assignment["swarm"]
        profile = ctx.inventory.get(model)
        witness = None
        diag["max_concurrency"] = self.max_concurrency
        diag["waves"] = 0
        diag["wave_wall_ms"] = 0.0  # wave-parallel wall time: sum over waves of the slowest lane
        launched = 0
        while launched < self.fanout_k:
            size = min(self.max_concurrency, self.fanout_k - launched)
            lanes = list(range(launched, launched + size))
            extras = []
            for lane in lanes:
                ex = {**meta, "lane": lane, "wave": diag["waves"], "wave_concurrency": size}
                ep = resolve_endpoint(profile, lane)
                if ep:
                    ex["endpoint"] = ep
                extras.append(ex)

            def one(lane, ex):
                return ctx.client.complete(model, f"{prefix}\nLANE {lane + 1}/{self.fanout_k}: {ask}",
                                           max_tokens=max_tok, n=1, temperature=0.0, extra=ex)

            with ThreadPoolExecutor(max_workers=size) as pool:
                futs = [pool.submit(one, lane, ex) for lane, ex in zip(lanes, extras)]
                results = [f.result() for f in futs]  # lane order; re-raises the first failure
            wave_ms = 0.0
            for lane, ex, outs in zip(lanes, extras, results):
                recd = rec.record("offload", model, "top_down", "", outs, meta=ex)
                wave_ms = max(wave_ms, max(c.wall_ms for c in recd))
                cand = extract_code(recd[0].text) if code_task else extract_answer(recd[0].text)
                ok = verify(task, cand) is True
                rec.mark_last(ok)
                if ok and witness is None:
                    witness, diag["witness_lane"] = cand, lane  # first verified lane in lane order
            launched += size
            diag["waves"] += 1
            diag["trials"] = launched
            diag["wave_wall_ms"] += wave_ms
            if witness is not None and self.early_stop:
                diag["early_stopped"] = launched < self.fanout_k
                break
        return witness

    def _execute(self, task, ctx, rec):
        diag: dict[str, Any] = {"fanout_k": self.fanout_k, "trials": 0, "evidence": "none", "enable_thinking": False,
                                "cartridge_id": self.cartridge_id, "shared_prefix": self.shared_prefix,
                                "early_stopped": False, "verified": False}
        if task.oracle_kind not in MECHANICAL_ORACLES:
            diag["error"] = f"oracle {task.oracle_kind!r} is not mechanical; abstaining (no consensus/judge wins)"
            diag["action"] = "abstain"
            return None, diag
        plan = rec.call("plan", self.assignment["planner"], "top_down",
                        "PLAN ONLY, under 400 tokens. Emit the ephemeral context, a search template, one hypothesis "
                        f"and a verification-script spec for a swarm of small workers.\n\n{task.prompt}",
                        max_tokens=PLAN_CAP_TOK)[0]
        diag["plan_out_tok"] = plan.out_tok
        if plan.finish_reason == "length" or plan.out_tok > PLAN_CAP_TOK:
            diag["error"] = "plan exceeded 400-token cap; failing closed"
            return None, diag
        meta = {"enable_thinking": False, "shared_prefix": self.shared_prefix, "swarm_k": self.fanout_k}
        if self.cartridge_id:
            meta["cartridge_id"] = self.cartridge_id
        prefix = (f"[CARTRIDGE {self.cartridge_id}]\n" if self.cartridge_id else "") + (
            f"CONTEXT/PLAN:\n{plan.text.strip()}\n\nTASK:\n{task.prompt}\n")
        code_task = task.oracle_kind in ("python_exec", "unit_test")
        ask = "reply with one ```python block." if code_task else "attempt independently. End with one line: ANSWER: <answer>"
        witness = None
        max_tok = self.assignment.get("swarm_max_tokens", 768)
        if self.max_concurrency == 1:
            for lane in range(self.fanout_k):
                out = rec.call("offload", self.assignment["swarm"], "top_down",
                               f"{prefix}\nLANE {lane + 1}/{self.fanout_k}: {ask}",
                               max_tokens=max_tok, n=1, temperature=0.0,
                               extra={**meta, "lane": lane})[0]
                cand = extract_code(out.text) if code_task else extract_answer(out.text)
                ok = verify(task, cand) is True  # fail closed: only a mechanical True counts
                rec.mark_last(ok)
                diag["trials"] = lane + 1
                if ok:
                    witness = cand
                    diag["witness_lane"] = lane
                    if self.early_stop:
                        diag["early_stopped"] = lane + 1 < self.fanout_k
                        break
        else:
            witness = self._run_waves(task, ctx, rec, diag, meta, prefix, ask, code_task, max_tok)
        if witness is None:
            diag["error"] = f"all {diag['trials']} trials failed the mechanical oracle; abstaining"
            diag["action"] = "abstain"
            return None, diag
        diag["verified"], diag["evidence"] = True, "mechanical"
        if not self.require_finalizer:
            return witness, diag
        fin = rec.call("finalize", self.assignment["finalizer"], "top_down",
                       "FINALIZE in under 250 tokens. A mechanically verified witness is below; restate it.\n"
                       f"WITNESS: {witness}\n\n{task.prompt}\nEnd with one line: ANSWER: <answer>",
                       max_tokens=FINAL_CAP_TOK)[0]
        diag["final_out_tok"] = fin.out_tok
        if fin.finish_reason == "length" or fin.out_tok > FINAL_CAP_TOK:
            diag["error"], diag["verified"] = "finalize exceeded 250-token cap; failing closed", False
            return None, diag
        final = extract_code(fin.text) if code_task else extract_answer(fin.text)
        diag["verified"] = verify(task, final) is True  # finalizer output is re-checked, never trusted
        return final, diag


PATTERNS = {cls.name: cls for cls in (FrontierSolo, Tier0Spec2Exec, BottomUpP1Cascade,
                                      TopDownFrontierOffload, MassiveContextVerify, RepoLocalizeAndRace)}

DEFAULT_FALLBACK = {"planner": "claude-opus-5-5", "offload": "voltron-1.3-armc-q4", "finalizer": "claude-opus-5-5"}


class SynergyRouter:
    """Run a (pattern, assignment) for a task. A hard domain exclusion reroutes the task to
    TopDownFrontierOffload before any model call is made."""

    def __init__(self, ctx: RunContext, *, fallback_assignment: Mapping[str, str] = DEFAULT_FALLBACK):
        self.ctx = ctx
        self.fallback_assignment = dict(fallback_assignment)

    def build(self, pattern_name: str, assignment: Mapping[str, Any]) -> Pattern:
        try:
            cls = PATTERNS[pattern_name]
        except KeyError:
            raise ValueError(f"unknown pattern {pattern_name}") from None
        return cls(**assignment)

    def run(self, task: SynergyTask, pattern_name: str, assignment: Mapping[str, Any], **kw) -> PatternResult:
        pat = self.build(pattern_name, assignment)
        try:
            pat.preflight(task, self.ctx.inventory)
        except DomainExclusion as e:
            fb = TopDownFrontierOffload(**self.fallback_assignment)
            res = fb.run(task, self.ctx)
            res.diagnostics["rerouted_from"] = pattern_name
            res.diagnostics["exclusion"] = str(e)
            return res
        return pat.run(task, self.ctx, **kw) if kw else pat.run(task, self.ctx)
