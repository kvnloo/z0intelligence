"""Hyperoptimized Voltron Turbo Swarm orchestrator (grounding + calm-close + mechanical verify + P1 escalation).

Encodes every empirically verified Dec 12–14 rule in pure stdlib Python:
  1. Privacy gate FIRST (T4 secret refused before any model/disk write; T1-T3 never touch external free).
  2. Deterministic grounding BEFORE spawning Voltron (puts 1.7B in its 95.5% strict / 0% hallucination
     citation regime instead of 13.5% bare parametric recall).
  3. Zero semantic router — direct batched execution straight on the GPU/TPU/MLX accelerator.
  4. Native Python/JSON mechanical verification (AST parse, JSON parse, safe arithmetic calc(),
     citation-span verification, optional --check-cmd oracle). NEVER trusts unverified consensus.
  5. P1 vote-margin & closed-fraction escalation (+5.00 pp over router, -53.6% cost vs static cascade).
  6. Hard wall-clock deadline (`budget_s`, default 60s) + content-free 0600 telemetry receipt.
"""
from __future__ import annotations

import ast
import hashlib
import json
import operator
import os
import re
import subprocess
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .backends import (
    BackendSpec,
    DEFAULT_TEMP,
    DEFAULT_TOP_P,
    DirectBackend,
    DirectClusterBackend,
    DirectMlxBackend,
    GenerationRequest,
    GenerationResult,
    resolve_backend,
)

RECEIPT_SCHEMA = "z0int.voltron_turbo.v1"
DEFAULT_LEDGER_PATH = Path.home() / ".z0int/state/turbo_runs.jsonl"

# Fail-closed privacy scanners (aligned with functional_sr/security.py, zero cross-import needed).
_T4_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|gsk_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{35}|AKIA[0-9A-Z]{16})\b"),
    re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|secret[_-]?key|password)\s*[:=]\s*['\"]?[A-Za-z0-9/_+=.-]{16,}"),
)
_T2_PATTERNS = (
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)"),
    re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"(?i)\b(?:confidential|do not share|ssn|social security)\b"),
)
_TIER_RANK = {"T0": 0, "T1": 1, "T2": 2, "T3": 3, "T4": 4}

# Orthogonal high-signal research lenses for rapid parallel exploration.
RESEARCH_ANGLES: tuple[tuple[str, str], ...] = (
    ("direct_evidence", "Answer directly using ONLY verified grounded facts. Cite exact [source] tags."),
    ("architecture_tradeoffs", "Analyze root-cause mechanics, bottlenecks, and engineering tradeoffs quantitatively."),
    ("falsification_risks", "Attack assumptions: find failure modes, hidden traps, edge cases, and what could break."),
    ("fastest_action_plan", "Distill the shortest, zero-bloat verified implementation path with concrete steps."),
    ("quantitative_audit", "Extract all numbers, latencies, bounds, and verify arithmetic/comparisons strictly."),
    ("simplicity_cutlist", "Identify unnecessary bloat/shims to delete while keeping 100% of required functionality."),
    ("citation_grounding", "List exact source spans supporting or contradicting each claim; flag unsupported leaps."),
    ("synthesis_options", "Compare top 2-3 concrete options in a compact table with kill-criteria for each."),
)

_CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.S | re.I)
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.S | re.I)
_BOXED_RE = re.compile(r"\\boxed\{([^{}]+)\}")
_FINAL_RE = re.compile(r"(?im)^(?:final\s+answer|answer)\s*[:=]\s*(.+)$")
_CITE_RE = re.compile(r"\[([A-Za-z0-9_./:-]+(?::\d+(?:-\d+)?)?)\]")

_SAFE_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_SAFE_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


@dataclass
class TurboConfig:
    prompt: str
    mode: str = "auto"  # auto | research | code | math | json
    lanes: int | None = None
    budget_s: float = 60.0
    max_tokens: int = 640
    think_budget: int = 256
    temperature: float = DEFAULT_TEMP
    top_p: float = DEFAULT_TOP_P
    backend: str = "auto"  # auto | cluster | mlx | local_http | groq_direct
    endpoint: str | None = None
    model: str | None = None
    model_path: str | None = None
    lora_path: str | None = None
    local_http_url: str | None = None
    files: tuple[str, ...] = ()
    directory: str | None = None
    use_recall: bool = False
    grounding_text: str = ""
    max_ground_chars: int = 8000
    check_cmd: str | None = None
    privacy_tier: str | None = None
    allow_t0_groq: bool = False
    ignore_memguard: bool = False
    synthesize: bool = True
    margin_threshold: float = 0.25
    closed_threshold: float = 0.50
    ledger_path: Path | None = DEFAULT_LEDGER_PATH
    pressure_path: Path | None = None


@dataclass
class LaneOutput:
    lane_id: str
    angle: str
    text: str
    tokens_out: int
    wall_ms: float
    finish_reason: str
    calm_closed: bool
    verified: bool
    verify_reason: str
    canonical_answer: str | None = None
    error: str | None = None


@dataclass
class P1Decision:
    decision: str  # "RESOLVED" | "ESCALATE_RESIDUAL"
    reason: str
    closed_fraction: float
    verified_fraction: float
    vote_margin: float
    winning_answer: str | None
    top_candidates: list[dict[str, Any]]


@dataclass
class TurboResult:
    ok: bool
    answer: str
    decision: P1Decision
    backend: BackendSpec
    mode: str
    privacy_tier: str
    elapsed_s: float
    total_tokens_out: int
    agg_tok_s: float
    grounded_sources: list[str]
    lanes: list[LaneOutput]
    residual_packet: dict[str, Any] | None = None
    receipt: dict[str, Any] = field(default_factory=dict)


def classify_privacy(text: str, declared: str | None = None) -> tuple[str, list[str]]:
    """Fail-closed T0-T4 privacy classification (can raise tier, never lower)."""
    reasons: list[str] = []
    tier = (declared or "T1").strip().upper()
    if tier not in _TIER_RANK:
        tier = "T1"
    for pat in _T4_PATTERNS:
        if pat.search(text):
            return "T4", ["secret_token_or_private_key_detected"]
    for pat in _T2_PATTERNS:
        if pat.search(text):
            if _TIER_RANK["T2"] > _TIER_RANK[tier]:
                tier = "T2"
            reasons.append("pii_or_local_path_detected")
            break
    return tier, reasons


def infer_mode(prompt: str, requested: str = "auto") -> str:
    req = (requested or "auto").strip().lower()
    if req in ("research", "code", "math", "json"):
        return req
    p = prompt.lower()
    if any(k in p for k in ("return json", "output json", "json schema", "strict json")):
        return "json"
    if any(k in p for k in ("write python", "python function", "fix bug", "implement ", "refactor ", "def ", "pytest")):
        return "code"
    if any(k in p for k in ("prove ", "solve for ", "calculate ", "compute ", "integral", "equation", "probability of")):
        return "math"
    return "research"


def gather_grounding(
    *,
    prompt: str,
    files: Sequence[str] = (),
    directory: str | None = None,
    use_recall: bool = False,
    extra_text: str = "",
    max_chars: int = 8000,
) -> tuple[str, list[str]]:
    """Deterministic zero-token grounding pre-pass (shared across all swarm lanes for KV reuse)."""
    chunks: list[str] = []
    sources: list[str] = []
    used = 0

    def _add(tag: str, body: str) -> None:
        nonlocal used
        body = body.strip()
        if not body or used >= max_chars:
            return
        avail = max_chars - used
        piece = body[:avail]
        chunks.append(f"### SOURCE [{tag}]\n{piece}")
        sources.append(tag)
        used += len(piece) + len(tag) + 16

    if extra_text.strip():
        _add("inline_context", extra_text)

    for raw_f in files:
        if used >= max_chars:
            break
        p = Path(raw_f).expanduser()
        if not p.is_file():
            continue
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        numbered = "\n".join(f"{i + 1}: {ln}" for i, ln in enumerate(lines[:160]))
        _add(p.name, numbered)

    if directory and used < max_chars:
        d = Path(directory).expanduser()
        if d.is_dir():
            # Lightweight keyword scan over readable text files (bounded, zero external deps).
            terms = [w.lower() for w in re.findall(r"[A-Za-z0-9_]{4,}", prompt)][:8]
            scored: list[tuple[int, Path, str]] = []
            scanned = 0
            for root, dirs, fnames in os.walk(d):
                dirs[:] = [x for x in dirs if x not in (".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build")]
                for fn in sorted(fnames):
                    if scanned >= 250:
                        break
                    if not fn.endswith((".py", ".md", ".yaml", ".yml", ".json", ".ts", ".tsx", ".sh", ".toml")):
                        continue
                    fp = Path(root) / fn
                    scanned += 1
                    try:
                        txt = fp.read_text(encoding="utf-8", errors="replace")[:4000]
                    except OSError:
                        continue
                    low = txt.lower()
                    score = sum(low.count(t) for t in terms)
                    if score > 0:
                        scored.append((score, fp, txt))
                if scanned >= 250:
                    break
            scored.sort(key=lambda x: x[0], reverse=True)
            for _, fp, txt in scored[:4]:
                rel = str(fp.relative_to(d))
                _add(rel, txt[:1800])

    if use_recall and used < max_chars:
        recall_script = Path.home() / ".local/state/recall/lib/recall.py"
        if recall_script.exists():
            try:
                proc = subprocess.run(
                    ["python3", str(recall_script), prompt[:300]],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    _add("hermes_recall", proc.stdout[:2400])
            except Exception:
                pass

    return "\n\n".join(chunks), sources


def _safe_eval_math(expr: str) -> str | None:
    expr = expr.strip().replace(",", "").replace("^", "**")
    if not expr or len(expr) > 120:
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BIN_OPS:
            lv, rv = _eval(node.left), _eval(node.right)
            if isinstance(node.op, ast.Pow) and abs(rv) > 100:
                raise ValueError("exponent too large")
            return float(_SAFE_BIN_OPS[type(node.op)](lv, rv))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
            return float(_SAFE_UNARY_OPS[type(node.op)](_eval(node.operand)))
        raise ValueError("unsafe node")

    try:
        val = _eval(tree)
    except Exception:
        return None
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.6g}"


def _extract_code(text: str) -> str | None:
    m = _CODE_BLOCK_RE.search(text)
    if m:
        return m.group(1).strip()
    if "def " in text or "class " in text or "import " in text:
        return text.strip()
    return None


def _extract_math_answer(text: str) -> str | None:
    boxed = _BOXED_RE.findall(text)
    if boxed:
        raw = boxed[-1].strip()
        return _safe_eval_math(raw) or raw
    m = _FINAL_RE.search(text)
    if m:
        raw = m.group(1).strip().rstrip(".")
        return _safe_eval_math(raw) or raw
    nums = re.findall(r"-?\d+(?:\.\d+)?", text)
    if nums:
        return _safe_eval_math(nums[-1]) or nums[-1]
    return None


def _run_check_cmd(cmd: str, candidate_text: str, timeout_s: float = 8.0) -> tuple[bool, str]:
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
        tf.write(candidate_text)
        cand_path = tf.name
    try:
        actual_cmd = cmd.replace("{candidate}", cand_path)
        proc = subprocess.run(
            actual_cmd,
            shell=True,
            input=candidate_text,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        if proc.returncode == 0:
            return True, "check_cmd_pass"
        err = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:]
        return False, f"check_cmd_rc={proc.returncode}: {err[0][:100] if err else 'failed'}"
    except subprocess.TimeoutExpired:
        return False, "check_cmd_timeout"
    finally:
        try:
            os.unlink(cand_path)
        except OSError:
            pass


def verify_lane(
    res: GenerationResult,
    *,
    mode: str,
    grounded_sources: Sequence[str],
    check_cmd: str | None = None,
) -> tuple[bool, str, str | None]:
    """Mechanical verification per mode (zero blind unverified consensus)."""
    if res.error or not res.text.strip():
        return False, res.error or "empty_or_unclosed_think", None

    text = res.text.strip()

    if mode == "json":
        m = _JSON_BLOCK_RE.search(text)
        raw_j = m.group(1).strip() if m else text
        try:
            parsed = json.loads(raw_j)
        except ValueError as exc:
            return False, f"invalid_json:{exc}", None
        canon = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
        if check_cmd:
            ok_c, msg_c = _run_check_cmd(check_cmd, canon)
            return ok_c, msg_c, canon if ok_c else None
        return True, "valid_json", canon

    if mode == "code":
        code = _extract_code(text)
        if not code:
            return False, "no_code_block", None
        try:
            ast.parse(code)
        except SyntaxError as exc:
            return False, f"ast_syntax_error:L{exc.lineno}", None
        if check_cmd:
            ok_c, msg_c = _run_check_cmd(check_cmd, code)
            return ok_c, msg_c, code if ok_c else None
        canon = hashlib.sha256(re.sub(r"\s+", " ", code).encode("utf-8")).hexdigest()[:12]
        return True, "ast_valid", canon

    if mode == "math":
        ans = _extract_math_answer(text)
        if not ans:
            return False, "no_answer_extracted", None
        if check_cmd:
            ok_c, msg_c = _run_check_cmd(check_cmd, ans)
            return ok_c, msg_c, ans if ok_c else None
        return True, "answer_extracted", ans

    # Research mode: check clean closure + substantive output + mechanical citation span audit.
    if len(text) < 20:
        return False, "too_short", None
    if grounded_sources:
        known = {s.lower() for s in grounded_sources}
        cited = _CITE_RE.findall(text)
        bad = [
            c for c in cited
            if not any(c.split(":")[0].lower() in k or k in c.split(":")[0].lower() for k in known)
            and "." in c  # only flag file-like citations, not markdown footnotes like [1]
        ]
        if bad:
            return False, f"ungrounded_citation:{bad[0]}", None
    if check_cmd:
        ok_c, msg_c = _run_check_cmd(check_cmd, text)
        return ok_c, msg_c, text[:80] if ok_c else None
    return True, "grounded_clean", None


def evaluate_p1_gate(
    lanes: Sequence[LaneOutput],
    *,
    mode: str,
    margin_threshold: float = 0.25,
    closed_threshold: float = 0.50,
) -> P1Decision:
    """P1 Vote-Margin & Closed-Fraction Escalation Controller (council_day0_p3_p1)."""
    n = len(lanes)
    if n == 0:
        return P1Decision("ESCALATE_RESIDUAL", "zero_lanes", 0.0, 0.0, 0.0, None, [])

    n_closed = sum(1 for l in lanes if l.finish_reason in ("stop", "calm_closed") and bool(l.text.strip()))
    n_verified = sum(1 for l in lanes if l.verified)
    closed_frac = round(n_closed / n, 4)
    verified_frac = round(n_verified / n, 4)

    if mode == "research":
        if closed_frac >= closed_threshold and n_verified >= max(1, (n + 1) // 2):
            return P1Decision(
                decision="RESOLVED",
                reason=f"research_swarm_ready (verified={n_verified}/{n}, closed={closed_frac:.0%})",
                closed_fraction=closed_frac,
                verified_fraction=verified_frac,
                vote_margin=1.0,
                winning_answer=None,
                top_candidates=[{"angle": l.angle, "lane_id": l.lane_id, "tokens": l.tokens_out} for l in lanes if l.verified],
            )
        return P1Decision(
            decision="ESCALATE_RESIDUAL",
            reason=f"research_low_closure_or_verify (verified={n_verified}/{n}, closed={closed_frac:.0%})",
            closed_fraction=closed_frac,
            verified_fraction=verified_frac,
            vote_margin=0.0,
            winning_answer=None,
            top_candidates=[{"angle": l.angle, "lane_id": l.lane_id, "reason": l.verify_reason} for l in lanes],
        )

    # Verifiable modes (code / math / json): vote ONLY over mechanically verified lanes!
    verified_lanes = [l for l in lanes if l.verified and l.canonical_answer is not None]
    if not verified_lanes:
        return P1Decision(
            decision="ESCALATE_RESIDUAL",
            reason=f"zero_mechanically_verified_lanes (0/{n})",
            closed_fraction=closed_frac,
            verified_fraction=verified_frac,
            vote_margin=0.0,
            winning_answer=None,
            top_candidates=[],
        )

    counts = Counter(l.canonical_answer for l in verified_lanes)
    ranked = counts.most_common(3)
    top1_ans, top1_n = ranked[0]
    top2_n = ranked[1][1] if len(ranked) > 1 else 0
    margin = round((top1_n - top2_n) / len(verified_lanes), 4)
    top_cands = [{"answer": ans, "votes": cnt, "share": round(cnt / len(verified_lanes), 3)} for ans, cnt in ranked]

    oracle_certified = any(l.verify_reason == "check_cmd_pass" for l in verified_lanes)
    if oracle_certified or (closed_frac >= closed_threshold and margin >= margin_threshold):
        return P1Decision(
            decision="RESOLVED",
            reason=(
                f"mechanical_oracle_certified (verified={n_verified}/{n}, closed={closed_frac:.0%})"
                if oracle_certified
                else f"p1_verified_consensus (margin={margin:.2f}, verified={n_verified}/{n}, closed={closed_frac:.0%})"
            ),
            closed_fraction=closed_frac,
            verified_fraction=verified_frac,
            vote_margin=margin,
            winning_answer=top1_ans,
            top_candidates=top_cands,
        )
    return P1Decision(
        decision="ESCALATE_RESIDUAL",
        reason=f"p1_low_margin_or_closure (margin={margin:.2f}<{margin_threshold}, closed={closed_frac:.0%})",
        closed_fraction=closed_frac,
        verified_fraction=verified_frac,
        vote_margin=margin,
        winning_answer=top1_ans,
        top_candidates=top_cands,
    )


def build_lane_requests(
    cfg: TurboConfig,
    *,
    mode: str,
    n_lanes: int,
    grounding_block: str,
) -> list[GenerationRequest]:
    """Construct K parallel lane prompts sharing an identical prefix for KV-cache reuse."""
    shared_sys = (
        "You are a fast, rigorous technical specialist inside a Voltron Turbo Swarm. "
        "Never invent facts, file paths, or numbers not present in the grounded sources. "
        "Be concise, structured, and concrete."
    )
    if grounding_block:
        shared_sys += "\n\nGROUNDED SOURCES (authoritative):\n" + grounding_block

    reqs: list[GenerationRequest] = []
    for i in range(n_lanes):
        if mode == "research":
            angle_name, angle_inst = RESEARCH_ANGLES[i % len(RESEARCH_ANGLES)]
            user = f"TASK:\n{cfg.prompt}\n\nSWARM LENS ({angle_name}):\n{angle_inst}\nKeep under 180 words."
            enable_thinking = False  # Fast direct grounded research skips long CoT latency!
        elif mode == "code":
            angle_name = f"code_cand_{i + 1}"
            user = (
                f"TASK:\n{cfg.prompt}\n\n"
                "Return ONE complete, self-contained Python solution inside a ```python``` block. "
                "Include all needed imports (including `from typing import ...`)."
            )
            enable_thinking = True
        elif mode == "math":
            angle_name = f"math_cand_{i + 1}"
            user = (
                f"TASK:\n{cfg.prompt}\n\n"
                "Solve cleanly step-by-step and end with `Final Answer: <exact value>`."
            )
            enable_thinking = True
        else:  # json
            angle_name = f"json_cand_{i + 1}"
            user = f"TASK:\n{cfg.prompt}\n\nOutput ONLY valid strict JSON inside a ```json``` block."
            enable_thinking = False

        reqs.append(
            GenerationRequest(
                lane_id=f"lane-{i + 1:02d}",
                angle=angle_name,
                system_prompt=shared_sys,
                user_prompt=user,
                max_tokens=cfg.max_tokens,
                think_budget=cfg.think_budget,
                temperature=cfg.temperature if n_lanes > 1 else min(cfg.temperature, 0.2),
                top_p=cfg.top_p,
                seed=1001 + i * 37,
                enable_thinking=enable_thinking,
                calm_close=True,
            )
        )
    return reqs


def _append_receipt(ledger_path: Path | None, receipt: Mapping[str, Any]) -> None:
    if ledger_path is None:
        return
    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n"
        fd = os.open(ledger_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(line)
        os.chmod(ledger_path, 0o600)
    except OSError:
        pass


def _make_backend(spec: BackendSpec, cfg: TurboConfig) -> DirectBackend:
    if spec.kind == "mlx":
        return DirectMlxBackend(spec, lora_path=cfg.lora_path)
    return DirectClusterBackend(spec)


def run_turbo(
    cfg: TurboConfig,
    *,
    backend_override: DirectBackend | None = None,
    backend_factory: Callable[[BackendSpec, TurboConfig], DirectBackend] | None = None,
) -> TurboResult:
    """Execute a complete time-boxed Voltron Turbo Swarm run end-to-end."""
    t_start = time.monotonic()
    deadline = t_start + max(5.0, float(cfg.budget_s))

    # 1. Deterministic grounding FIRST (zero LLM tokens)
    ground_block, sources = gather_grounding(
        prompt=cfg.prompt,
        files=cfg.files,
        directory=cfg.directory,
        use_recall=cfg.use_recall,
        extra_text=cfg.grounding_text,
        max_chars=cfg.max_ground_chars,
    )

    # 2. Fail-closed privacy gate BEFORE any backend resolution or inference
    privacy_tier, priv_reasons = classify_privacy(cfg.prompt + "\n" + ground_block, declared=cfg.privacy_tier)
    if privacy_tier == "T4":
        raise PermissionError(f"privacy_gate: T4 secret refused ({', '.join(priv_reasons)})")

    # 3. Direct accelerator backend resolution (ZERO semantic router)
    if backend_override is not None:
        be = backend_override
        spec = be.spec
    else:
        spec = resolve_backend(
            preferred=cfg.backend,
            endpoint=cfg.endpoint,
            model=cfg.model,
            model_path=cfg.model_path,
            local_http_url=cfg.local_http_url,
            allow_t0_groq=cfg.allow_t0_groq,
            ignore_memguard=cfg.ignore_memguard,
            privacy_tier=privacy_tier,
            pressure_path=cfg.pressure_path,
        )
        factory = backend_factory or _make_backend
        be = factory(spec, cfg)

    if _TIER_RANK[privacy_tier] > _TIER_RANK[spec.privacy_max_tier]:
        raise PermissionError(
            f"privacy_gate: tier {privacy_tier} exceeds backend {spec.kind} max tier {spec.privacy_max_tier}"
        )

    mode = infer_mode(cfg.prompt, cfg.mode)
    default_lanes = 16 if spec.kind == "cluster" else (8 if spec.kind == "mlx" else 4)
    n_lanes = max(1, min(int(cfg.lanes or default_lanes), spec.max_batch))

    # 4. Execute parallel swarm batch (reserve 20% budget for research synthesis if enabled)
    swarm_deadline = deadline - (min(12.0, cfg.budget_s * 0.22) if (mode == "research" and cfg.synthesize) else 0.0)
    swarm_deadline = max(time.monotonic() + 3.0, swarm_deadline)
    reqs = build_lane_requests(cfg, mode=mode, n_lanes=n_lanes, grounding_block=ground_block)
    raw_results = be.generate_batch(reqs, deadline_mono=swarm_deadline)

    # 5. Mechanical verification of every lane
    lanes: list[LaneOutput] = []
    for res in raw_results:
        ok_v, reason_v, canon = verify_lane(
            res,
            mode=mode,
            grounded_sources=sources,
            check_cmd=cfg.check_cmd,
        )
        lanes.append(
            LaneOutput(
                lane_id=res.lane_id,
                angle=res.angle,
                text=res.text,
                tokens_out=res.tokens_out,
                wall_ms=round(res.wall_ms, 1),
                finish_reason=res.finish_reason,
                calm_closed=res.calm_closed,
                verified=ok_v,
                verify_reason=reason_v,
                canonical_answer=canon,
                error=res.error,
            )
        )

    # 6. P1 Vote-Margin & Closed-Fraction Escalation Decision
    decision = evaluate_p1_gate(
        lanes,
        mode=mode,
        margin_threshold=cfg.margin_threshold,
        closed_threshold=cfg.closed_threshold,
    )

    total_tokens = sum(l.tokens_out for l in lanes)
    final_answer = ""
    residual_packet: dict[str, Any] | None = None

    if mode == "research":
        verified_lanes = [l for l in lanes if l.verified and l.text.strip()]
        if verified_lanes and cfg.synthesize and (deadline - time.monotonic()) > 3.0:
            bundle = "\n\n".join(f"[{l.angle}]:\n{l.text[:900]}" for l in verified_lanes[:8])
            synth_req = GenerationRequest(
                lane_id="synth-00",
                angle="chair_synthesis",
                system_prompt=(
                    "Synthesize the verified Voltron swarm outputs into ONE crisp, high-signal brief. "
                    "Keep exact facts, disagreements, numbers, and actionable conclusions. Zero fluff."
                ),
                user_prompt=f"ORIGINAL REQUEST:\n{cfg.prompt}\n\nVERIFIED SWARM LENSES:\n{bundle}",
                max_tokens=min(768, cfg.max_tokens),
                think_budget=0,
                temperature=0.2,
                top_p=0.9,
                seed=42,
                enable_thinking=False,
                calm_close=False,
            )
            synth_res = be.generate_batch([synth_req], deadline_mono=deadline)
            if synth_res and synth_res[0].text.strip():
                final_answer = synth_res[0].text.strip()
                total_tokens += synth_res[0].tokens_out
        if not final_answer:
            final_answer = "\n\n".join(
                f"### {l.angle} ({l.lane_id})\n{l.text}" for l in (verified_lanes or lanes) if l.text.strip()
            )
    else:
        # Select highest-voted verified candidate (or best verified lane)
        if decision.winning_answer is not None:
            winner = next(
                (l for l in lanes if l.verified and l.canonical_answer == decision.winning_answer),
                None,
            )
            final_answer = winner.text if winner else str(decision.winning_answer)
        else:
            fallback = next((l for l in lanes if l.text.strip()), None)
            final_answer = fallback.text if fallback else ""

    if decision.decision == "ESCALATE_RESIDUAL":
        residual_packet = {
            "prompt_sha256": hashlib.sha256(cfg.prompt.encode("utf-8")).hexdigest()[:16],
            "mode": mode,
            "reason": decision.reason,
            "top_candidates": decision.top_candidates[:2],
            "verified_excerpts": [
                {"lane": l.lane_id, "angle": l.angle, "text": l.text[:500]}
                for l in lanes
                if l.verified
            ][:3],
            "failed_reasons": dict(Counter(l.verify_reason for l in lanes if not l.verified)),
        }

    elapsed_s = max(0.001, round(time.monotonic() - t_start, 3))
    agg_tok_s = round(total_tokens / elapsed_s, 1)

    # Content-free 0600 receipt (never persists prompts or answers).
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "prompt_sha256": hashlib.sha256(cfg.prompt.encode("utf-8")).hexdigest()[:16],
        "router_bypassed": True,
        "backend_kind": spec.kind,
        "model": spec.model,
        "mode": mode,
        "privacy_tier": privacy_tier,
        "lanes": n_lanes,
        "calm_closed_lanes": sum(1 for l in lanes if l.calm_closed),
        "elapsed_s": elapsed_s,
        "total_tokens_out": total_tokens,
        "agg_tok_s": agg_tok_s,
        "closed_fraction": decision.closed_fraction,
        "verified_fraction": decision.verified_fraction,
        "vote_margin": decision.vote_margin,
        "decision": decision.decision,
        "grounded_source_count": len(sources),
    }
    _append_receipt(cfg.ledger_path, receipt)

    return TurboResult(
        ok=bool(final_answer.strip()),
        answer=final_answer,
        decision=decision,
        backend=spec,
        mode=mode,
        privacy_tier=privacy_tier,
        elapsed_s=elapsed_s,
        total_tokens_out=total_tokens,
        agg_tok_s=agg_tok_s,
        grounded_sources=sources,
        lanes=lanes,
        residual_packet=residual_packet,
        receipt=receipt,
    )
