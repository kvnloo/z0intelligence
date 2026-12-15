"""Host-wide Experiment Registry, Dedup Gate, Falsified Graveyard & Reusable Baseline Cache Index.

Single source of truth at `~/.local/state/z0-exp-registry/experiments.sqlite` (stdlib + SQLite WAL).
Prevents any agent or thread from:
  1. Re-running an identical experiment already RUNNING or DONE (exact fingerprint match -> exit 2).
  2. Re-running a falsified mechanism family from the Graveyard without an explicit mechanism diff (-> exit 3).
  3. Paying GPU hours to re-generate a baseline rollout cache we already computed (`reusable_caches`).

CLI:
  python3 -m z0int.voltron_server.exp_registry check --model ... --intervention ... --dataset ... [--decoding ...] [--hardware ...] [--new-mechanism-diff "..."]
  python3 -m z0int.voltron_server.exp_registry register --id ... --model ... --intervention ... --dataset ... [--status RUNNING] ...
  python3 -m z0int.voltron_server.exp_registry finish --id ... --status KEEP|KILL|INCONCLUSIVE|HALTED --headline ... --spend ...
  python3 -m z0int.voltron_server.exp_registry audit-active
  python3 -m z0int.voltron_server.exp_registry list [--status RUNNING]
  python3 -m z0int.voltron_server.exp_registry export-md
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

DEFAULT_REGISTRY_DIR = Path.home() / ".local/state/z0-exp-registry"
DEFAULT_REGISTRY_DB = DEFAULT_REGISTRY_DIR / "experiments.sqlite"
DEFAULT_INDEX_MD = DEFAULT_REGISTRY_DIR / "MASTER_INDEX.md"


def _norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def make_fingerprint(
    *,
    model_id: str,
    intervention_family: str,
    dataset_id: str,
    decoding_mode: str = "default",
    hardware_tier: str = "any",
) -> str:
    payload = {
        "model_id": _norm(model_id),
        "intervention_family": _norm(intervention_family),
        "dataset_id": _norm(dataset_id),
        "decoding_mode": _norm(decoding_mode),
        "hardware_tier": _norm(hardware_tier),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


class ExperimentRegistry:
    def __init__(self, db_path: Path | str | None = None) -> None:
        raw = db_path or os.environ.get("Z0_EXP_REGISTRY_DB") or DEFAULT_REGISTRY_DB
        self.db_path = ":memory:" if raw == ":memory:" else str(Path(raw).expanduser())
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        if self.db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS experiments (
                exp_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                status TEXT NOT NULL,
                model_id TEXT NOT NULL,
                intervention_family TEXT NOT NULL,
                dataset_id TEXT NOT NULL,
                dataset_sha256 TEXT DEFAULT '',
                decoding_mode TEXT DEFAULT 'default',
                hardware_tier TEXT DEFAULT 'any',
                headline_metric TEXT DEFAULT '',
                delta_vs_base TEXT DEFAULT '',
                spend_usd REAL DEFAULT 0.0,
                cap_usd REAL DEFAULT 0.0,
                artifact_path TEXT DEFAULT '',
                gcs_uri TEXT DEFAULT '',
                owner_thread TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_exp_fp ON experiments(fingerprint);
            CREATE INDEX IF NOT EXISTS ix_exp_status ON experiments(status);

            CREATE TABLE IF NOT EXISTS graveyard_rules (
                rule_id TEXT PRIMARY KEY,
                model_regex TEXT NOT NULL,
                intervention_regex TEXT NOT NULL,
                falsified_by_exp_id TEXT NOT NULL,
                witness_summary TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS reusable_caches (
                cache_id TEXT PRIMARY KEY,
                model_id TEXT NOT NULL,
                dataset_id TEXT NOT NULL,
                decoding_mode TEXT NOT NULL,
                n_items INTEGER NOT NULL,
                has_tidar_telemetry INTEGER DEFAULT 0,
                local_path TEXT DEFAULT '',
                gcs_uri TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_cache_md ON reusable_caches(model_id, dataset_id);
            """
        )

    def register(
        self,
        *,
        exp_id: str,
        status: str,
        model_id: str,
        intervention_family: str,
        dataset_id: str,
        dataset_sha256: str = "",
        decoding_mode: str = "default",
        hardware_tier: str = "any",
        headline_metric: str = "",
        delta_vs_base: str = "",
        spend_usd: float = 0.0,
        cap_usd: float = 0.0,
        artifact_path: str = "",
        gcs_uri: str = "",
        owner_thread: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        fp = make_fingerprint(
            model_id=model_id,
            intervention_family=intervention_family,
            dataset_id=dataset_id,
            decoding_mode=decoding_mode,
            hardware_tier=hardware_tier,
        )
        self._conn.execute(
            """
            INSERT INTO experiments (
                exp_id, fingerprint, status, model_id, intervention_family, dataset_id,
                dataset_sha256, decoding_mode, hardware_tier, headline_metric, delta_vs_base,
                spend_usd, cap_usd, artifact_path, gcs_uri, owner_thread, notes, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(exp_id) DO UPDATE SET
                fingerprint=excluded.fingerprint,
                status=excluded.status,
                model_id=excluded.model_id,
                intervention_family=excluded.intervention_family,
                dataset_id=excluded.dataset_id,
                dataset_sha256=excluded.dataset_sha256,
                decoding_mode=excluded.decoding_mode,
                hardware_tier=excluded.hardware_tier,
                headline_metric=excluded.headline_metric,
                delta_vs_base=excluded.delta_vs_base,
                spend_usd=excluded.spend_usd,
                cap_usd=excluded.cap_usd,
                artifact_path=excluded.artifact_path,
                gcs_uri=excluded.gcs_uri,
                owner_thread=excluded.owner_thread,
                notes=excluded.notes,
                updated_at=excluded.updated_at
            """,
            (
                exp_id,
                fp,
                status.upper(),
                model_id,
                intervention_family,
                dataset_id,
                dataset_sha256,
                decoding_mode,
                hardware_tier,
                headline_metric,
                delta_vs_base,
                float(spend_usd),
                float(cap_usd),
                artifact_path,
                gcs_uri,
                owner_thread,
                notes,
                now,
                now,
            ),
        )
        return {"exp_id": exp_id, "fingerprint": fp, "status": status.upper()}

    def add_graveyard_rule(
        self,
        *,
        rule_id: str,
        model_regex: str,
        intervention_regex: str,
        falsified_by_exp_id: str,
        witness_summary: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO graveyard_rules
            (rule_id, model_regex, intervention_regex, falsified_by_exp_id, witness_summary, created_at)
            VALUES (?,?,?,?,?,?)
            """,
            (rule_id, model_regex, intervention_regex, falsified_by_exp_id, witness_summary, time.time()),
        )

    def add_reusable_cache(
        self,
        *,
        cache_id: str,
        model_id: str,
        dataset_id: str,
        decoding_mode: str,
        n_items: int,
        has_tidar_telemetry: bool = False,
        local_path: str = "",
        gcs_uri: str = "",
        notes: str = "",
    ) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO reusable_caches
            (cache_id, model_id, dataset_id, decoding_mode, n_items, has_tidar_telemetry, local_path, gcs_uri, notes, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                cache_id,
                model_id,
                dataset_id,
                decoding_mode,
                int(n_items),
                1 if has_tidar_telemetry else 0,
                local_path,
                gcs_uri,
                notes,
                time.time(),
            ),
        )

    def check_launch(
        self,
        *,
        model_id: str,
        intervention_family: str,
        dataset_id: str,
        decoding_mode: str = "default",
        hardware_tier: str = "any",
        new_mechanism_diff: str = "",
    ) -> dict[str, Any]:
        """Fail-closed pre-launch gate: blocks exact duplicates & graveyard hits, surfaces reusable caches."""
        fp = make_fingerprint(
            model_id=model_id,
            intervention_family=intervention_family,
            dataset_id=dataset_id,
            decoding_mode=decoding_mode,
            hardware_tier=hardware_tier,
        )
        exact = [dict(r) for r in self._conn.execute("SELECT * FROM experiments WHERE fingerprint=?", (fp,)).fetchall()]

        # Find reusable caches matching model or dataset
        m_low = _norm(model_id)
        d_low = _norm(dataset_id)
        caches = []
        for r in self._conn.execute("SELECT * FROM reusable_caches").fetchall():
            rd = dict(r)
            if _norm(rd["model_id"]) in m_low or m_low in _norm(rd["model_id"]):
                if _norm(rd["dataset_id"]) in d_low or d_low in _norm(rd["dataset_id"]):
                    caches.append(rd)

        if exact:
            return {
                "verdict": "BLOCK_DUPLICATE",
                "exit_code": 2,
                "fingerprint": fp,
                "reason": f"Identical experiment already exists ({exact[0]['exp_id']} status={exact[0]['status']}). Reuse its artifact instead of re-running.",
                "matches": exact,
                "reusable_caches": caches,
            }

        # Check Falsified Graveyard rules
        graveyard_hits = []
        for r in self._conn.execute("SELECT * FROM graveyard_rules").fetchall():
            rd = dict(r)
            if re.search(rd["model_regex"], model_id, re.I) and re.search(rd["intervention_regex"], intervention_family, re.I):
                graveyard_hits.append(rd)

        if graveyard_hits and not new_mechanism_diff.strip():
            return {
                "verdict": "BLOCK_GRAVEYARD",
                "exit_code": 3,
                "fingerprint": fp,
                "reason": f"Matches falsified mechanism rule {graveyard_hits[0]['rule_id']}: {graveyard_hits[0]['witness_summary']}. Pass --new-mechanism-diff explaining what physically changed to override.",
                "graveyard_hits": graveyard_hits,
                "reusable_caches": caches,
            }

        # Also check near-matches (same model + same intervention on another dataset, or same model + dataset)
        near = [
            dict(r)
            for r in self._conn.execute(
                "SELECT exp_id, status, model_id, intervention_family, dataset_id, decoding_mode, headline_metric, artifact_path "
                "FROM experiments WHERE lower(model_id)=? AND (lower(dataset_id)=? OR lower(intervention_family)=?)",
                (m_low, d_low, _norm(intervention_family)),
            ).fetchall()
        ]
        return {
            "verdict": "ALLOW",
            "exit_code": 0,
            "fingerprint": fp,
            "override_note": new_mechanism_diff.strip() or None,
            "graveyard_warnings": graveyard_hits,
            "near_matches": near,
            "reusable_caches": caches,
        }

    def audit_active(self) -> dict[str, Any]:
        """Check all RUNNING experiments for exact fingerprint collisions or partial overlaps."""
        running = [dict(r) for r in self._conn.execute("SELECT * FROM experiments WHERE status='RUNNING' ORDER BY exp_id").fetchall()]
        by_fp: dict[str, list[dict[str, Any]]] = {}
        by_md: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in running:
            by_fp.setdefault(r["fingerprint"], []).append(r)
            by_md.setdefault((_norm(r["model_id"]), _norm(r["dataset_id"])), []).append(r)
        exact_dups = {fp: [x["exp_id"] for x in rows] for fp, rows in by_fp.items() if len(rows) > 1}
        shared_model_dataset = {
            f"{m} :: {d}": [f"{x['exp_id']} ({x['intervention_family']})" for x in rows]
            for (m, d), rows in by_md.items()
            if len(rows) > 1
        }
        return {
            "active_count": len(running),
            "exact_duplicate_collisions": exact_dups,
            "shared_model_dataset_pairs": shared_model_dataset,
            "active_experiments": [
                {
                    "exp_id": r["exp_id"],
                    "model": r["model_id"],
                    "intervention": r["intervention_family"],
                    "dataset": r["dataset_id"],
                    "cap_usd": r["cap_usd"],
                    "owner": r["owner_thread"],
                }
                for r in running
            ],
        }

    def list_all(self, status: str | None = None) -> dict[str, Any]:
        if status:
            rows = [dict(r) for r in self._conn.execute("SELECT * FROM experiments WHERE status=? ORDER BY updated_at DESC", (status.upper(),)).fetchall()]
        else:
            rows = [dict(r) for r in self._conn.execute("SELECT * FROM experiments ORDER BY status, exp_id").fetchall()]
        graves = [dict(r) for r in self._conn.execute("SELECT * FROM graveyard_rules ORDER BY rule_id").fetchall()]
        caches = [dict(r) for r in self._conn.execute("SELECT * FROM reusable_caches ORDER BY cache_id").fetchall()]
        return {"experiments": rows, "graveyard_rules": graves, "reusable_caches": caches}

    def export_markdown(self, out_path: Path | str = DEFAULT_INDEX_MD) -> str:
        data = self.list_all()
        lines = [
            "# Zer0 Master Experiment Registry & Dedup Index",
            "",
            f"- **SQLite source of truth:** `{self.db_path}`",
            f"- **Experiments tracked:** `{len(data['experiments'])}` | **Graveyard bans:** `{len(data['graveyard_rules'])}` | **Reusable caches:** `{len(data['reusable_caches'])}`",
            "",
        ]
        for bucket, title in (
            ("RUNNING", "Active Experiments (Do Not Duplicate)"),
            ("KEEP", "Promoted / KEEP Receipts"),
            ("KILL", "Falsified / KILL & Halted Receipts"),
            ("HALTED", "Halted Early (Saved Credits)"),
            ("INCONCLUSIVE", "Inconclusive / Pending Data"),
        ):
            sub = [r for r in data["experiments"] if r["status"] == bucket]
            if not sub:
                continue
            lines.append(f"## {title}")
            lines.append("")
            lines.append("| ID | Model | Intervention | Dataset | Result / Delta | Spend / Cap | Artifact |")
            lines.append("|---|---|---|---|---|---:|---|")
            for r in sub:
                sp = f"${r['spend_usd']:.2f}" + (f" / ${r['cap_usd']:.0f}" if r["cap_usd"] else "")
                art = r["artifact_path"] or r["gcs_uri"] or "-"
                lines.append(
                    f"| `{r['exp_id']}` | `{r['model_id']}` | {r['intervention_family']} | {r['dataset_id']} | "
                    f"{r['headline_metric']} ({r['delta_vs_base']}) | {sp} | `{art}` |"
                )
            lines.append("")

        lines.append("## Falsified Graveyard Bans (Fail-Closed Gate)")
        lines.append("")
        lines.append("| Rule ID | Model Pattern | Banned Mechanism | Falsified By | Witness |")
        lines.append("|---|---|---|---|---|")
        for g in data["graveyard_rules"]:
            lines.append(
                f"| `{g['rule_id']}` | `{g['model_regex']}` | `{g['intervention_regex']}` | `{g['falsified_by_exp_id']}` | {g['witness_summary']} |"
            )
        lines.append("")

        lines.append("## Reusable Baseline & Rollout Caches (Never Re-Pay GPU Hours)")
        lines.append("")
        lines.append("| Cache ID | Model | Dataset | Decoding | Items | TiDAR? | Path / GCS |")
        lines.append("|---|---|---|---|---:|---|---|")
        for c in data["reusable_caches"]:
            loc = c["local_path"] or c["gcs_uri"]
            lines.append(
                f"| `{c['cache_id']}` | `{c['model_id']}` | {c['dataset_id']} | {c['decoding_mode']} | {c['n_items']} | "
                f"{'yes' if c['has_tidar_telemetry'] else 'no'} | `{loc}` |"
            )
        lines.append("")

        md = "\n".join(lines)
        p = Path(out_path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(md, encoding="utf-8")
        return md


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Canonical Zer0 Experiment Registry & Pre-Launch Dedup Gate")
    ap.add_argument("--db", default=str(DEFAULT_REGISTRY_DB))
    sub = ap.add_subparsers(dest="cmd", required=True)

    ck = sub.add_parser("check", help="Pre-launch dedup & graveyard gate (exit 0=ALLOW, 2=DUPLICATE, 3=GRAVEYARD)")
    ck.add_argument("--model", required=True)
    ck.add_argument("--intervention", required=True)
    ck.add_argument("--dataset", required=True)
    ck.add_argument("--decoding", default="default")
    ck.add_argument("--hardware", default="any")
    ck.add_argument("--new-mechanism-diff", default="")

    reg = sub.add_parser("register", help="Register or update an experiment")
    reg.add_argument("--id", required=True)
    reg.add_argument("--status", required=True, choices=("RUNNING", "KEEP", "KILL", "HALTED", "INCONCLUSIVE"))
    reg.add_argument("--model", required=True)
    reg.add_argument("--intervention", required=True)
    reg.add_argument("--dataset", required=True)
    reg.add_argument("--dataset-sha", default="")
    reg.add_argument("--decoding", default="default")
    reg.add_argument("--hardware", default="any")
    reg.add_argument("--headline", default="")
    reg.add_argument("--delta", default="")
    reg.add_argument("--spend", type=float, default=0.0)
    reg.add_argument("--cap", type=float, default=0.0)
    reg.add_argument("--artifact", default="")
    reg.add_argument("--gcs", default="")
    reg.add_argument("--owner", default="")
    reg.add_argument("--notes", default="")

    sub.add_parser("audit-active", help="Check all RUNNING experiments for collisions or overlaps")
    ls = sub.add_parser("list", help="List tracked experiments")
    ls.add_argument("--status", default=None)
    ex = sub.add_parser("export-md", help="Export MASTER_INDEX.md")
    ex.add_argument("--out", default=str(DEFAULT_INDEX_MD))

    args = ap.parse_args(argv)
    db = ExperimentRegistry(args.db)

    if args.cmd == "check":
        res = db.check_launch(
            model_id=args.model,
            intervention_family=args.intervention,
            dataset_id=args.dataset,
            decoding_mode=args.decoding,
            hardware_tier=args.hardware,
            new_mechanism_diff=args.new_mechanism_diff,
        )
        print(json.dumps(res, indent=2))
        return int(res["exit_code"])
    if args.cmd == "register":
        res = db.register(
            exp_id=args.id,
            status=args.status,
            model_id=args.model,
            intervention_family=args.intervention,
            dataset_id=args.dataset,
            dataset_sha256=args.dataset_sha,
            decoding_mode=args.decoding,
            hardware_tier=args.hardware,
            headline_metric=args.headline,
            delta_vs_base=args.delta,
            spend_usd=args.spend,
            cap_usd=args.cap,
            artifact_path=args.artifact,
            gcs_uri=args.gcs,
            owner_thread=args.owner,
            notes=args.notes,
        )
        db.export_markdown()
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "audit-active":
        print(json.dumps(db.audit_active(), indent=2))
        return 0
    if args.cmd == "list":
        print(json.dumps(db.list_all(args.status), indent=2))
        return 0
    if args.cmd == "export-md":
        db.export_markdown(args.out)
        print(f"Wrote {args.out}")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
