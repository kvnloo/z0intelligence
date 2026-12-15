"""Mechanical oracles and the Tier-0 exact executor.

Mechanical oracles return True/False. Non-mechanical oracle kinds (consensus, llm_judge, none)
return None: "unverified", which can never pass the L1-A guard or count as verified.

Code execution runs in a separate `python -I` process with a wall-clock timeout and, on POSIX,
CPU and address-space rlimits. That limits accidents; it is not a security sandbox.
"""
from __future__ import annotations

import math
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass

from .schema import MECHANICAL_ORACLES, SynergyTask

EXEC_TIMEOUT_S = 10.0
_ANS = re.compile(r"^\s*(?:FINAL\s+)?ANSWER\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class ExecResult:
    ok: bool
    stdout: str
    stderr: str
    returncode: int
    timed_out: bool


def _limits() -> None:  # pragma: no cover - runs in the child
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (int(EXEC_TIMEOUT_S) + 1, int(EXEC_TIMEOUT_S) + 1))
    except Exception:
        pass


def run_python(code: str, *, timeout: float = EXEC_TIMEOUT_S, cwd: str | None = None) -> ExecResult:
    with tempfile.TemporaryDirectory(prefix="synergy_exec_") as td:
        path = os.path.join(td, "prog.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(code)
        try:
            p = subprocess.run(
                [sys.executable, "-I", path], capture_output=True, text=True, timeout=timeout,
                cwd=cwd or td, preexec_fn=_limits if os.name == "posix" else None,
                env={"PATH": os.environ.get("PATH", ""), "PYTHONHASHSEED": "0"},
            )
        except subprocess.TimeoutExpired as e:
            return ExecResult(False, (e.stdout or "") if isinstance(e.stdout, str) else "", "timeout", -1, True)
    return ExecResult(p.returncode == 0, p.stdout, p.stderr, p.returncode, False)


def extract_answer(text: str) -> str | None:
    """Last `ANSWER: x` line, else None (unclosed)."""
    hits = _ANS.findall(text or "")
    return hits[-1].strip() if hits else None


def extract_code(text: str) -> str:
    m = re.findall(r"```(?:python|py)?\s*\n(.*?)```", text or "", re.DOTALL)
    return m[-1] if m else (text or "")


def _num(s: str) -> float | None:
    s = s.strip().replace(",", "")
    try:
        if "/" in s:
            a, b = s.split("/", 1)
            return float(a) / float(b)
        return float(s)
    except (ValueError, ZeroDivisionError):
        return None


def _norm(s: str) -> str:
    return " ".join(str(s).strip().strip("$").lower().split())


def sympy_equal(a: str, b: str) -> bool:
    try:
        import sympy  # optional
        return bool(sympy.simplify(sympy.sympify(a) - sympy.sympify(b)) == 0)
    except ImportError:
        na, nb = _num(a), _num(b)
        if na is not None and nb is not None:
            return math.isclose(na, nb, rel_tol=1e-9, abs_tol=1e-12)
        return _norm(a) == _norm(b)
    except Exception:
        return False


def verify(task: SynergyTask, answer: str | None) -> bool | None:
    """Mechanical check of `answer` against task.reference. None means no mechanical oracle."""
    kind = task.oracle_kind
    if kind not in MECHANICAL_ORACLES:
        return None
    if answer is None or task.reference is None:
        return False
    if kind == "exact":
        return _norm(answer) == _norm(task.reference)
    if kind == "numeric":
        a, b = _num(answer), _num(task.reference)
        return a is not None and b is not None and math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-9)
    if kind == "sympy":
        return sympy_equal(answer, task.reference)
    # python_exec / unit_test: answer is code, reference is a test program appended to it.
    res = run_python(extract_code(answer) + "\n\n" + task.reference)
    return res.ok
