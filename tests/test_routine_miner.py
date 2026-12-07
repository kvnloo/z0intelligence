from __future__ import annotations

import json
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from z0int import routine_miner as rm
from z0int.routines import CompileConfig, RoutineRegistry, _main as routines_main, evaluate_rule


def _create_full_schema(conn: sqlite3.Connection, *, user_version: int = 209) -> None:
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            project TEXT NOT NULL DEFAULT '',
            agent TEXT NOT NULL DEFAULT 'claude',
            first_message TEXT,
            started_at TEXT,
            ended_at TEXT,
            relationship_type TEXT NOT NULL DEFAULT '',
            has_tool_calls INTEGER NOT NULL DEFAULT 1,
            deleted_at TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL DEFAULT '',
            thinking_text TEXT NOT NULL DEFAULT '',
            output_tokens INTEGER NOT NULL DEFAULT 0,
            context_tokens INTEGER NOT NULL DEFAULT 0,
            UNIQUE(session_id, ordinal)
        );
        CREATE TABLE tool_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id INTEGER NOT NULL,
            session_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT '',
            input_json TEXT,
            result_content_length INTEGER,
            result_content TEXT,
            file_path TEXT,
            call_index INTEGER DEFAULT 0
        );
        CREATE TABLE tool_result_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            tool_call_message_ordinal INTEGER NOT NULL,
            call_index INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'tool_result',
            status TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            event_index INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute(f"PRAGMA user_version = {int(user_version)}")


def _insert_session(
    conn: sqlite3.Connection,
    *,
    sid: str,
    agent: str,
    started_at: str,
    steps: list[dict],
    project: str = "demo-proj",
    first_message: str = "hello",
    relationship_type: str = "",
) -> None:
    conn.execute(
        "INSERT INTO sessions (id, project, agent, first_message, started_at, relationship_type, has_tool_calls) "
        "VALUES (?, ?, ?, ?, ?, ?, 1)",
        (sid, project, agent, first_message, started_at, relationship_type),
    )
    msg_id_by_ord: dict[int, int] = {}
    for step in steps:
        ordinal = int(step["ordinal"])
        if ordinal not in msg_id_by_ord:
            cur = conn.execute(
                "INSERT INTO messages (session_id, ordinal, role, content, thinking_text, output_tokens, context_tokens) "
                "VALUES (?, ?, 'assistant', ?, ?, ?, ?)",
                (
                    sid,
                    ordinal,
                    step.get("msg_content", "assistant secret prose"),
                    step.get("thinking_text", "private thinking"),
                    int(step.get("output_tokens", 200)),
                    int(step.get("context_tokens", 10000)),
                ),
            )
            msg_id_by_ord[ordinal] = int(cur.lastrowid)
        mid = msg_id_by_ord[ordinal]
        cidx = int(step.get("call_index", 0))
        conn.execute(
            "INSERT INTO tool_calls "
            "(message_id, session_id, tool_name, category, input_json, result_content_length, result_content, file_path, call_index) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mid,
                sid,
                step["tool_name"],
                step.get("category", ""),
                step.get("input_json"),
                step.get("result_len", 120),
                step.get("result_content"),
                step.get("file_path"),
                cidx,
            ),
        )
        if "status" in step and step["status"] is not None:
            conn.execute(
                "INSERT INTO tool_result_events "
                "(session_id, tool_call_message_ordinal, call_index, source, status, content, event_index) "
                "VALUES (?, ?, ?, 'tool_result', ?, ?, 0)",
                (
                    sid,
                    ordinal,
                    cidx,
                    step["status"],
                    step.get("event_content", "tool result secret text"),
                ),
            )


def _build_workflow_db(path: Path, *, n_sessions: int = 20, drift_future: bool = False) -> Path:
    """Create a synthetic multi-session AgentsView DB with crisp learnable routines."""
    conn = sqlite3.connect(path)
    _create_full_schema(conn, user_version=209)
    base = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    # Chronological splits on 20 sessions: train=0..9, dev=10..13, sealed=14..17, future=18..19 (or 30 -> 3 future)
    future_start = int(n_sessions * 0.90)
    for i in range(n_sessions):
        ts = (base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        in_future = i >= future_start
        steps: list[dict] = []
        ordinal = 1

        # Pattern 1: WebFetch loop -> errors repeatedly (L2 BREAK_LOOP) and repeats WEB (L0 next_tool_family).
        # If drift_future=True, in future sessions WebFetch switches to READ and succeeds -> triggers demotion!
        if drift_future and in_future:
            steps.extend(
                [
                    {"ordinal": ordinal, "tool_name": "WebFetch", "category": "Tool", "status": "errored", "output_tokens": 300},
                    {"ordinal": ordinal + 1, "tool_name": "Read", "category": "Read", "status": "", "output_tokens": 300},
                    {"ordinal": ordinal + 2, "tool_name": "WebFetch", "category": "Tool", "status": "errored", "output_tokens": 300},
                    {"ordinal": ordinal + 3, "tool_name": "Read", "category": "Read", "status": "", "output_tokens": 300},
                    {"ordinal": ordinal + 4, "tool_name": "WebFetch", "category": "Tool", "status": "errored", "output_tokens": 300},
                    {"ordinal": ordinal + 5, "tool_name": "Read", "category": "Read", "status": "", "output_tokens": 300},
                    {"ordinal": ordinal + 6, "tool_name": "WebFetch", "category": "Tool", "status": "errored", "output_tokens": 300},
                    {"ordinal": ordinal + 7, "tool_name": "Read", "category": "Read", "status": "", "output_tokens": 300},
                ]
            )
            ordinal += 8
        else:
            for k in range(5):
                steps.append(
                    {
                        "ordinal": ordinal + k,
                        "tool_name": "WebFetch",
                        "category": "Tool",
                        "status": "errored",
                        "output_tokens": 300,
                        "context_tokens": 20000,
                    }
                )
            ordinal += 5

        # Pattern 2: Clean multi-Edit batch on the same file -> Edit continues cleanly (CONTINUE)
        # followed by a passing Bash check (VERIFY_PASS), plus a contrasting single-Edit different-file -> Bash fail.
        steps.extend(
            [
                # Two edits in ONE assistant turn (same ordinal, call_index 0 and 1) to test token deduplication!
                {"ordinal": ordinal, "call_index": 0, "tool_name": "Edit", "category": "Edit", "status": "", "file_path": "/secret/repo/a.py", "output_tokens": 400, "context_tokens": 25000},
                {"ordinal": ordinal, "call_index": 1, "tool_name": "Edit", "category": "Edit", "status": "", "file_path": "/secret/repo/a.py", "output_tokens": 400, "context_tokens": 25000},
                {"ordinal": ordinal + 1, "tool_name": "Edit", "category": "Edit", "status": "", "file_path": "/secret/repo/a.py", "output_tokens": 400, "context_tokens": 25000},
                {"ordinal": ordinal + 2, "tool_name": "Edit", "category": "Edit", "status": "", "file_path": "/secret/repo/a.py", "output_tokens": 400, "context_tokens": 25000},
                {"ordinal": ordinal + 3, "tool_name": "Bash", "category": "Bash", "status": "", "output_tokens": 250, "context_tokens": 26000},
            ]
        )
        ordinal += 4

        # Pattern 3: Background variety (Read -> Grep -> Bash(errored) -> Read -> Write -> Bash(errored))
        # so global priors stay well below 0.95 and rules earn real >=2-sigma lift.
        steps.extend(
            [
                {"ordinal": ordinal, "tool_name": "Read", "category": "Read", "status": "", "file_path": "/secret/repo/b.py", "output_tokens": 150},
                {"ordinal": ordinal + 1, "tool_name": "Grep", "category": "Grep", "status": "", "output_tokens": 150},
                {"ordinal": ordinal + 2, "tool_name": "Bash", "category": "Bash", "status": "errored", "output_tokens": 150},
                {"ordinal": ordinal + 3, "tool_name": "Read", "category": "Read", "status": "", "file_path": "/secret/repo/c.py", "output_tokens": 150},
                {"ordinal": ordinal + 4, "tool_name": "Write", "category": "Write", "status": "", "file_path": "/secret/repo/d.py", "output_tokens": 150},
                {"ordinal": ordinal + 5, "tool_name": "Bash", "category": "Bash", "status": "errored", "output_tokens": 150},
            ]
        )
        _insert_session(
            conn,
            sid=f"claude:RAW_SESSION_ID_CANARY_{i:03d}",
            agent="claude",
            started_at=ts,
            steps=steps,
            project="TOP_SECRET_PROJECT_NAME",
            first_message="CANARY_SECRET_PROMPT_sk-1234567890",
        )
    conn.commit()
    conn.close()
    return path


def test_chronological_session_splits_zero_leakage(tmp_path: Path) -> None:
    db = _build_workflow_db(tmp_path / "sessions.db", n_sessions=20)
    ds = rm.mine_agentsview_dataset(
        db,
        config=rm.MineConfig(since_days=None, max_sessions=100),
    )
    assert ds.status == "ok"
    assert ds.sessions_total == 20
    assert ds.sessions_with_sequences == 20
    assert ds.split_session_counts == {"train": 10, "dev": 4, "sealed": 4, "future": 2}

    # Verify strict temporal monotonicity across split time bounds.
    bounds = ds.split_time_bounds
    assert bounds["train"]["max_started_at"] < bounds["dev"]["min_started_at"]
    assert bounds["dev"]["max_started_at"] < bounds["sealed"]["min_started_at"]
    assert bounds["sealed"]["max_started_at"] < bounds["future"]["min_started_at"]

    # Verify zero session overlap across any pair of splits in every capability.
    for cap, rows in ds.rows_by_capability.items():
        by_split: dict[str, set[str]] = {"train": set(), "dev": set(), "sealed": set(), "future": set()}
        for row in rows:
            by_split[row["split"]].add(row["session_id"])
        splits = list(by_split.values())
        for a in range(len(splits)):
            for b in range(a + 1, len(splits)):
                assert splits[a].isdisjoint(splits[b]), f"session leakage in {cap}"


def test_assign_session_splits_small_counts_and_validation() -> None:
    small = rm.assign_session_splits(["s1", "s2", "s3", "s4"])
    assert small == {"s1": "train", "s2": "dev", "s3": "sealed", "s4": "future"}
    assert rm.assign_session_splits([]) == {}
    with pytest.raises(ValueError):
        rm.SplitRatios(train=0.5, dev=0.5, sealed=0.5, future=0.0)


def test_evidence_level_honesty_and_missing_telemetry_exclusion(tmp_path: Path) -> None:
    db = tmp_path / "sessions.db"
    conn = sqlite3.connect(db)
    _create_full_schema(conn, user_version=209)
    # Session 1 has NO tool_result_events (status=None): must produce L0 rows, ZERO L2 rows!
    _insert_session(
        conn,
        sid="hermes:no_telemetry",
        agent="hermes",
        started_at="2026-12-01T00:00:00Z",
        steps=[
            {"ordinal": 1, "tool_name": "edit_file", "category": "Edit", "status": None},
            {"ordinal": 2, "tool_name": "terminal", "category": "Bash", "status": None},
            {"ordinal": 3, "tool_name": "read_file", "category": "Read", "status": None},
        ],
    )
    # Session 2 HAS tool_result_events: must produce L0 and L2 rows cleanly!
    _insert_session(
        conn,
        sid="claude:with_telemetry",
        agent="claude",
        started_at="2026-12-02T00:00:00Z",
        steps=[
            {"ordinal": 1, "tool_name": "Edit", "category": "Edit", "status": ""},
            {"ordinal": 2, "tool_name": "Bash", "category": "Bash", "status": "errored"},
            {"ordinal": 3, "tool_name": "Read", "category": "Read", "status": ""},
        ],
    )
    conn.commit()
    conn.close()

    ds = rm.mine_agentsview_dataset(db, config=rm.MineConfig(since_days=None))
    assert ds.status == "ok"

    no_tel_key = rm.anonymize_session_id("hermes:no_telemetry")
    with_tel_key = rm.anonymize_session_id("claude:with_telemetry")

    next_rows = ds.rows_by_capability[rm.CAPABILITY_NEXT_TOOL_FAMILY]
    assert all(r["evidence_level"] == "L0_imitation" for r in next_rows)
    assert any(r["session_id"] == no_tel_key for r in next_rows)

    loop_rows = ds.rows_by_capability[rm.CAPABILITY_LOOP_BREAK]
    assert all(r["evidence_level"] == "L2_outcome" for r in loop_rows)
    assert all(r["session_id"] == with_tel_key for r in loop_rows)
    assert [r["target"] for r in loop_rows] == ["BREAK_LOOP", "CONTINUE"]

    ver_rows = ds.rows_by_capability[rm.CAPABILITY_NEEDS_VERIFICATION]
    assert all(r["evidence_level"] == "L2_outcome" for r in ver_rows)
    assert all(r["session_id"] == with_tel_key for r in ver_rows)
    assert [r["target"] for r in ver_rows] == ["VERIFY_FAIL"]


def test_end_to_end_mine_compile_credit_offload_and_drift(tmp_path: Path) -> None:
    db_stable = _build_workflow_db(tmp_path / "stable.db", n_sessions=30, drift_future=False)
    ccfg = CompileConfig(
        precision_floor=0.95,
        min_train_matches=15,
        min_dev_matches=6,
        min_sealed_matches=6,
        min_sessions=3,
    )
    summary, registry, dataset = rm.mine_and_compile(
        db_stable,
        mine_config=rm.MineConfig(since_days=None, max_sessions=100),
        compile_config=ccfg,
        min_future_matches=6,
        min_future_sessions=3,
    )
    assert summary["status"] == "ok"
    assert dataset.sessions_with_sequences == 30

    # L0 coding.next_tool_family promotes deterministic rules (e.g. WebFetch -> WEB)
    next_cap = summary["capabilities"][rm.CAPABILITY_NEXT_TOOL_FAMILY]
    assert next_cap["evidence_level"] == "L0_imitation"
    assert next_cap["promoted"] >= 1
    assert next_cap["demoted_on_future"] == 0
    assert next_cap["sealed_offload"]["combined_precision"] >= 0.95
    assert next_cap["sealed_offload"]["row_offload_coverage"] > 0.0
    assert next_cap["sealed_offload"]["projected_any_step_output_tokens"] > 0

    # L2 coding.loop_break promotes outcome-grounded BREAK_LOOP & CONTINUE routines
    loop_cap = summary["capabilities"][rm.CAPABILITY_LOOP_BREAK]
    assert loop_cap["evidence_level"] == "L2_outcome"
    assert loop_cap["promoted"] >= 1
    assert any(r["output"] == "BREAK_LOOP" for r in loop_cap["promoted_rules"])
    assert loop_cap["sealed_offload"]["combined_precision"] >= 0.95

    # L2 coding.needs_verification promotes outcome-grounded verification rules
    ver_cap = summary["capabilities"][rm.CAPABILITY_NEEDS_VERIFICATION]
    assert ver_cap["evidence_level"] == "L2_outcome"
    assert ver_cap["promoted"] >= 1
    assert any(r["output"] == "VERIFY_PASS" for r in ver_cap["promoted_rules"])

    # Verify registry actually decides deterministically on a real sealed WebFetch-loop structural state
    break_sample = next(
        r["features"]
        for r in dataset.rows_by_capability[rm.CAPABILITY_LOOP_BREAK]
        if r["split"] == "sealed" and r["features"]["prev_tool_1"] == "web_fetch" and r["target"] == "BREAK_LOOP"
    )
    hit = registry.decide(rm.CAPABILITY_LOOP_BREAK, break_sample)
    assert hit.matched and hit.output == "BREAK_LOOP"
    miss = registry.decide(rm.CAPABILITY_LOOP_BREAK, {"agent": "unknown", "prev_tool_1": "other"})
    assert not miss.matched and miss.reason == "fallback_to_specialist"

    # Now test real future drift demotion when future WebFetch behavior flips across >=3 independent sessions!
    db_drift = _build_workflow_db(tmp_path / "drift.db", n_sessions=30, drift_future=True)
    drift_summary, _, _ = rm.mine_and_compile(
        db_drift,
        mine_config=rm.MineConfig(since_days=None, max_sessions=100),
        compile_config=ccfg,
        min_future_matches=6,
        min_future_sessions=3,
    )
    drift_loop = drift_summary["capabilities"][rm.CAPABILITY_LOOP_BREAK]
    assert drift_loop["demoted_on_future"] >= 1
    assert any(r["output"] == "BREAK_LOOP" and r["status"] == "demoted" for r in drift_loop["demoted_rules"])


def test_turn_token_deduplication_in_evaluate_offload() -> None:
    from z0int.routines import LiteralPredicate, RoutineCandidate, RoutineRule

    cand = RoutineCandidate(
        capability_id=rm.CAPABILITY_NEXT_TOOL_FAMILY,
        rule=RoutineRule((LiteralPredicate("prev_category", "eq", "EDIT"),)),
        output="EDIT",
        source_specialist="test",
        source_generation=0,
        evidence_level="L0_imitation",
        precision_floor=0.95,
        min_sessions=1,
        status="promoted",
    )
    reg = RoutineRegistry([cand])
    # Two tool steps in the SAME assistant turn (ordinal=5) with output_tokens=400 must NOT double-count to 800!
    rows = [
        {"capability_id": rm.CAPABILITY_NEXT_TOOL_FAMILY, "split": "sealed", "session_id": "sess-1", "features": {"prev_category": "EDIT"}, "target": "EDIT", "evidence_level": "L0_imitation"},
        {"capability_id": rm.CAPABILITY_NEXT_TOOL_FAMILY, "split": "sealed", "session_id": "sess-1", "features": {"prev_category": "EDIT"}, "target": "EDIT", "evidence_level": "L0_imitation"},
        # Partially matched turn (ordinal=6): 1 step matches, 1 step misses -> any_step=True, full_turn=False
        {"capability_id": rm.CAPABILITY_NEXT_TOOL_FAMILY, "split": "sealed", "session_id": "sess-1", "features": {"prev_category": "EDIT"}, "target": "EDIT", "evidence_level": "L0_imitation"},
        {"capability_id": rm.CAPABILITY_NEXT_TOOL_FAMILY, "split": "sealed", "session_id": "sess-1", "features": {"prev_category": "READ"}, "target": "SHELL", "evidence_level": "L0_imitation"},
    ]
    meta = [
        rm.RowTurnMeta("sess-1", 5, 400, 10000),
        rm.RowTurnMeta("sess-1", 5, 400, 10000),
        rm.RowTurnMeta("sess-1", 6, 300, 12000),
        rm.RowTurnMeta("sess-1", 6, 300, 12000),
    ]
    off = rm.evaluate_offload(reg, rm.CAPABILITY_NEXT_TOOL_FAMILY, rows, meta, split="sealed")
    assert off["total_turns"] == 2
    assert off["full_turn_offload_turns"] == 1
    assert off["any_step_matched_turns"] == 2
    assert off["total_output_tokens"] == 700
    assert off["projected_full_turn_output_tokens"] == 400
    assert off["projected_any_step_output_tokens"] == 700


def test_privacy_zero_raw_text_paths_or_secrets_and_0600_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "sessions.db"
    conn = sqlite3.connect(db)
    _create_full_schema(conn, user_version=209)
    canaries = [
        "CANARY_SECRET_PROMPT_sk-9999999",
        "TOP_SECRET_PROJECT_CANARY",
        "RAW_SESSION_ID_CANARY",
        "/Users/private/secret_repo/passwords.py",
        "CANARY_ASSISTANT_PROSE",
        "CANARY_THINKING_PROSE",
        "CANARY_INPUT_JSON_TOKEN",
        "CANARY_RESULT_CONTENT_TOKEN",
        "CANARY_EVENT_CONTENT_TOKEN",
    ]
    _insert_session(
        conn,
        sid="claude:RAW_SESSION_ID_CANARY",
        agent="claude",
        started_at="2026-12-01T12:00:00Z",
        project="TOP_SECRET_PROJECT_CANARY",
        first_message="CANARY_SECRET_PROMPT_sk-9999999",
        steps=[
            {
                "ordinal": 1,
                "tool_name": "Edit",
                "category": "Edit",
                "status": "",
                "file_path": "/Users/private/secret_repo/passwords.py",
                "msg_content": "CANARY_ASSISTANT_PROSE",
                "thinking_text": "CANARY_THINKING_PROSE",
                "input_json": '{"secret":"CANARY_INPUT_JSON_TOKEN"}',
                "result_content": "CANARY_RESULT_CONTENT_TOKEN",
                "event_content": "CANARY_EVENT_CONTENT_TOKEN",
            },
            {
                "ordinal": 2,
                "tool_name": "Edit",
                "category": "Edit",
                "status": "",
                "file_path": "/Users/private/secret_repo/passwords.py",
                "msg_content": "CANARY_ASSISTANT_PROSE",
                "thinking_text": "CANARY_THINKING_PROSE",
                "input_json": '{"secret":"CANARY_INPUT_JSON_TOKEN"}',
                "result_content": "CANARY_RESULT_CONTENT_TOKEN",
                "event_content": "CANARY_EVENT_CONTENT_TOKEN",
            },
            {
                "ordinal": 3,
                "tool_name": "Bash",
                "category": "Bash",
                "status": "",
                "file_path": "/Users/private/secret_repo/passwords.py",
                "msg_content": "CANARY_ASSISTANT_PROSE",
            },
        ],
    )
    conn.commit()
    conn.close()

    out_ds = tmp_path / "out" / "dataset.jsonl"
    out_reg = tmp_path / "out" / "registry.jsonl"
    out_sum = tmp_path / "out" / "summary.json"

    rc = rm.main(
        [
            "--db",
            str(db),
            "--days",
            "0",
            "--output-dataset",
            str(out_ds),
            "--output-registry",
            str(out_reg),
            "--output-summary",
            str(out_sum),
        ]
    )
    assert rc == 0
    stdout = capsys.readouterr().out

    # Check 0600 permissions on all written private outputs.
    for artifact in (out_ds, out_reg, out_sum):
        assert artifact.is_file()
        assert stat.S_IMODE(artifact.stat().st_mode) == 0o600

    all_text = "\n".join([stdout, out_ds.read_text("utf-8"), out_reg.read_text("utf-8"), out_sum.read_text("utf-8")])
    for canary in canaries:
        assert canary not in all_text, f"privacy leak detected: {canary}"

    # Confirm same_file_repeat and has_file_target were still extracted accurately from in-memory comparison!
    rows = [json.loads(line) for line in out_ds.read_text("utf-8").splitlines() if line.strip()]
    next_rows = [r for r in rows if r["capability_id"] == rm.CAPABILITY_NEXT_TOOL_FAMILY]
    assert len(next_rows) == 2
    assert next_rows[0]["features"]["has_file_target"] is True
    assert next_rows[0]["features"]["same_file_repeat"] is False
    assert next_rows[1]["features"]["same_file_repeat"] is True


def test_missing_empty_unsupported_and_minimal_v113_db_handling(tmp_path: Path) -> None:
    # 1. Missing DB
    summary, reg, ds = rm.mine_and_compile(tmp_path / "does_not_exist.db")
    assert summary["status"] == "unavailable"
    assert summary["reason"] == "missing"
    assert reg.candidates == ()
    assert ds.all_rows() == []

    # 2. Unsupported schema version (75)
    bad_db = tmp_path / "bad.db"
    conn = sqlite3.connect(bad_db)
    _create_full_schema(conn, user_version=75)
    conn.commit()
    conn.close()
    summary2, _, _ = rm.mine_and_compile(bad_db)
    assert summary2["status"] == "unavailable"
    assert summary2["reason"] == "schema"

    # 3. Empty DB (supported version 209, 0 sessions)
    empty_db = tmp_path / "empty.db"
    conn = sqlite3.connect(empty_db)
    _create_full_schema(conn, user_version=209)
    conn.commit()
    conn.close()
    summary3, _, _ = rm.mine_and_compile(empty_db)
    assert summary3["status"] == "empty"
    assert summary3["sessions_total"] == 0

    # 4. Minimal legacy v113 schema (no tool_result_events, no has_tool_calls, no deleted_at)
    min_db = tmp_path / "minimal_v113.db"
    conn = sqlite3.connect(min_db)
    conn.executescript(
        """
        CREATE TABLE sessions (id TEXT PRIMARY KEY, agent TEXT, started_at TEXT);
        CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, ordinal INTEGER, role TEXT);
        CREATE TABLE tool_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER, session_id TEXT, tool_name TEXT, category TEXT);
        PRAGMA user_version = 113;
        """
    )
    conn.execute("INSERT INTO sessions VALUES ('s1', 'claude', '2026-12-01T00:00:00Z')")
    conn.execute("INSERT INTO messages (session_id, ordinal, role) VALUES ('s1', 1, 'assistant'), ('s1', 2, 'assistant')")
    conn.execute("INSERT INTO tool_calls (message_id, session_id, tool_name, category) VALUES (1, 's1', 'Read', 'Read'), (2, 's1', 'Edit', 'Edit')")
    conn.commit()
    conn.close()

    ds4 = rm.mine_agentsview_dataset(min_db, config=rm.MineConfig(since_days=None))
    assert ds4.status == "ok"
    assert len(ds4.rows_by_capability[rm.CAPABILITY_NEXT_TOOL_FAMILY]) == 1
    assert ds4.rows_by_capability[rm.CAPABILITY_LOOP_BREAK] == []
    assert ds4.rows_by_capability[rm.CAPABILITY_NEEDS_VERIFICATION] == []


def test_routines_cli_mine_agentsview_subcommand_and_apply_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = _build_workflow_db(tmp_path / "sessions.db", n_sessions=20)
    reg_path = tmp_path / "registry.jsonl"
    rc = routines_main(
        [
            "mine-agentsview",
            "--db",
            str(db),
            "--days",
            "0",
            "--min-train-matches",
            "10",
            "--min-dev-matches",
            "4",
            "--min-sealed-matches",
            "4",
            "--min-sessions",
            "3",
            "--output-registry",
            str(reg_path),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == rm.SCHEMA_SUMMARY
    assert payload["status"] == "ok"
    assert payload["totals"]["promoted"] >= 1
    assert reg_path.is_file()

    # Round-trip the compiled registry through `python -m z0int.routines apply`!
    ds = rm.mine_agentsview_dataset(db, config=rm.MineConfig(since_days=None))
    sample_feats = next(
        r["features"]
        for r in ds.rows_by_capability[rm.CAPABILITY_LOOP_BREAK]
        if r["split"] == "sealed" and r["features"]["prev_tool_1"] == "web_fetch" and r["target"] == "BREAK_LOOP"
    )
    rc2 = routines_main(
        [
            "apply",
            "--registry",
            str(reg_path),
            "--capability",
            rm.CAPABILITY_LOOP_BREAK,
            "--features",
            json.dumps(sample_feats),
        ]
    )
    assert rc2 == 0
    decision = json.loads(capsys.readouterr().out)
    assert decision["matched"] is True
    assert decision["output"] == "BREAK_LOOP"


def test_bitmask_mine_routines_matches_evaluate_rule_metrics(tmp_path: Path) -> None:
    """Confirm bitmask-accelerated mine_routines matches exact evaluate_rule metrics."""
    db = _build_workflow_db(tmp_path / "sessions.db", n_sessions=20)
    ds = rm.mine_agentsview_dataset(db, config=rm.MineConfig(since_days=None))
    rows = ds.rows_by_capability[rm.CAPABILITY_LOOP_BREAK]
    cfg = CompileConfig(
        precision_floor=0.95,
        min_train_matches=10,
        min_dev_matches=4,
        min_sealed_matches=4,
        min_sessions=3,
    )
    from z0int.routines import mine_routines

    discovered = mine_routines(
        rows,
        capability_id=rm.CAPABILITY_LOOP_BREAK,
        source_specialist="test",
        evidence_level="L2_outcome",
        config=cfg,
    )
    assert discovered
    for cand in discovered:
        tr_ref = evaluate_rule(rows, rule=cand.rule, output=cand.output, split="train")
        dv_ref = evaluate_rule(rows, rule=cand.rule, output=cand.output, split="dev")
        assert cand.train == tr_ref
        assert cand.dev == dv_ref
