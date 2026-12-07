"""Mine structural tool-sequence workflows from AgentsView into z0int.routines.

This bridge reads AgentsView ``sessions.db`` strictly read-only via
``z0int.agentsview_ro.connect(..., timeout=5.0)`` and emits bounded, purely
symbolic workflow features into the ``z0int.routines`` dataset contract:

* **Zero raw text / secrets**: message content, thinking text, tool inputs,
  tool output text, file paths, project names, and raw session IDs are never
  emitted (and raw text columns are never even selected from SQLite).
* **Strict chronological session-level splits**: sessions are ordered by
  ``(started_at, id)`` and partitioned into ``train`` / ``dev`` / ``sealed`` /
  ``future`` at the session boundary so no session ever spans multiple splits.
* **Honest evidence levels**:
  - ``coding.next_tool_family`` is always tagged ``L0_imitation`` because its
    target is the historical next tool category chosen by the agent.
  - ``coding.loop_break`` is tagged ``L2_outcome`` and emitted ONLY when
    external runtime execution telemetry (``tool_result_events.status``) is
    observed for both the prior and next step.
  - ``coding.needs_verification`` is tagged ``L2_outcome`` and emitted ONLY
    after pending edits that have a subsequent observed ``SHELL``/``TEST``
    execution status in ``tool_result_events``.
* **Direct compilation, crediting, drift & offload accounting**: feeds mined
  rows straight into ``z0int.routines.compile_and_credit()`` and
  ``RoutineRegistry.observe_future()``, then computes deduplicated union
  coverage and projected turn/token offload savings on ``sealed`` and
  ``future`` splits.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Literal, Sequence

from . import agentsview_ro
from .routines import (
    CompileConfig,
    EvidenceLevel,
    RoutineCandidate,
    RoutineRegistry,
    Split,
    _same_output,
    compile_and_credit,
)

SCHEMA_SUMMARY = "z0int.routine_miner_summary.v1"

CAPABILITY_NEXT_TOOL_FAMILY = "coding.next_tool_family"
CAPABILITY_LOOP_BREAK = "coding.loop_break"
CAPABILITY_NEEDS_VERIFICATION = "coding.needs_verification"

DEFAULT_CAPABILITIES: tuple[str, ...] = (
    CAPABILITY_NEXT_TOOL_FAMILY,
    CAPABILITY_LOOP_BREAK,
    CAPABILITY_NEEDS_VERIFICATION,
)

CAPABILITY_EVIDENCE: dict[str, EvidenceLevel] = {
    CAPABILITY_NEXT_TOOL_FAMILY: "L0_imitation",
    CAPABILITY_LOOP_BREAK: "L2_outcome",
    CAPABILITY_NEEDS_VERIFICATION: "L2_outcome",
}

TOOL_CATEGORIES: tuple[str, ...] = (
    "READ",
    "SEARCH",
    "EDIT",
    "TEST",
    "SHELL",
    "WEB",
    "DELEGATE",
    "OTHER",
)

_KNOWN_AGENTS = frozenset(
    {
        "claude",
        "hermes",
        "codex",
        "antigravity-cli",
        "omp",
        "omo",
        "pi",
        "opencode",
        "grok",
        "deepseek-harness",
        "chatgpt",
    }
)

_TOOL_NAME_MAP: dict[str, str] = {
    "bash": "bash",
    "run_command": "run_command",
    "terminal": "terminal",
    "shell": "shell",
    "execute_code": "execute_code",
    "exec": "exec",
    "read": "read",
    "read_file": "read_file",
    "view_file": "read_file",
    "view_file_outline": "read_file",
    "view_code_item": "read_file",
    "vision_analyze": "vision_analyze",
    "grep": "grep",
    "grep_search": "grep",
    "search_files": "search_files",
    "codebase_search": "search_files",
    "glob": "glob",
    "find_by_name": "glob",
    "list_dir": "list_dir",
    "ls": "list_dir",
    "edit": "edit",
    "edit_file": "edit_file",
    "replace_file_content": "edit_file",
    "multi_replace_file_content": "edit_file",
    "patch": "patch",
    "apply_patch": "patch",
    "write": "write",
    "write_file": "write_file",
    "write_to_file": "write_file",
    "notebookedit": "edit",
    "webfetch": "web_fetch",
    "web_fetch": "web_fetch",
    "read_url_content": "web_fetch",
    "websearch": "web_search",
    "web_search": "web_search",
    "search_web": "web_search",
    "agent": "agent",
    "task": "task",
    "invoke_subagent": "subagent",
    "delegate_task": "subagent",
    "delegate": "subagent",
    "manage_task": "manage_task",
    "send_message": "send_message",
    "update_steps": "update_steps",
    "skill_view": "skill_view",
    "run_tests": "run_tests",
    "pytest": "run_tests",
    "verify": "verify",
}

_TEST_TOOL_KEYWORDS = ("pytest", "unittest", "verify", "test", "lint", "typecheck")
_READ_TOOLS = frozenset({"read", "read_file", "view_file", "view_file_outline", "view_code_item", "vision_analyze", "cat"})
_SEARCH_TOOLS = frozenset({"grep", "grep_search", "glob", "find_by_name", "search_files", "list_dir", "ls", "codebase_search", "session_search"})
_EDIT_TOOLS = frozenset({"edit", "edit_file", "write", "write_file", "write_to_file", "patch", "apply_patch", "replace_file_content", "multi_replace_file_content", "notebookedit"})
_SHELL_TOOLS = frozenset({"bash", "run_command", "terminal", "shell", "execute_code", "exec"})
_WEB_KEYWORDS = ("web", "fetch", "browser", "http", "read_url")
_DELEGATE_TOOLS = frozenset({"agent", "task", "invoke_subagent", "delegate", "delegate_task", "send_message", "manage_task", "swarm"})


@dataclass(frozen=True)
class SplitRatios:
    train: float = 0.50
    dev: float = 0.20
    sealed: float = 0.20
    future: float = 0.10

    def __post_init__(self) -> None:
        vals = (self.train, self.dev, self.sealed, self.future)
        if any(not math.isfinite(v) or v < 0.0 for v in vals):
            raise ValueError("split ratios must be finite and non-negative")
        total = sum(vals)
        if not math.isclose(total, 1.0, rel_tol=1e-6, abs_tol=1e-6):
            raise ValueError(f"split ratios must sum to 1.0 (got {total!r})")
        if self.train <= 0.0 or self.dev <= 0.0 or self.sealed <= 0.0:
            raise ValueError("train, dev, and sealed split ratios must be > 0")


@dataclass(frozen=True)
class MineConfig:
    since_days: float | None = 30.0
    max_sessions: int = 5000
    capabilities: tuple[str, ...] = DEFAULT_CAPABILITIES
    exclude_subagents: bool = False
    split_ratios: SplitRatios = field(default_factory=SplitRatios)
    timeout: float = 5.0

    def __post_init__(self) -> None:
        if self.since_days is not None and (not math.isfinite(self.since_days) or self.since_days <= 0):
            raise ValueError("since_days must be positive or None")
        if self.max_sessions < 1:
            raise ValueError("max_sessions must be >= 1")
        if not self.capabilities:
            raise ValueError("at least one capability must be requested")
        unknown = [c for c in self.capabilities if c not in CAPABILITY_EVIDENCE]
        if unknown:
            raise ValueError(f"unsupported capabilities: {unknown!r}")


@dataclass(frozen=True)
class RowTurnMeta:
    """In-memory per-row turn accounting for deduplicated offload savings."""

    session_key: str
    message_ordinal: int
    output_tokens: int
    context_tokens: int


@dataclass(frozen=True)
class MinedDataset:
    status: Literal["ok", "unavailable", "empty"]
    reason: str | None = None
    detail: str | None = None
    sessions_total: int = 0
    sessions_with_sequences: int = 0
    tool_calls_total: int = 0
    split_session_counts: dict[str, int] = field(default_factory=dict)
    split_time_bounds: dict[str, dict[str, str | None]] = field(default_factory=dict)
    agent_session_counts: dict[str, int] = field(default_factory=dict)
    rows_by_capability: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    turn_meta_by_capability: dict[str, list[RowTurnMeta]] = field(default_factory=dict)

    def all_rows(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for cap in sorted(self.rows_by_capability):
            out.extend(self.rows_by_capability[cap])
        return out


def default_db_path() -> Path:
    """Resolve AgentsView sessions.db respecting ``AGENTSVIEW_DATA_DIR``."""
    if os.environ.get("AGENTSVIEW_DATA_DIR"):
        return agentsview_ro.db_path()
    primary = agentsview_ro.db_path()
    if primary.is_file():
        return primary
    xdg_state = Path.home() / ".local" / "state" / "agentsview" / "sessions.db"
    if xdg_state.is_file():
        return xdg_state
    return primary


def anonymize_session_id(raw_session_id: str) -> str:
    """Deterministic opaque session key so raw DB session IDs never leave memory."""
    digest = hashlib.blake2b(str(raw_session_id).encode("utf-8"), digest_size=8).hexdigest()
    return f"sess-{digest}"


def normalize_agent(agent: str | None) -> str:
    norm = (agent or "").strip().lower()
    return norm if norm in _KNOWN_AGENTS else "other"


def normalize_category(tool_name: str | None, category: str | None) -> str:
    """Map raw AgentsView (tool_name, category) to a bounded 8-class family."""
    tn = (tool_name or "").strip().lower()
    cat = (category or "").strip().lower()
    if cat in {"test", "verify"} or any(kw in tn for kw in _TEST_TOOL_KEYWORDS):
        return "TEST"
    if cat == "read" or tn in _READ_TOOLS:
        return "READ"
    if cat in {"grep", "glob", "search"} or tn in _SEARCH_TOOLS:
        return "SEARCH"
    if cat in {"edit", "write"} or tn in _EDIT_TOOLS:
        return "EDIT"
    if cat in {"bash", "shell"} or tn in _SHELL_TOOLS:
        return "SHELL"
    if cat == "web" or any(kw in tn for kw in _WEB_KEYWORDS):
        return "WEB"
    if cat == "task" or tn in _DELEGATE_TOOLS:
        return "DELEGATE"
    return "OTHER"


def normalize_tool_name(tool_name: str | None) -> str:
    """Map raw tool name to a low-cardinality symbolic token (never raw free text)."""
    tn = (tool_name or "").strip().lower()
    if not tn:
        return "other"
    if tn in _TOOL_NAME_MAP:
        return _TOOL_NAME_MAP[tn]
    if any(kw in tn for kw in _TEST_TOOL_KEYWORDS):
        return "verify"
    if tn.startswith("kanban_"):
        return "kanban"
    if tn.startswith("mcp_"):
        return "mcp_tool"
    if tn.startswith("browser_"):
        return "browser"
    return "other"


def _step_bucket(step_index: int) -> str:
    if step_index <= 3:
        return "early"
    if step_index <= 10:
        return "mid"
    if step_index <= 25:
        return "late"
    return "deep"


def _result_size_bucket(length: int | None) -> str:
    if length is None or length < 0:
        return "unknown"
    if length == 0:
        return "empty"
    if length <= 500:
        return "small"
    if length <= 5000:
        return "medium"
    return "large"


def assign_session_splits(
    ordered_session_ids: Sequence[str],
    ratios: SplitRatios | None = None,
) -> dict[str, Split]:
    """Assign strict chronological session-level ``train/dev/sealed/future`` splits.

    ``ordered_session_ids`` must already be in ascending chronological order.
    Guarantees zero session leakage across splits and preserves temporal order.
    """
    r = ratios or SplitRatios()
    unique_ids: list[str] = []
    seen: set[str] = set()
    for sid in ordered_session_ids:
        if sid not in seen:
            seen.add(sid)
            unique_ids.append(sid)
    n = len(unique_ids)
    if n == 0:
        return {}

    names: tuple[Split, ...] = ("train", "dev", "sealed", "future")
    weights = (r.train, r.dev, r.sealed, r.future)
    active = [i for i, w in enumerate(weights) if w > 0.0]

    raw = [n * w for w in weights]
    counts = [int(math.floor(x)) for x in raw]
    rem = n - sum(counts)
    # Distribute remainder by largest fractional part, breaking ties toward earlier splits.
    order = sorted(active, key=lambda idx: (-(raw[idx] - counts[idx]), idx))
    for idx in order[:rem]:
        counts[idx] += 1

    # When we have enough sessions to cover every active split, ensure none is starved to 0.
    if n >= len(active):
        for idx in active:
            if counts[idx] == 0:
                donor = max(active, key=lambda j: (counts[j], -j))
                if counts[donor] > 1:
                    counts[donor] -= 1
                    counts[idx] += 1

    out: dict[str, Split] = {}
    cursor = 0
    for name, count in zip(names, counts):
        for sid in unique_ids[cursor : cursor + count]:
            out[sid] = name
        cursor += count
    return out


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")')}
    except sqlite3.Error:
        return set()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _load_sessions_and_calls(
    conn: sqlite3.Connection,
    cfg: MineConfig,
    *,
    now: datetime | None = None,
) -> tuple[list[tuple[str, str, str, bool]], list[tuple[Any, ...]]]:
    """Read strictly non-text structural session and tool-call rows chronologically."""
    s_cols = _table_columns(conn, "sessions")
    m_cols = _table_columns(conn, "messages")
    tc_cols = _table_columns(conn, "tool_calls")
    if not {"id", "started_at"}.issubset(s_cols) or not {"id", "session_id", "ordinal"}.issubset(m_cols) or not {"id", "message_id", "session_id", "tool_name"}.issubset(tc_cols):
        raise sqlite3.OperationalError("required sessions/messages/tool_calls columns missing")

    has_deleted = "deleted_at" in s_cols
    has_tool_flag = "has_tool_calls" in s_cols
    has_rel = "relationship_type" in s_cols
    has_agent = "agent" in s_cols

    where = ["started_at IS NOT NULL", "started_at != ''"]
    params: list[Any] = []
    if has_deleted:
        where.append("deleted_at IS NULL")
    if has_tool_flag:
        where.append("has_tool_calls = 1")
    if cfg.exclude_subagents and has_rel:
        where.append("COALESCE(relationship_type, '') != 'subagent'")
    if cfg.since_days is not None:
        ref_now = now or datetime.now(timezone.utc)
        cutoff = (ref_now - timedelta(days=cfg.since_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        where.append("started_at >= ?")
        params.append(cutoff)

    agent_expr = "COALESCE(agent, '')" if has_agent else "''"
    rel_expr = "COALESCE(relationship_type, '')" if has_rel else "''"

    sql_sessions = (
        f"SELECT id, {agent_expr}, started_at, {rel_expr} "
        f"FROM sessions WHERE {' AND '.join(where)} "
        f"ORDER BY started_at DESC, id DESC LIMIT ?"
    )
    params.append(int(cfg.max_sessions))
    raw_sessions = conn.execute(sql_sessions, params).fetchall()
    # Sort strictly ascending by (started_at, id) for chronological splits.
    raw_sessions.sort(key=lambda r: (str(r[2]), str(r[0])))
    sessions = [(str(r[0]), normalize_agent(r[1]), str(r[2]), str(r[3]) == "subagent") for r in raw_sessions]
    if not sessions:
        return [], []

    sids = [s[0] for s in sessions]
    cat_expr = "COALESCE(tc.category, '')" if "category" in tc_cols else "''"
    has_cidx = "call_index" in tc_cols
    cidx_expr = "COALESCE(tc.call_index, 0)" if has_cidx else "0"
    order_cidx = ", COALESCE(tc.call_index, 0)" if has_cidx else ""
    # file_path is ONLY compared in memory for same_file_repeat / has_file_target and never emitted.
    fp_expr = "COALESCE(tc.file_path, '')" if "file_path" in tc_cols else "''"
    rlen_expr = "COALESCE(tc.result_content_length, -1)" if "result_content_length" in tc_cols else "-1"
    out_tok_expr = "COALESCE(m.output_tokens, 0)" if "output_tokens" in m_cols else "0"
    ctx_tok_expr = "COALESCE(m.context_tokens, 0)" if "context_tokens" in m_cols else "0"

    has_tre = _table_exists(conn, "tool_result_events")
    tre_cols = _table_columns(conn, "tool_result_events") if has_tre else set()
    use_tre = has_tre and {"session_id", "tool_call_message_ordinal", "call_index", "status"}.issubset(tre_cols)
    tre_event_filter = " AND tre.event_index = 0" if "event_index" in tre_cols else ""

    # Chunk session IDs to stay well below SQLite SQLITE_MAX_VARIABLE_NUMBER.
    all_calls: list[tuple[Any, ...]] = []
    chunk_size = 500
    for start in range(0, len(sids), chunk_size):
        chunk = sids[start : start + chunk_size]
        ph = ",".join("?" for _ in chunk)
        if use_tre:
            sql_calls = (
                f"SELECT tc.session_id, m.ordinal, {cidx_expr}, tc.id, "
                f"tc.tool_name, {cat_expr}, {fp_expr}, {rlen_expr}, "
                f"tre.status, {out_tok_expr}, {ctx_tok_expr} "
                f"FROM tool_calls tc "
                f"JOIN messages m ON m.id = tc.message_id "
                f"LEFT JOIN tool_result_events tre "
                f"  ON tre.session_id = tc.session_id "
                f" AND tre.tool_call_message_ordinal = m.ordinal "
                f" AND tre.call_index = {cidx_expr}{tre_event_filter} "
                f"WHERE tc.session_id IN ({ph}) "
                f"ORDER BY tc.session_id, m.ordinal{order_cidx}, tc.id"
            )
        else:
            sql_calls = (
                f"SELECT tc.session_id, m.ordinal, {cidx_expr}, tc.id, "
                f"tc.tool_name, {cat_expr}, {fp_expr}, {rlen_expr}, "
                f"NULL, {out_tok_expr}, {ctx_tok_expr} "
                f"FROM tool_calls tc "
                f"JOIN messages m ON m.id = tc.message_id "
                f"WHERE tc.session_id IN ({ph}) "
                f"ORDER BY tc.session_id, m.ordinal{order_cidx}, tc.id"
            )
        all_calls.extend(conn.execute(sql_calls, chunk).fetchall())
    return sessions, all_calls


def mine_agentsview_dataset(
    db_path: str | Path | None = None,
    *,
    config: MineConfig | None = None,
    now: datetime | None = None,
) -> MinedDataset:
    """Mine bounded symbolic routine datasets from AgentsView ``sessions.db`` (read-only)."""
    cfg = config or MineConfig()
    resolved = Path(db_path).expanduser() if db_path is not None else default_db_path()
    conn = agentsview_ro.connect(resolved, timeout=cfg.timeout)
    if isinstance(conn, agentsview_ro.Unavailable):
        return MinedDataset(status="unavailable", reason=conn.reason, detail=conn.detail)

    try:
        sessions, calls = _load_sessions_and_calls(conn, cfg, now=now)
    except sqlite3.Error as exc:
        return MinedDataset(status="unavailable", reason="schema", detail=type(exc).__name__)
    finally:
        conn.close()

    if not sessions or not calls:
        return MinedDataset(
            status="empty",
            sessions_total=len(sessions),
            tool_calls_total=len(calls),
            rows_by_capability={c: [] for c in cfg.capabilities},
            turn_meta_by_capability={c: [] for c in cfg.capabilities},
        )

    calls_by_sid: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
    for row in calls:
        calls_by_sid[str(row[0])].append(row)

    # Keep only sessions with >= 2 tool calls so chronological splits reflect real multi-step sessions.
    eligible_sessions = [s for s in sessions if len(calls_by_sid.get(s[0], ())) >= 2]
    if not eligible_sessions:
        return MinedDataset(
            status="empty",
            sessions_total=len(sessions),
            sessions_with_sequences=0,
            tool_calls_total=len(calls),
            rows_by_capability={c: [] for c in cfg.capabilities},
            turn_meta_by_capability={c: [] for c in cfg.capabilities},
        )

    ordered_sids = [s[0] for s in eligible_sessions]
    split_of = assign_session_splits(ordered_sids, cfg.split_ratios)

    split_session_counts: Counter[str] = Counter()
    agent_session_counts: Counter[str] = Counter()
    split_times: dict[str, list[str]] = defaultdict(list)
    for sid, agent, started_at, _ in eligible_sessions:
        sp = split_of[sid]
        split_session_counts[sp] += 1
        agent_session_counts[agent] += 1
        split_times[sp].append(started_at)

    split_time_bounds: dict[str, dict[str, str | None]] = {}
    for sp in ("train", "dev", "sealed", "future"):
        ts = split_times.get(sp)
        split_time_bounds[sp] = {
            "min_started_at": min(ts) if ts else None,
            "max_started_at": max(ts) if ts else None,
        }

    want = set(cfg.capabilities)
    rows_by_cap: dict[str, list[dict[str, Any]]] = {c: [] for c in cfg.capabilities}
    meta_by_cap: dict[str, list[RowTurnMeta]] = {c: [] for c in cfg.capabilities}

    for sid, agent, _started_at, is_subagent in eligible_sessions:
        seq = calls_by_sid[sid]
        # Ensure deterministic intra-session order by (ordinal, call_index, tool_call_id).
        seq.sort(key=lambda r: (int(r[1]), int(r[2]), int(r[3])))
        split = split_of[sid]
        sess_key = anonymize_session_id(sid)

        cats = [normalize_category(r[4], r[5]) for r in seq]
        tools = [normalize_tool_name(r[4]) for r in seq]

        # Precompute the next observed SHELL/TEST execution status for L2 verification targets only.
        next_verify_status: list[str | None] = [None] * len(seq)
        if CAPABILITY_NEEDS_VERIFICATION in want:
            last_ver: str | None = None
            for idx in range(len(seq) - 1, -1, -1):
                if cats[idx] in {"SHELL", "TEST"} and seq[idx][8] is not None:
                    last_ver = str(seq[idx][8])
                next_verify_status[idx] = last_ver

        failure_streak = 0
        repeat_streak = 0
        edits_since_verify = 0

        for i in range(1, len(seq)):
            prev = seq[i - 1]
            cur = seq[i]
            prev_cat = cats[i - 1]
            prev_tool = tools[i - 1]
            cur_cat = cats[i]

            prev_status = prev[8]
            prev_has_telemetry = prev_status is not None
            prev_failed = prev_status == "errored"
            if prev_has_telemetry and prev_failed:
                failure_streak = min(10, failure_streak + 1)
            else:
                failure_streak = 0

            if i >= 2:
                prev2 = seq[i - 2]
                prev_cat_2 = cats[i - 2]
                prev_tool_2 = tools[i - 2]
                repeat_streak = min(10, repeat_streak + 1) if prev_cat == prev_cat_2 else 1
                same_tool_repeat = prev_tool == prev_tool_2
                same_file_repeat = bool(prev[6] and prev2[6] and prev[6] == prev2[6])
            else:
                prev_cat_2 = "NONE"
                prev_tool_2 = "none"
                repeat_streak = 1
                same_tool_repeat = False
                same_file_repeat = False

            if prev_cat == "EDIT":
                edits_since_verify = min(10, edits_since_verify + 1)
            elif prev_cat in {"SHELL", "TEST"}:
                edits_since_verify = 0

            features: dict[str, Any] = {
                "agent": agent,
                "is_subagent": is_subagent,
                "prev_tool_1": prev_tool,
                "prev_tool_2": prev_tool_2,
                "prev_category": prev_cat,
                "prev_category_2": prev_cat_2,
                "prev_failed": prev_failed,
                "has_result_telemetry": prev_has_telemetry,
                "failure_streak": failure_streak,
                "repeat_streak": repeat_streak,
                "same_tool_repeat": same_tool_repeat,
                "same_file_repeat": same_file_repeat,
                "has_file_target": bool(prev[6]),
                "edit_since_verify": edits_since_verify,
                "edits_pending": edits_since_verify > 0,
                "step_bucket": _step_bucket(i),
                "result_size_bucket": _result_size_bucket(int(prev[7]) if prev[7] is not None else None),
            }

            turn_meta = RowTurnMeta(
                session_key=sess_key,
                message_ordinal=int(cur[1]),
                output_tokens=max(0, int(cur[9] or 0)),
                context_tokens=max(0, int(cur[10] or 0)),
            )

            if CAPABILITY_NEXT_TOOL_FAMILY in want:
                rows_by_cap[CAPABILITY_NEXT_TOOL_FAMILY].append(
                    {
                        "capability_id": CAPABILITY_NEXT_TOOL_FAMILY,
                        "split": split,
                        "session_id": sess_key,
                        "features": features,
                        "target": cur_cat,
                        "evidence_level": "L0_imitation",
                    }
                )
                meta_by_cap[CAPABILITY_NEXT_TOOL_FAMILY].append(turn_meta)

            cur_status = cur[8]
            if CAPABILITY_LOOP_BREAK in want and cur_status is not None and prev_has_telemetry:
                rows_by_cap[CAPABILITY_LOOP_BREAK].append(
                    {
                        "capability_id": CAPABILITY_LOOP_BREAK,
                        "split": split,
                        "session_id": sess_key,
                        "features": features,
                        "target": "BREAK_LOOP" if cur_status == "errored" else "CONTINUE",
                        "evidence_level": "L2_outcome",
                    }
                )
                meta_by_cap[CAPABILITY_LOOP_BREAK].append(turn_meta)

            if CAPABILITY_NEEDS_VERIFICATION in want and edits_since_verify > 0 and next_verify_status[i] is not None:
                rows_by_cap[CAPABILITY_NEEDS_VERIFICATION].append(
                    {
                        "capability_id": CAPABILITY_NEEDS_VERIFICATION,
                        "split": split,
                        "session_id": sess_key,
                        "features": features,
                        "target": "VERIFY_FAIL" if next_verify_status[i] == "errored" else "VERIFY_PASS",
                        "evidence_level": "L2_outcome",
                    }
                )
                meta_by_cap[CAPABILITY_NEEDS_VERIFICATION].append(turn_meta)

    return MinedDataset(
        status="ok",
        sessions_total=len(sessions),
        sessions_with_sequences=len(eligible_sessions),
        tool_calls_total=len(calls),
        split_session_counts={sp: split_session_counts.get(sp, 0) for sp in ("train", "dev", "sealed", "future")},
        split_time_bounds=split_time_bounds,
        agent_session_counts=dict(sorted(agent_session_counts.items())),
        rows_by_capability=rows_by_cap,
        turn_meta_by_capability=meta_by_cap,
    )


def evaluate_offload(
    registry: RoutineRegistry,
    capability_id: str,
    rows: Sequence[dict[str, Any]],
    turn_meta: Sequence[RowTurnMeta],
    *,
    split: Split,
) -> dict[str, Any]:
    """Compute deduplicated union offload coverage and projected turn/token savings."""
    total_rows = 0
    matched_rows = 0
    correct_rows = 0
    total_sessions: set[str] = set()
    matched_sessions: set[str] = set()

    turn_tokens: dict[tuple[str, int], tuple[int, int]] = {}
    turn_step_counts: Counter[tuple[str, int]] = Counter()
    turn_matched_counts: Counter[tuple[str, int]] = Counter()

    for row, meta in zip(rows, turn_meta):
        if row.get("split") != split or row.get("capability_id") != capability_id:
            continue
        total_rows += 1
        sid = str(row.get("session_id") or "")
        if sid:
            total_sessions.add(sid)
        tkey = (meta.session_key, meta.message_ordinal)
        prev_tok = turn_tokens.get(tkey)
        if prev_tok is None:
            turn_tokens[tkey] = (meta.output_tokens, meta.context_tokens)
        else:
            turn_tokens[tkey] = (max(prev_tok[0], meta.output_tokens), max(prev_tok[1], meta.context_tokens))
        turn_step_counts[tkey] += 1

        decision = registry.decide(capability_id, dict(row.get("features") or {}))
        if decision.matched:
            matched_rows += 1
            if sid:
                matched_sessions.add(sid)
            turn_matched_counts[tkey] += 1
            if _same_output(row.get("target"), decision.output):
                correct_rows += 1

    total_turns = len(turn_tokens)
    any_matched_turns = [t for t, c in turn_matched_counts.items() if c > 0]
    full_offload_turns = [t for t, c in turn_matched_counts.items() if c == turn_step_counts[t]]

    measured_turns = [t for t, (out_t, ctx_t) in turn_tokens.items() if out_t > 0 or ctx_t > 0]
    total_out_tok = sum(out_t for out_t, _ in turn_tokens.values())
    total_ctx_tok = sum(ctx_t for _, ctx_t in turn_tokens.values())

    any_out_tok = sum(turn_tokens[t][0] for t in any_matched_turns)
    any_ctx_tok = sum(turn_tokens[t][1] for t in any_matched_turns)
    full_out_tok = sum(turn_tokens[t][0] for t in full_offload_turns)
    full_ctx_tok = sum(turn_tokens[t][1] for t in full_offload_turns)

    return {
        "split": split,
        "total_rows": total_rows,
        "total_sessions": len(total_sessions),
        "total_turns": total_turns,
        "matched_rows": matched_rows,
        "matched_sessions": len(matched_sessions),
        "correct_rows": correct_rows,
        "combined_precision": round(correct_rows / matched_rows, 6) if matched_rows else None,
        "row_offload_coverage": round(matched_rows / total_rows, 6) if total_rows else 0.0,
        "any_step_matched_turns": len(any_matched_turns),
        "any_step_turn_offload_coverage": round(len(any_matched_turns) / total_turns, 6) if total_turns else 0.0,
        "full_turn_offload_turns": len(full_offload_turns),
        "full_turn_offload_coverage": round(len(full_offload_turns) / total_turns, 6) if total_turns else 0.0,
        "measured_turns": len(measured_turns),
        "measured_turn_share": round(len(measured_turns) / total_turns, 6) if total_turns else 0.0,
        "total_output_tokens": total_out_tok,
        "total_context_tokens": total_ctx_tok,
        "projected_any_step_output_tokens": any_out_tok,
        "projected_any_step_context_tokens": any_ctx_tok,
        "projected_full_turn_output_tokens": full_out_tok,
        "projected_full_turn_context_tokens": full_ctx_tok,
        "output_token_offload_share_full_turn": round(full_out_tok / total_out_tok, 6) if total_out_tok else None,
        "output_token_offload_share_any_step": round(any_out_tok / total_out_tok, 6) if total_out_tok else None,
    }


def _candidate_brief(c: RoutineCandidate) -> dict[str, Any]:
    def _m(m: Any) -> dict[str, Any] | None:
        if m is None:
            return None
        return {
            "matched": m.matched,
            "matched_sessions": m.matched_sessions,
            "precision": round(m.precision, 6) if m.precision is not None else None,
            "coverage": round(m.coverage, 6),
            "wilson_lower_95": round(m.wilson_lower_95, 6) if m.wilson_lower_95 is not None else None,
            "lift_vs_global_prior": round(m.lift_vs_global_prior, 6) if m.lift_vs_global_prior is not None else None,
            "lift_passes_2sigma": m.lift_passes_2sigma,
        }

    return {
        "routine_id": c.routine_id,
        "capability_id": c.capability_id,
        "evidence_level": c.evidence_level,
        "status": c.status,
        "rule": c.rule.to_dict(),
        "output": c.output,
        "train": _m(c.train),
        "dev": _m(c.dev),
        "sealed": _m(c.sealed),
        "future": _m(c.future),
    }


def mine_and_compile(
    db_path: str | Path | None = None,
    *,
    mine_config: MineConfig | None = None,
    compile_config: CompileConfig | None = None,
    min_future_matches: int = 10,
    min_future_sessions: int = 3,
    source_specialist: str = "agentsview-routine-miner",
    now: datetime | None = None,
) -> tuple[dict[str, Any], RoutineRegistry, MinedDataset]:
    """End-to-end read-only AgentsView mine -> compile_and_credit -> observe_future."""
    mcfg = mine_config or MineConfig()
    ccfg = compile_config or CompileConfig(
        precision_floor=0.95,
        min_train_matches=30,
        min_dev_matches=15,
        min_sealed_matches=15,
        min_sessions=5,
    )
    dataset = mine_agentsview_dataset(db_path, config=mcfg, now=now)
    if dataset.status != "ok":
        summary = {
            "schema": SCHEMA_SUMMARY,
            "status": dataset.status,
            "reason": dataset.reason,
            "detail": dataset.detail,
            "sessions_total": dataset.sessions_total,
            "sessions_with_sequences": dataset.sessions_with_sequences,
            "tool_calls_total": dataset.tool_calls_total,
            "capabilities": {},
        }
        return summary, RoutineRegistry(), dataset

    all_candidates: list[RoutineCandidate] = []
    cap_summaries: dict[str, Any] = {}

    for cap in mcfg.capabilities:
        cap_rows = dataset.rows_by_capability.get(cap, [])
        cap_meta = dataset.turn_meta_by_capability.get(cap, [])
        evidence = CAPABILITY_EVIDENCE[cap]
        split_counts = Counter(str(r["split"]) for r in cap_rows)

        compiled = compile_and_credit(
            cap_rows,
            capability_id=cap,
            source_specialist=source_specialist,
            source_generation=0,
            evidence_level=evidence,
            config=ccfg,
        )
        cap_registry = RoutineRegistry(compiled)
        # Evaluate sealed offload strictly BEFORE observing future (zero future leakage into sealed).
        sealed_offload = evaluate_offload(cap_registry, cap, cap_rows, cap_meta, split="sealed")

        cap_registry.observe_future(
            cap_rows,
            min_future_matches=min_future_matches,
            min_future_sessions=min_future_sessions,
        )
        observed = list(cap_registry.candidates)
        all_candidates.extend(observed)

        promoted = [c for c in observed if c.status == "promoted"]
        demoted = [c for c in observed if c.status == "demoted"]
        uncredited = [c for c in observed if c.status == "candidate"]

        future_offload = evaluate_offload(cap_registry, cap, cap_rows, cap_meta, split="future")

        cap_summaries[cap] = {
            "evidence_level": evidence,
            "rows_by_split": {sp: split_counts.get(sp, 0) for sp in ("train", "dev", "sealed", "future")},
            "total_rows": len(cap_rows),
            "candidates_discovered": len(observed),
            "promoted": len(promoted),
            "demoted_on_future": len(demoted),
            "rejected_on_sealed": len(uncredited),
            "sealed_offload": sealed_offload,
            "future_offload": future_offload,
            "promoted_rules": [_candidate_brief(c) for c in promoted],
            "demoted_rules": [_candidate_brief(c) for c in demoted],
        }

    registry = RoutineRegistry(all_candidates)
    summary = {
        "schema": SCHEMA_SUMMARY,
        "status": "ok",
        "privacy": {
            "raw_text_selected": False,
            "session_ids_hashed": True,
            "file_paths_emitted": False,
            "project_names_emitted": False,
        },
        "config": {
            "since_days": mcfg.since_days,
            "max_sessions": mcfg.max_sessions,
            "exclude_subagents": mcfg.exclude_subagents,
            "split_ratios": {
                "train": mcfg.split_ratios.train,
                "dev": mcfg.split_ratios.dev,
                "sealed": mcfg.split_ratios.sealed,
                "future": mcfg.split_ratios.future,
            },
            "precision_floor": ccfg.precision_floor,
            "min_train_matches": ccfg.min_train_matches,
            "min_dev_matches": ccfg.min_dev_matches,
            "min_sealed_matches": ccfg.min_sealed_matches,
            "min_sessions": ccfg.min_sessions,
            "min_future_matches": min_future_matches,
            "min_future_sessions": min_future_sessions,
        },
        "sessions_total": dataset.sessions_total,
        "sessions_with_sequences": dataset.sessions_with_sequences,
        "tool_calls_total": dataset.tool_calls_total,
        "split_session_counts": dataset.split_session_counts,
        "split_time_bounds": dataset.split_time_bounds,
        "agent_session_counts": dataset.agent_session_counts,
        "totals": {
            "candidates_discovered": len(all_candidates),
            "promoted": sum(1 for c in all_candidates if c.status == "promoted"),
            "demoted_on_future": sum(1 for c in all_candidates if c.status == "demoted"),
            "rejected_on_sealed": sum(1 for c in all_candidates if c.status == "candidate"),
        },
        "capabilities": cap_summaries,
    }
    return summary, registry, dataset


def write_private_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    os.chmod(path, 0o600)


def write_private_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    os.chmod(path, 0o600)


def add_cli_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", type=Path, default=None, help="Path to AgentsView sessions.db (read-only)")
    parser.add_argument("--days", type=float, default=30.0, help="Lookback window in days (<=0 for all)")
    parser.add_argument("--max-sessions", type=int, default=5000, help="Maximum recent sessions to mine")
    parser.add_argument(
        "--capabilities",
        default=",".join(DEFAULT_CAPABILITIES),
        help="Comma-separated capabilities to mine",
    )
    parser.add_argument("--exclude-subagents", action="store_true", help="Exclude subagent sessions")
    parser.add_argument("--precision-floor", type=float, default=0.95)
    parser.add_argument("--min-train-matches", type=int, default=30)
    parser.add_argument("--min-dev-matches", type=int, default=15)
    parser.add_argument("--min-sealed-matches", type=int, default=15)
    parser.add_argument("--min-sessions", type=int, default=5)
    parser.add_argument("--min-future-matches", type=int, default=10)
    parser.add_argument("--min-future-sessions", type=int, default=3)
    parser.add_argument("--specialist", default="agentsview-routine-miner")
    parser.add_argument("--output-dataset", type=Path, default=None, help="Write mined JSONL dataset (0600)")
    parser.add_argument("--output-registry", type=Path, default=None, help="Write compiled registry JSONL (0600)")
    parser.add_argument("--output-summary", type=Path, default=None, help="Write aggregate summary JSON (0600)")


def run_cli_args(args: argparse.Namespace) -> int:
    caps = tuple(c.strip() for c in str(args.capabilities).split(",") if c.strip())
    mcfg = MineConfig(
        since_days=args.days if args.days and args.days > 0 else None,
        max_sessions=args.max_sessions,
        capabilities=caps,
        exclude_subagents=bool(args.exclude_subagents),
    )
    ccfg = CompileConfig(
        precision_floor=args.precision_floor,
        min_train_matches=args.min_train_matches,
        min_dev_matches=args.min_dev_matches,
        min_sealed_matches=args.min_sealed_matches,
        min_sessions=args.min_sessions,
    )
    summary, registry, dataset = mine_and_compile(
        args.db,
        mine_config=mcfg,
        compile_config=ccfg,
        min_future_matches=args.min_future_matches,
        min_future_sessions=args.min_future_sessions,
        source_specialist=args.specialist,
    )
    if args.output_dataset is not None:
        write_private_jsonl(args.output_dataset, dataset.all_rows())
    if args.output_registry is not None:
        write_private_jsonl(args.output_registry, (c.to_dict() for c in registry.candidates))
    if args.output_summary is not None:
        write_private_json(args.output_summary, summary)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m z0int.routine_miner",
        description="Mine AgentsView tool sequences into chronological z0int.routines splits and compile routines.",
    )
    add_cli_arguments(parser)
    args = parser.parse_args(argv)
    return run_cli_args(args)


if __name__ == "__main__":
    raise SystemExit(main())
