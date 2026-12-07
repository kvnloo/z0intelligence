"""Phase 0: Read-only local store joiner for SynergyBayes.

Joins Kevin's live local telemetry stores into one private 0600 SQLite database
(`~/.local/state/z0int/synergy_model.db`) without persisting raw private text, prompts,
messages, or file paths. Every source is strictly optional and read-only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .skills import infer_skills, normalize_lane

SCHEMA_VERSION = "z0int.synergy_episodes.v1"
DEFAULT_DB_PATH = Path.home() / ".local/state/z0int/synergy_model.db"

GAP_PATTERNS = re.compile(
    r"could(?:n't| not)\s+(?:explain|re-?derive|recall)|stuck on|blanked on|confused about|gap:",
    re.I,
)
EXPLAIN_PATTERNS = re.compile(r"explain(?:ed|-back)|re-?derived|feynman|pretest|mental model", re.I)


def _hash_id(prefix: str, *parts: Any) -> str:
    h = hashlib.blake2b("|".join(str(p) for p in parts).encode("utf-8"), digest_size=8).hexdigest()
    return f"{prefix}-{h}"


def _parse_ts(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        if f > 1e12:
            f /= 1000.0  # ms -> s
        return f if f > 1e8 else None
    if isinstance(val, str) and val.strip():
        s = val.strip()
        try:
            return _parse_ts(float(s))
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
        except ValueError:
            try:
                return datetime.strptime(s[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                return None
    return None


@dataclass
class Episode:
    episode_id: str
    ts: float
    source: str
    lane: str
    skill_ids: tuple[str, ...]
    synergy_mode: str        # delegate_auto | co_build_scaffold | feynman_struggle_first | spaced_rederive | cheap_probe
    window_state: str        # peak | trough | wind_down | asleep | unknown
    o14_cost: float
    human_min: float
    exec_ok: int | None      # 0 | 1 | None
    verified_ok: int | None  # 0 | 1 | None
    rederive_ok: int | None  # 0 | 1 | None
    friction_type: str       # none | agent_defect | human_gap | ux_friction
    ns_delta: float          # realized normalized North-Star delta in [-1, 1]
    evidence_tier: str       # gold | execution | proxy | self_report


@dataclass
class SkillObservation:
    obs_id: str
    ts: float
    skill_id: str
    source: str
    difficulty: float
    outcome: int             # 0 | 1
    evidence_tier: str


class EpisodeStore:
    """Private 0600 SQLite store for SynergyBayes episodes and skill observations."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH):
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS episodes (
                    episode_id    TEXT PRIMARY KEY,
                    ts            REAL NOT NULL,
                    source        TEXT NOT NULL,
                    lane          TEXT NOT NULL,
                    skill_ids     TEXT NOT NULL,
                    synergy_mode  TEXT NOT NULL,
                    window_state  TEXT NOT NULL,
                    o14_cost      REAL NOT NULL,
                    human_min     REAL NOT NULL,
                    exec_ok       INTEGER,
                    verified_ok   INTEGER,
                    rederive_ok   INTEGER,
                    friction_type TEXT NOT NULL,
                    ns_delta      REAL NOT NULL,
                    evidence_tier TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_episodes_ts ON episodes(ts);
                CREATE INDEX IF NOT EXISTS idx_episodes_lane ON episodes(lane);

                CREATE TABLE IF NOT EXISTS skill_observations (
                    obs_id        TEXT PRIMARY KEY,
                    ts            REAL NOT NULL,
                    skill_id      TEXT NOT NULL,
                    source        TEXT NOT NULL,
                    difficulty    REAL NOT NULL,
                    outcome       INTEGER NOT NULL,
                    evidence_tier TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_skill_obs_ts ON skill_observations(skill_id, ts);

                CREATE TABLE IF NOT EXISTS sync_meta (
                    source        TEXT PRIMARY KEY,
                    last_sync_ts  REAL NOT NULL,
                    rows_seen     INTEGER NOT NULL,
                    status        TEXT NOT NULL
                );
                """
            )
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def upsert_episodes(self, items: list[Episode]) -> int:
        if not items:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO episodes (
                    episode_id, ts, source, lane, skill_ids, synergy_mode, window_state,
                    o14_cost, human_min, exec_ok, verified_ok, rederive_ok,
                    friction_type, ns_delta, evidence_tier
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        e.episode_id, float(e.ts), e.source, e.lane, json.dumps(list(e.skill_ids)),
                        e.synergy_mode, e.window_state, float(e.o14_cost), float(e.human_min),
                        e.exec_ok, e.verified_ok, e.rederive_ok, e.friction_type, float(e.ns_delta), e.evidence_tier,
                    )
                    for e in items
                ],
            )
        return len(items)

    def upsert_skill_observations(self, items: list[SkillObservation]) -> int:
        if not items:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO skill_observations (
                    obs_id, ts, skill_id, source, difficulty, outcome, evidence_tier
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (o.obs_id, float(o.ts), o.skill_id, o.source, float(o.difficulty), int(o.outcome), o.evidence_tier)
                    for o in items
                ],
            )
        return len(items)

    def record_sync(self, source: str, rows_seen: int, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO sync_meta (source, last_sync_ts, rows_seen, status) VALUES (?, ?, ?, ?)",
                (source, time.time(), int(rows_seen), status),
            )

    def load_episodes(self, limit: int | None = None) -> list[Episode]:
        q = "SELECT * FROM episodes ORDER BY ts ASC, episode_id ASC"
        params: tuple[Any, ...] = ()
        if limit is not None:
            q = "SELECT * FROM (SELECT * FROM episodes ORDER BY ts DESC, episode_id DESC LIMIT ?) ORDER BY ts ASC, episode_id ASC"
            params = (int(limit),)
        with self._connect() as conn:
            rows = conn.execute(q, params).fetchall()
        out: list[Episode] = []
        for r in rows:
            try:
                sk = tuple(json.loads(r["skill_ids"]))
            except (TypeError, ValueError):
                sk = ()
            out.append(
                Episode(
                    episode_id=r["episode_id"], ts=float(r["ts"]), source=r["source"], lane=r["lane"],
                    skill_ids=sk, synergy_mode=r["synergy_mode"], window_state=r["window_state"],
                    o14_cost=float(r["o14_cost"]), human_min=float(r["human_min"]),
                    exec_ok=r["exec_ok"], verified_ok=r["verified_ok"], rederive_ok=r["rederive_ok"],
                    friction_type=r["friction_type"], ns_delta=float(r["ns_delta"]), evidence_tier=r["evidence_tier"],
                )
            )
        return out

    def load_skill_observations(self) -> list[SkillObservation]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM skill_observations ORDER BY ts ASC, obs_id ASC").fetchall()
        return [
            SkillObservation(
                obs_id=r["obs_id"], ts=float(r["ts"]), skill_id=r["skill_id"], source=r["source"],
                difficulty=float(r["difficulty"]), outcome=int(r["outcome"]), evidence_tier=r["evidence_tier"],
            )
            for r in rows
        ]

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            n_ep = conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
            n_obs = conn.execute("SELECT COUNT(*) FROM skill_observations").fetchone()[0]
            by_src = {r[0]: r[1] for r in conn.execute("SELECT source, COUNT(*) FROM episodes GROUP BY source").fetchall()}
            by_lane = {r[0]: r[1] for r in conn.execute("SELECT lane, COUNT(*) FROM episodes GROUP BY lane").fetchall()}
            meta = {
                r["source"]: {"last_sync_ts": r["last_sync_ts"], "rows_seen": r["rows_seen"], "status": r["status"]}
                for r in conn.execute("SELECT * FROM sync_meta").fetchall()
            }
        return {
            "schema": SCHEMA_VERSION,
            "db_path": str(self.db_path),
            "episodes": n_ep,
            "skill_observations": n_obs,
            "by_source": by_src,
            "by_lane": by_lane,
            "sync_meta": meta,
        }


# --- Read-only ingestors ------------------------------------------------------------------------------------------
def _read_jsonl(path: Path, max_lines: int = 50000) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except OSError:
        return []
    return out[-max_lines:]


def _infer_window_from_ts(ts: float, sleep_intervals: list[tuple[float, float]]) -> str:
    for start, end in sleep_intervals:
        if start <= ts <= end:
            return "asleep"
    # Local hour fallback only when event-driven bio state is unavailable (marked approximate)
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
    h = dt.hour
    if 8 <= h < 13:
        return "peak"
    if 13 <= h < 18:
        return "trough"
    if 18 <= h < 23:
        return "wind_down"
    return "unknown"


def _load_sleep_intervals(limitless_dir: Path) -> list[tuple[float, float]]:
    intervals: list[tuple[float, float]] = []
    for row in _read_jsonl(limitless_dir / "sleep.jsonl", max_lines=500):
        s, e = _parse_ts(row.get("start")), _parse_ts(row.get("end"))
        if s and e and e > s:
            intervals.append((s, e))
    return intervals


def ingest_northstar(events_path: Path, sleep_intervals: list[tuple[float, float]]) -> tuple[list[Episode], list[SkillObservation]]:
    rows = _read_jsonl(events_path, max_lines=25000)
    eps: list[Episode] = []
    obs: list[SkillObservation] = []
    for idx, r in enumerate(rows):
        ts = _parse_ts(r.get("ts"))
        ev = str(r.get("event") or "")
        if ts is None or ev not in ("kanban_task_completed", "kanban_task_blocked", "on_session_end", "owner_turn"):
            continue
        profile = str(r.get("profile") or r.get("assignee") or "")
        board = str(r.get("board") or "")
        lane = normalize_lane(board if board and board != "default" else profile)
        verdict = r.get("verdict") if isinstance(r.get("verdict"), dict) else {}
        reason_text = str(r.get("reason") or "")
        skills = tuple(infer_skills(f"{profile} {board} {reason_text[:120]}", lane))
        win = _infer_window_from_ts(ts, sleep_intervals)
        ep_id = _hash_id("ns", ev, r.get("task_id") or r.get("session_id") or idx, int(ts))

        if ev == "kanban_task_completed":
            v_flag = verdict.get("verified") if "verified" in verdict else r.get("verified")
            contra_raw = verdict.get("contradicted") if "contradicted" in verdict else r.get("contradicted")
            is_contra = bool(contra_raw)
            ver_ok = 1 if (v_flag is True and not is_contra) else (0 if (v_flag is False or is_contra) else None)
            fric = "agent_defect" if (is_contra or ver_ok == 0) else "none"
            delta = 1.0 if ver_ok == 1 else (-0.25 if is_contra else 0.15)
            eps.append(Episode(ep_id, ts, "northstar", lane, skills, "delegate_auto", win, 1.5, 1.0, 1, ver_ok, None, fric, delta, "gold" if ver_ok is not None else "execution"))
            if ver_ok is not None:
                for sk in skills[:1]:
                    obs.append(SkillObservation(_hash_id("obs-ns", ep_id, sk), ts, sk, "northstar", 0.2, ver_ok, "gold"))
        elif ev == "kanban_task_blocked":
            needs_k = bool(verdict.get("needs_kevin") or r.get("needs_kevin"))
            fric = "ux_friction" if needs_k else "agent_defect"
            eps.append(Episode(ep_id, ts, "northstar", lane, skills, "delegate_auto", win, 1.0, 3.0 if needs_k else 0.5, 0, 0, None, fric, -0.35, "execution"))
        elif ev == "on_session_end":
            comp = bool(r.get("completed")) and not bool(r.get("failed"))
            plat = str(r.get("platform") or "")
            mode = "co_build_scaffold" if plat in ("gui", "tui", "cli", "telegram", "z0live") else "delegate_auto"
            h_min = 8.0 if mode == "co_build_scaffold" else 0.5
            eps.append(Episode(ep_id, ts, "northstar", lane, skills, mode, win, 1.2, h_min, 1 if comp else 0, None, None, "none" if comp else "agent_defect", 0.2 if comp else -0.2, "execution"))
        elif ev == "owner_turn":
            frust = bool(r.get("frustrated"))
            rep = bool(r.get("repeat_ask"))
            fric = "ux_friction" if (frust or rep) else "none"
            eps.append(Episode(ep_id, ts, "northstar", lane, skills, "co_build_scaffold", win, 1.0, 5.0, 1, None, None, fric, -0.4 if (frust or rep) else 0.25, "proxy"))
    return eps, obs


def ingest_kanban(db_path: Path, sleep_intervals: list[tuple[float, float]], limit: int = 4000) -> tuple[list[Episode], list[SkillObservation]]:
    if not db_path.exists() or db_path.stat().st_size == 0:
        return [], []
    uri = f"file:{db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return [], []
    eps: list[Episode] = []
    obs: list[SkillObservation] = []
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if not {"id", "title", "status", "created_at"}.issubset(cols):
            return [], []
        sel = ["id", "title", "assignee", "status", "created_at", "completed_at", "consecutive_failures"]
        sel = [c for c in sel if c in cols]
        rows = conn.execute(f"SELECT {', '.join(sel)} FROM tasks ORDER BY created_at DESC LIMIT ?", (int(limit),)).fetchall()
        for r in rows:
            status = str(r["status"] or "").lower()
            if status not in ("done", "failed", "blocked", "cancelled"):
                continue
            ts = _parse_ts(r["completed_at"] if "completed_at" in cols and r["completed_at"] else r["created_at"])
            if ts is None:
                continue
            assignee = str(r["assignee"] or "") if "assignee" in cols else ""
            title = str(r["title"] or "")
            lane = normalize_lane(f"{assignee} {title[:120]}")
            skills = tuple(infer_skills(f"{assignee} {title[:160]}", lane))
            fails = int(r["consecutive_failures"] or 0) if "consecutive_failures" in cols else 0
            exec_ok = 1 if status == "done" else 0
            ver_ok = 1 if (status == "done" and fails == 0) else 0
            fric = "none" if ver_ok == 1 else ("ux_friction" if status == "blocked" else "agent_defect")
            win = _infer_window_from_ts(ts, sleep_intervals)
            ep_id = _hash_id("kb", r["id"])
            eps.append(Episode(ep_id, ts, "kanban", lane, skills, "delegate_auto", win, 2.0, 1.5, exec_ok, ver_ok, None, fric, 0.8 if ver_ok else -0.3, "proxy"))
            for sk in skills[:1]:
                obs.append(SkillObservation(_hash_id("obs-kb", ep_id, sk), ts, sk, "kanban", 0.0, ver_ok, "proxy"))
    except sqlite3.Error:
        return [], []
    finally:
        conn.close()
    return eps, obs


def ingest_routing(decisions_path: Path, sleep_intervals: list[tuple[float, float]]) -> list[Episode]:
    rows = _read_jsonl(decisions_path, max_lines=5000)
    eps: list[Episode] = []
    for idx, r in enumerate(rows):
        ts = _parse_ts(r.get("at") or r.get("ts"))
        if ts is None:
            continue
        goal_txt = str(r.get("goal") or r.get("task_type") or "")
        lane = normalize_lane(f"{r.get('lane', '')} {goal_txt[:100]}")
        skills = tuple(infer_skills(f"{r.get('model', '')} {goal_txt[:120]}", lane))
        free_used = bool(r.get("free_used") or r.get("seat") == "free")
        band = str(r.get("band") or "")
        o14 = 0.25 if free_used else (3.5 if "throttle" in band else 1.5)
        mode = "cheap_probe" if free_used else "delegate_auto"
        ep_id = _hash_id("rt", idx, int(ts), r.get("model") or "", r.get("seat") or "")
        eps.append(Episode(ep_id, ts, "routing", lane, skills, mode, _infer_window_from_ts(ts, sleep_intervals), o14, 0.5, 1, None, None, "none", 0.1, "execution"))
    return eps


def ingest_limitless(limitless_dir: Path, sleep_intervals: list[tuple[float, float]]) -> tuple[list[Episode], list[SkillObservation]]:
    eps: list[Episode] = []
    obs: list[SkillObservation] = []
    for idx, r in enumerate(_read_jsonl(limitless_dir / "captures.jsonl", max_lines=5000)):
        ts = _parse_ts(r.get("at") or r.get("ts"))
        if ts is None:
            continue
        text = str(r.get("text") or "")
        kind = str(r.get("kind") or "")
        is_gap = bool(GAP_PATTERNS.search(text)) or kind == "unknown"
        is_explain = bool(EXPLAIN_PATTERNS.search(text)) or kind in ("explain_back", "feynman")
        lane = normalize_lane(text[:120])
        skills = tuple(infer_skills(text[:240], lane))
        win = _infer_window_from_ts(ts, sleep_intervals)
        mode = "feynman_struggle_first" if (is_gap or is_explain) else "co_build_scaffold"
        rederive = 0 if is_gap else (1 if is_explain else None)
        fric = "human_gap" if is_gap else "none"
        ep_id = _hash_id("lim", idx, int(ts), kind)
        eps.append(Episode(ep_id, ts, "limitless", lane, skills, mode, win, 0.1, 4.0, 1, rederive, rederive, fric, 0.6 if rederive == 1 else (0.15 if is_gap else 0.2), "gold" if rederive is not None else "self_report"))
        if rederive is not None:
            for sk in skills[:2]:
                obs.append(SkillObservation(_hash_id("obs-lim", ep_id, sk), ts, sk, "limitless_feynman", 0.3, rederive, "gold"))
    for idx, r in enumerate(_read_jsonl(limitless_dir / "predictions.jsonl", max_lines=2000)):
        ts = _parse_ts(r.get("judged_at") or r.get("at") or r.get("ts"))
        verdict = str(r.get("verdict") or "").lower()
        if ts is None or verdict not in ("supports", "contradicts"):
            continue
        ok = 1 if verdict == "supports" else 0
        text = str(r.get("claim") or r.get("prediction") or "")
        lane = normalize_lane(text[:120])
        skills = tuple(infer_skills(f"prereg {text[:160]}", lane))
        ep_id = _hash_id("lim-pred", idx, int(ts))
        eps.append(Episode(ep_id, ts, "limitless", lane, skills, "feynman_struggle_first", _infer_window_from_ts(ts, sleep_intervals), 0.1, 5.0, 1, ok, ok, "none" if ok else "human_gap", 0.8 if ok else 0.1, "gold"))
        obs.append(SkillObservation(_hash_id("obs-pred", ep_id), ts, "causal_refereeing", "limitless_prediction", 0.4, ok, "gold"))
    return eps, obs


def ingest_functional_sr_outcomes(outcomes_path: Path, sleep_intervals: list[tuple[float, float]]) -> list[Episode]:
    eps: list[Episode] = []
    for idx, r in enumerate(_read_jsonl(outcomes_path, max_lines=10000)):
        ts = _parse_ts(r.get("ts"))
        if ts is None:
            continue
        kind = str(r.get("kind") or "")
        endpoint = str(r.get("endpoint") or "")
        lane = "velocity"
        skills = ("compute_tokenomics_allocation", "deterministic_verifiers")
        win = _infer_window_from_ts(ts, sleep_intervals)
        ep_id = _hash_id("fsr", idx, int(ts), endpoint, kind)
        if kind == "verified" and isinstance(r.get("verified_success"), bool):
            ok = 1 if r["verified_success"] else 0
            eps.append(Episode(ep_id, ts, "functional_sr", lane, skills, "cheap_probe" if "free" in endpoint or "boat" in endpoint else "delegate_auto", win, 0.3, 0.2, 1, ok, None, "none" if ok else "agent_defect", 0.6 if ok else -0.3, "gold"))
        elif kind == "execution":
            ok = 1 if r.get("ok") is True else 0
            eps.append(Episode(ep_id, ts, "functional_sr", lane, skills, "cheap_probe" if "free" in endpoint or "boat" in endpoint else "delegate_auto", win, 0.3, 0.1, ok, None, None, "none" if ok else "agent_defect", 0.1 if ok else -0.2, "execution"))
    return eps


def ingest_anki(anki_path: Path | None, sleep_intervals: list[tuple[float, float]], limit: int = 2000) -> tuple[list[Episode], list[SkillObservation]]:
    if anki_path is None or not anki_path.exists():
        return [], []
    uri = f"file:{anki_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return [], []
    eps: list[Episode] = []
    obs: list[SkillObservation] = []
    try:
        rows = conn.execute("SELECT id, cid, ease FROM revlog WHERE ease > 0 ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        for rid, cid, ease in rows:
            ts = _parse_ts(rid)
            if ts is None:
                continue
            ok = 1 if int(ease) >= 2 else 0
            ep_id = _hash_id("anki", rid, cid)
            eps.append(Episode(ep_id, ts, "anki", "limitless", ("learning_science_transfer",), "spaced_rederive", _infer_window_from_ts(ts, sleep_intervals), 0.0, 0.5, 1, ok, ok, "none" if ok else "human_gap", 0.4 if ok else 0.05, "gold"))
            obs.append(SkillObservation(_hash_id("obs-anki", rid), ts, "learning_science_transfer", "anki_revlog", 0.0, ok, "gold"))
    except sqlite3.Error:
        return [], []
    finally:
        conn.close()
    return eps, obs


def sync_local_stores(
    store: EpisodeStore,
    *,
    northstar_events: Path | None = None,
    kanban_db: Path | None = None,
    routing_decisions: Path | None = None,
    limitless_dir: Path | None = None,
    functional_sr_outcomes: Path | None = None,
    anki_db: Path | None = None,
) -> dict[str, Any]:
    """Read-only sync across Kevin's live local stores into SynergyBayes SQLite."""
    home = Path.home()
    ns_path = northstar_events or (home / ".local/state/northstar/events.jsonl")
    kb_path = kanban_db or (home / ".hermes/kanban.db")
    rt_path = routing_decisions or (home / ".local/state/routing/decisions.jsonl")
    lim_dir = limitless_dir or (home / ".local/state/limitless")
    fsr_path = functional_sr_outcomes or (home / ".local/state/functional-sr/outcomes.jsonl")
    if anki_db is None:
        for cand in (home / "Library/Application Support/Anki2", home / ".local/share/Anki2"):
            found = sorted(cand.glob("*/collection.anki2")) if cand.exists() else []
            if found:
                anki_db = found[0]
                break

    sleep_intervals = _load_sleep_intervals(lim_dir)
    report: dict[str, Any] = {}

    ns_eps, ns_obs = ingest_northstar(ns_path, sleep_intervals)
    store.upsert_episodes(ns_eps)
    store.upsert_skill_observations(ns_obs)
    store.record_sync("northstar", len(ns_eps), "ok" if ns_path.exists() else "missing")
    report["northstar"] = {"episodes": len(ns_eps), "observations": len(ns_obs), "present": ns_path.exists()}

    kb_eps, kb_obs = ingest_kanban(kb_path, sleep_intervals)
    store.upsert_episodes(kb_eps)
    store.upsert_skill_observations(kb_obs)
    store.record_sync("kanban", len(kb_eps), "ok" if kb_path.exists() else "missing")
    report["kanban"] = {"episodes": len(kb_eps), "observations": len(kb_obs), "present": kb_path.exists()}

    rt_eps = ingest_routing(rt_path, sleep_intervals)
    store.upsert_episodes(rt_eps)
    store.record_sync("routing", len(rt_eps), "ok" if rt_path.exists() else "missing")
    report["routing"] = {"episodes": len(rt_eps), "present": rt_path.exists()}

    lim_eps, lim_obs = ingest_limitless(lim_dir, sleep_intervals)
    store.upsert_episodes(lim_eps)
    store.upsert_skill_observations(lim_obs)
    store.record_sync("limitless", len(lim_eps), "ok" if lim_dir.exists() else "missing")
    report["limitless"] = {"episodes": len(lim_eps), "observations": len(lim_obs), "present": lim_dir.exists()}

    fsr_eps = ingest_functional_sr_outcomes(fsr_path, sleep_intervals)
    store.upsert_episodes(fsr_eps)
    store.record_sync("functional_sr", len(fsr_eps), "ok" if fsr_path.exists() else "missing")
    report["functional_sr"] = {"episodes": len(fsr_eps), "present": fsr_path.exists()}

    an_eps, an_obs = ingest_anki(anki_db, sleep_intervals)
    store.upsert_episodes(an_eps)
    store.upsert_skill_observations(an_obs)
    store.record_sync("anki", len(an_eps), "ok" if (anki_db and anki_db.exists()) else "missing")
    report["anki"] = {"episodes": len(an_eps), "observations": len(an_obs), "present": bool(anki_db and anki_db.exists())}

    return {"ok": True, "sources": report, "totals": store.stats()}
