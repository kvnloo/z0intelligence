"""Frozen record types and the append-only SynergyLedger (SQLite WAL + JSONL export).

Stdlib only. Every record validates fail-closed on construction; the ledger refuses
UPDATE and DELETE at the SQL level via triggers so receipts can only accumulate.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

TIERS = (0, 1, 1.5, 2, 3)  # 1.5 = A100 swarm burst (voltron-a100-swarm)
PACKING_MODES = ("single", "shared_trunk", "shared_trunk_multilora", "2x_mps_apc_multilora", "4x_mps_apc")
SLM_TIERS = (1, 1.5, 2)
ROLES = (
    "spec", "solve", "propose", "vote", "plan", "offload", "finalize",
    "localize", "reproduce", "patch", "fuzz", "residual", "verify", "solo",
)
DIRECTIONS = ("bottom_up", "top_down", "lateral", "solo")
ORACLE_KINDS = (
    "exact", "numeric", "sympy", "unit_test", "python_exec",  # mechanical
    "consensus", "llm_judge", "none",                           # non-mechanical
)
MECHANICAL_ORACLES = frozenset({"exact", "numeric", "sympy", "unit_test", "python_exec"})
DIFFICULTIES = ("easy", "medium", "hard", "frontier")


class SchemaError(ValueError):
    """Raised when a record fails validation (fail closed)."""


def _req_str(v: Any, name: str) -> str:
    if not isinstance(v, str) or not v.strip():
        raise SchemaError(f"{name} must be a non-empty string")
    return v


def _req_num(v: Any, name: str, *, lo: float | None = 0.0) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
        raise SchemaError(f"{name} must be a finite number")
    if lo is not None and float(v) < lo:
        raise SchemaError(f"{name} must be >= {lo}, got {v}")
    return float(v)


def _req_int(v: Any, name: str, *, lo: int = 0) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < lo:
        raise SchemaError(f"{name} must be an integer >= {lo}")
    return v


def _req_in(v: Any, allowed: Sequence, name: str) -> Any:
    if v not in allowed:
        raise SchemaError(f"{name} must be one of {tuple(allowed)}, got {v!r}")
    return v


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ModelProfile:
    model_id: str
    tier: int | float
    backend_url: str
    vram_gb: float
    usd_per_1m_in: float
    usd_per_1m_out: float
    tok_s: float
    strong_domains: tuple[str, ...] = ()
    excluded_domains: tuple[str, ...] = ()
    requires_oracle: bool = False
    pricing_is_estimate: bool = False
    # Swarm-packing metadata (Tier 1.5). Defaults leave every existing profile unchanged.
    max_parallel_lanes: int = 1
    packing_mode: str = "single"
    usd_per_gpu_hour: float = 0.0   # planning default until the live A100 packing microbench receipt
    supports_multilora: bool = False
    supports_prefix_sharing: bool = False
    # Optional replica endpoints (e.g. 2x CUDA MPS). Empty => only `backend_url` is used.
    endpoints: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _req_str(self.model_id, "model_id")
        _req_in(self.tier, TIERS, "tier")
        _req_str(self.backend_url, "backend_url")
        _req_num(self.vram_gb, "vram_gb")
        _req_num(self.usd_per_1m_in, "usd_per_1m_in")
        _req_num(self.usd_per_1m_out, "usd_per_1m_out")
        _req_num(self.tok_s, "tok_s")
        _req_int(self.max_parallel_lanes, "max_parallel_lanes", lo=1)
        _req_in(self.packing_mode, PACKING_MODES, "packing_mode")
        _req_num(self.usd_per_gpu_hour, "usd_per_gpu_hour")
        for name in ("supports_multilora", "supports_prefix_sharing"):
            if not isinstance(getattr(self, name), bool):
                raise SchemaError(f"{name} must be bool")
        for name in ("strong_domains", "excluded_domains"):
            val = getattr(self, name)
            if not isinstance(val, tuple) or not all(isinstance(d, str) and d for d in val):
                raise SchemaError(f"{name} must be a tuple of non-empty strings")
        if not isinstance(self.endpoints, tuple) or not all(isinstance(e, str) and e for e in self.endpoints):
            raise SchemaError("endpoints must be a tuple of non-empty strings")
        if set(self.strong_domains) & set(self.excluded_domains):
            raise SchemaError(f"{self.model_id}: a domain cannot be both strong and excluded")

    def cost(self, in_tok: int, out_tok: int) -> float:
        return (in_tok * self.usd_per_1m_in + out_tok * self.usd_per_1m_out) / 1_000_000.0

    def gpu_cost(self, wall_ms: float) -> float:
        """Per-lane share of rented GPU time (planning estimate; 0 for token-priced models)."""
        return self.usd_per_gpu_hour * (wall_ms / 3_600_000.0) / self.max_parallel_lanes

    @property
    def is_local(self) -> bool:
        u = self.backend_url
        return u.startswith(("local://", "http://127.0.0.1", "http://localhost", "hf://"))

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "ModelProfile":
        try:
            return cls(
                model_id=d["model_id"], tier=d["tier"], backend_url=d["backend_url"],
                vram_gb=d.get("vram_gb", 0.0), usd_per_1m_in=d.get("usd_per_1m_in", 0.0),
                usd_per_1m_out=d.get("usd_per_1m_out", 0.0), tok_s=d.get("tok_s", 0.0),
                strong_domains=tuple(d.get("strong_domains", ())),
                excluded_domains=tuple(d.get("excluded_domains", ())),
                requires_oracle=bool(d.get("requires_oracle", False)),
                pricing_is_estimate=bool(d.get("pricing_is_estimate", False)),
                max_parallel_lanes=d.get("max_parallel_lanes", 1),
                packing_mode=d.get("packing_mode", "single"),
                usd_per_gpu_hour=d.get("usd_per_gpu_hour", 0.0),
                supports_multilora=d.get("supports_multilora", False),
                supports_prefix_sharing=d.get("supports_prefix_sharing", False),
                endpoints=tuple(d.get("endpoints", ())),
            )
        except KeyError as e:
            raise SchemaError(f"model profile missing field {e}") from None


@dataclass(frozen=True)
class SynergyTask:
    task_id: str
    benchmark: str
    domain: str
    difficulty: str
    oracle_kind: str
    prompt: str
    context_chars: int = 0
    reference: str | None = None  # ground truth for mechanical oracles (never shown to models)

    def __post_init__(self) -> None:
        _req_str(self.task_id, "task_id")
        _req_str(self.benchmark, "benchmark")
        _req_str(self.domain, "domain")
        _req_in(self.difficulty, DIFFICULTIES, "difficulty")
        _req_in(self.oracle_kind, ORACLE_KINDS, "oracle_kind")
        if not isinstance(self.prompt, str):
            raise SchemaError("prompt must be a string")
        _req_int(self.context_chars, "context_chars")

    @property
    def cell(self) -> tuple[str, str, str]:
        return (self.domain, self.difficulty, self.oracle_kind)


@dataclass(frozen=True)
class OrchestrationStep:
    step_idx: int
    role: str
    model_id: str
    tier: int | float
    direction: str
    in_tok: int
    out_tok: int
    wall_ms: float
    usd_cost: float
    verified_ok: bool | None
    artifact_sha: str
    meta: str = ""  # compact JSON provenance (e.g. enable_thinking, cartridge_id); not hashed into totals

    def __post_init__(self) -> None:
        _req_int(self.step_idx, "step_idx")
        _req_in(self.role, ROLES, "role")
        _req_str(self.model_id, "model_id")
        _req_in(self.tier, TIERS, "tier")
        _req_in(self.direction, DIRECTIONS, "direction")
        _req_int(self.in_tok, "in_tok")
        _req_int(self.out_tok, "out_tok")
        _req_num(self.wall_ms, "wall_ms")
        _req_num(self.usd_cost, "usd_cost")
        if self.verified_ok not in (True, False, None):
            raise SchemaError("verified_ok must be bool or None")
        _req_str(self.artifact_sha, "artifact_sha")
        if not isinstance(self.meta, str):
            raise SchemaError("meta must be a string")

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "OrchestrationStep":
        try:
            return cls(meta=d.get("meta", ""), **{k: d[k] for k in (
                "step_idx", "role", "model_id", "tier", "direction", "in_tok", "out_tok",
                "wall_ms", "usd_cost", "verified_ok", "artifact_sha")})
        except KeyError as e:
            raise SchemaError(f"step missing field {e}") from None


@dataclass(frozen=True)
class SynergyRun:
    run_id: str
    policy_id: str
    task_id: str
    benchmark: str
    domain: str
    final_answer: str
    verified_pass: bool
    total_usd: float
    total_wall_ms: float
    frontier_tokens: int
    slm_tokens: int
    steps: tuple[OrchestrationStep, ...] = field(default_factory=tuple)
    difficulty: str = "medium"
    oracle_kind: str = "none"

    def __post_init__(self) -> None:
        for n in ("run_id", "policy_id", "task_id", "benchmark", "domain"):
            _req_str(getattr(self, n), n)
        if not isinstance(self.final_answer, str):
            raise SchemaError("final_answer must be a string")
        if not isinstance(self.verified_pass, bool):
            raise SchemaError("verified_pass must be bool")
        _req_num(self.total_usd, "total_usd")
        _req_num(self.total_wall_ms, "total_wall_ms")
        _req_int(self.frontier_tokens, "frontier_tokens")
        _req_int(self.slm_tokens, "slm_tokens")
        _req_in(self.difficulty, DIFFICULTIES, "difficulty")
        _req_in(self.oracle_kind, ORACLE_KINDS, "oracle_kind")
        if not isinstance(self.steps, tuple) or not all(isinstance(s, OrchestrationStep) for s in self.steps):
            raise SchemaError("steps must be a tuple of OrchestrationStep")
        idx = [s.step_idx for s in self.steps]
        if idx != sorted(set(idx)):
            raise SchemaError("step_idx values must be unique and ascending")
        if self.steps:
            usd = sum(s.usd_cost for s in self.steps)
            if not math.isclose(usd, self.total_usd, rel_tol=1e-9, abs_tol=1e-9):
                raise SchemaError(f"total_usd {self.total_usd} != sum of step costs {usd}")
            ft = sum(s.in_tok + s.out_tok for s in self.steps if s.tier == 3)
            st = sum(s.in_tok + s.out_tok for s in self.steps if s.tier in SLM_TIERS)
            if ft != self.frontier_tokens or st != self.slm_tokens:
                raise SchemaError("frontier_tokens/slm_tokens disagree with step tiers")

    @property
    def cell(self) -> tuple[str, str, str]:
        return (self.domain, self.difficulty, self.oracle_kind)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["steps"] = [asdict(s) for s in self.steps]
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "SynergyRun":
        if not isinstance(d, Mapping):
            raise SchemaError("run must be a mapping")
        try:
            return cls(
                run_id=d["run_id"], policy_id=d["policy_id"], task_id=d["task_id"],
                benchmark=d["benchmark"], domain=d["domain"], final_answer=d.get("final_answer", ""),
                verified_pass=d["verified_pass"], total_usd=d["total_usd"],
                total_wall_ms=d.get("total_wall_ms", 0.0), frontier_tokens=d.get("frontier_tokens", 0),
                slm_tokens=d.get("slm_tokens", 0),
                steps=tuple(OrchestrationStep.from_dict(s) for s in d.get("steps", ())),
                difficulty=d.get("difficulty", "medium"), oracle_kind=d.get("oracle_kind", "none"),
            )
        except KeyError as e:
            raise SchemaError(f"run missing field {e}") from None
        except TypeError as e:
            raise SchemaError(f"malformed run: {e}") from None


def build_run(
    *, run_id: str, policy_id: str, task: SynergyTask, final_answer: str,
    verified_pass: bool, steps: Sequence[OrchestrationStep],
) -> SynergyRun:
    """Derive the totals of a run from its steps so they can never disagree."""
    steps = tuple(steps)
    return SynergyRun(
        run_id=run_id, policy_id=policy_id, task_id=task.task_id, benchmark=task.benchmark,
        domain=task.domain, final_answer=final_answer, verified_pass=verified_pass,
        total_usd=sum(s.usd_cost for s in steps), total_wall_ms=sum(s.wall_ms for s in steps),
        frontier_tokens=sum(s.in_tok + s.out_tok for s in steps if s.tier == 3),
        slm_tokens=sum(s.in_tok + s.out_tok for s in steps if s.tier in SLM_TIERS),
        steps=steps, difficulty=task.difficulty, oracle_kind=task.oracle_kind,
    )


class LedgerError(RuntimeError):
    pass


_DDL = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, policy_id TEXT NOT NULL, task_id TEXT NOT NULL,
  benchmark TEXT NOT NULL, domain TEXT NOT NULL, difficulty TEXT NOT NULL,
  oracle_kind TEXT NOT NULL, final_answer TEXT NOT NULL, verified_pass INTEGER NOT NULL,
  total_usd REAL NOT NULL, total_wall_ms REAL NOT NULL, frontier_tokens INTEGER NOT NULL,
  slm_tokens INTEGER NOT NULL, row_sha TEXT NOT NULL, ts REAL NOT NULL DEFAULT (julianday('now'))
);
CREATE TABLE IF NOT EXISTS steps (
  run_id TEXT NOT NULL REFERENCES runs(run_id), step_idx INTEGER NOT NULL, role TEXT NOT NULL,
  model_id TEXT NOT NULL, tier INTEGER NOT NULL, direction TEXT NOT NULL, in_tok INTEGER NOT NULL,
  out_tok INTEGER NOT NULL, wall_ms REAL NOT NULL, usd_cost REAL NOT NULL, verified_ok INTEGER,
  artifact_sha TEXT NOT NULL, meta TEXT NOT NULL DEFAULT '', PRIMARY KEY (run_id, step_idx)
);
CREATE INDEX IF NOT EXISTS runs_policy ON runs(policy_id);
CREATE TRIGGER IF NOT EXISTS runs_no_update BEFORE UPDATE ON runs
  BEGIN SELECT RAISE(ABORT, 'SynergyLedger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS runs_no_delete BEFORE DELETE ON runs
  BEGIN SELECT RAISE(ABORT, 'SynergyLedger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS steps_no_update BEFORE UPDATE ON steps
  BEGIN SELECT RAISE(ABORT, 'SynergyLedger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS steps_no_delete BEFORE DELETE ON steps
  BEGIN SELECT RAISE(ABORT, 'SynergyLedger is append-only'); END;
"""

_RUN_COLS = ("run_id", "policy_id", "task_id", "benchmark", "domain", "difficulty", "oracle_kind",
             "final_answer", "verified_pass", "total_usd", "total_wall_ms", "frontier_tokens", "slm_tokens")
_STEP_COLS = ("step_idx", "role", "model_id", "tier", "direction", "in_tok", "out_tok",
              "wall_ms", "usd_cost", "verified_ok", "artifact_sha", "meta")


class SynergyLedger:
    """Append-only SQLite/WAL store of SynergyRuns. Duplicate run_ids are refused."""

    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_DDL)
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(steps)")}
        if "meta" not in cols:  # migrate a pre-Tier-1.5 ledger in place (additive only)
            self._conn.execute("ALTER TABLE steps ADD COLUMN meta TEXT NOT NULL DEFAULT ''")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> "SynergyLedger":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _c(self) -> sqlite3.Connection:
        if self._conn is None:
            raise LedgerError("SynergyLedger is closed")
        return self._conn

    def append(self, run: SynergyRun) -> str:
        if not isinstance(run, SynergyRun):
            raise LedgerError("append requires a SynergyRun")
        d = run.to_dict()
        row_sha = sha256_text(json.dumps(d, sort_keys=True, separators=(",", ":")))
        conn = self._c()
        with self._lock:
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    f"INSERT INTO runs ({','.join(_RUN_COLS)}, row_sha) VALUES ({','.join('?' * (len(_RUN_COLS) + 1))})",
                    tuple(int(d[c]) if c == "verified_pass" else d[c] for c in _RUN_COLS) + (row_sha,),
                )
                for s in run.steps:
                    sd = asdict(s)
                    sd["verified_ok"] = None if s.verified_ok is None else int(s.verified_ok)
                    conn.execute(
                        f"INSERT INTO steps (run_id, {','.join(_STEP_COLS)}) VALUES ({','.join('?' * (len(_STEP_COLS) + 1))})",
                        (run.run_id,) + tuple(sd[c] for c in _STEP_COLS),
                    )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError as e:
                conn.execute("ROLLBACK")
                raise LedgerError(f"refused append of run {run.run_id}: {e}") from None
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return row_sha

    def extend(self, runs: Iterable[SynergyRun]) -> int:
        n = 0
        for r in runs:
            self.append(r)
            n += 1
        return n

    def _row_to_run(self, row: tuple) -> SynergyRun:
        d = dict(zip(_RUN_COLS, row))
        d["verified_pass"] = bool(d["verified_pass"])
        steps = []
        for srow in self._c().execute(
            f"SELECT {','.join(_STEP_COLS)} FROM steps WHERE run_id=? ORDER BY step_idx", (d["run_id"],)
        ):
            sd = dict(zip(_STEP_COLS, srow))
            sd["verified_ok"] = None if sd["verified_ok"] is None else bool(sd["verified_ok"])
            steps.append(OrchestrationStep(**sd))
        d["steps"] = tuple(steps)
        return SynergyRun(**d)

    def iter_runs(self, policy_id: str | None = None) -> Iterator[SynergyRun]:
        sql = f"SELECT {','.join(_RUN_COLS)} FROM runs"
        args: tuple = ()
        if policy_id is not None:
            sql += " WHERE policy_id=?"
            args = (policy_id,)
        rows = self._c().execute(sql + " ORDER BY rowid", args).fetchall()
        for row in rows:
            yield self._row_to_run(row)

    def count(self) -> int:
        return self._c().execute("SELECT COUNT(*) FROM runs").fetchone()[0]

    def stats(self) -> dict[str, Any]:
        out: dict[str, Any] = {"runs": self.count(), "policies": {}}
        for pid, n, ok, usd, ft, st in self._c().execute(
            "SELECT policy_id, COUNT(*), SUM(verified_pass), SUM(total_usd), SUM(frontier_tokens), "
            "SUM(slm_tokens) FROM runs GROUP BY policy_id ORDER BY policy_id"
        ):
            out["policies"][pid] = {"runs": n, "verified": ok or 0, "usd": usd or 0.0,
                                    "frontier_tokens": ft or 0, "slm_tokens": st or 0}
        return out

    def export_jsonl(self, path: str | Path) -> int:
        """Parquet-compatible JSONL: one flat object per run, stable keys and types, nested steps list."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        n = 0
        tmp = p.with_suffix(p.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for run in self.iter_runs():
                fh.write(json.dumps(run.to_dict(), sort_keys=True, separators=(",", ":")) + "\n")
                n += 1
        tmp.replace(p)
        return n


def load_runs_jsonl(path: str | Path) -> list[SynergyRun]:
    out = []
    with Path(path).open(encoding="utf-8") as fh:
        for ln, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(SynergyRun.from_dict(json.loads(line)))
            except (json.JSONDecodeError, SchemaError) as e:
                raise SchemaError(f"{path}:{ln}: {e}") from None
    return out
