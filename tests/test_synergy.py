"""Regression & referee tests for SynergyBayes (Phase 0 + Phase 1)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from z0int.synergy.cli import main as synergy_cli_main
from z0int.synergy.episodes import Episode, EpisodeStore, SkillObservation, sync_local_stores
from z0int.synergy.model import (
    SynergyModel,
    evaluate_chronological,
    fit_skill_posteriors,
    render_card,
    simulate_bet,
)
from z0int.synergy.skills import SKILL_DAG, compute_shadow_prices, infer_skills


def test_skill_dag_is_acyclic_and_shadow_prices_prioritize_cross_cutting_skills():
    # Verify every prerequisite exists and graph is acyclic (topological DFS)
    state: dict[str, int] = {}

    def dfs(node_id: str) -> None:
        state[node_id] = 1
        for pre in SKILL_DAG[node_id].prerequisites:
            assert pre in SKILL_DAG
            assert state.get(pre, 0) != 1, f"cycle involving {pre}"
            if state.get(pre, 0) == 0:
                dfs(pre)
        state[node_id] = 2

    for sid in SKILL_DAG:
        if state.get(sid, 0) == 0:
            dfs(sid)

    prices = compute_shadow_prices()
    assert len(prices) == len(SKILL_DAG) == 20
    assert max(prices.values()) == 1.0
    top5 = list(prices)[:5]
    # Cross-cutting foundation/core skills must rank at the top
    assert "deterministic_verifiers" in top5
    assert "causal_refereeing" in top5
    assert "harness_distillation" in top5
    assert infer_skills("build a rung-0 pytest verifier gate", "upstream")[0] == "deterministic_verifiers"


def test_episode_joiner_privacy_0600_and_multi_source_sync(tmp_path):
    ns_path = tmp_path / "events.jsonl"
    ns_path.write_text(
        "\n".join(
            [
                json.dumps({"ts": 1_800_000_100, "event": "kanban_task_completed", "profile": "tek", "board": "upstream", "task_id": "t_1", "verified": True}),
                json.dumps({"ts": 1_800_000_200, "event": "kanban_task_blocked", "profile": "tek", "board": "z0live", "task_id": "t_2", "reason": "SECRET_TOKEN_SHOULD_NOT_BE_STORED", "verdict": {"needs_kevin": True}}),
            ]
        )
        + "\n"
    )
    lim_dir = tmp_path / "limitless"
    lim_dir.mkdir()
    (lim_dir / "captures.jsonl").write_text(
        json.dumps({"at": "2026-12-06T15:00:00Z", "text": "I couldn't re-derive the Bayesian conformal interval PRIVATE_NOTE_XYZ", "kind": "explain_back"}) + "\n"
    )
    (lim_dir / "predictions.jsonl").write_text(
        json.dumps({"judged_at": "2026-12-06T16:00:00Z", "verdict": "supports", "claim": "Rung-0 gate lifts 4B pass rate"}) + "\n"
    )
    rt_path = tmp_path / "decisions.jsonl"
    rt_path.write_text(
        json.dumps({"at": "2026-12-06T17:00:00Z", "seat": "free", "free_used": True, "band": "throttle", "model": "vllm-sr/m/qwen", "goal": "Summarize upstream diff"}) + "\n"
    )
    fsr_path = tmp_path / "outcomes.jsonl"
    fsr_path.write_text(
        json.dumps({"ts": 1_800_000_500, "kind": "verified", "endpoint": "local/qwen3.5-4b-q4km", "verified_success": True, "verification_source": "pytest"}) + "\n"
    )
    kb_db = tmp_path / "kanban.db"
    with sqlite3.connect(str(kb_db)) as conn:
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, assignee TEXT, status TEXT, created_at INT, completed_at INT, consecutive_failures INT)")
        conn.execute("INSERT INTO tasks VALUES ('t_9', 'Fix upstream hermes gate', 'poteto', 'done', 1800000300, 1800000400, 0)")

    anki_db = tmp_path / "collection.anki2"
    with sqlite3.connect(str(anki_db)) as conn:
        conn.execute("CREATE TABLE revlog (id INT, cid INT, ease INT)")
        conn.execute("INSERT INTO revlog VALUES (1800000600000, 101, 3)")
        conn.execute("INSERT INTO revlog VALUES (1800000700000, 102, 1)")

    db_path = tmp_path / "synergy.db"
    store = EpisodeStore(db_path)
    res = sync_local_stores(
        store,
        northstar_events=ns_path,
        kanban_db=kb_db,
        routing_decisions=rt_path,
        limitless_dir=lim_dir,
        functional_sr_outcomes=fsr_path,
        anki_db=anki_db,
    )
    assert res["ok"] and res["totals"]["episodes"] >= 8
    assert res["totals"]["skill_observations"] >= 5
    # Verify 0600 permissions & zero raw private text leaked into SQLite bytes
    assert db_path.stat().st_mode & 0o777 == 0o600
    raw_bytes = db_path.read_bytes()
    assert b"SECRET_TOKEN_SHOULD_NOT_BE_STORED" not in raw_bytes
    assert b"PRIVATE_NOTE_XYZ" not in raw_bytes

    # Idempotent re-sync produces identical row count
    count_before = store.stats()["episodes"]
    sync_local_stores(
        store,
        northstar_events=ns_path,
        kanban_db=kb_db,
        routing_decisions=rt_path,
        limitless_dir=lim_dir,
        functional_sr_outcomes=fsr_path,
        anki_db=anki_db,
    )
    assert store.stats()["episodes"] == count_before


def test_irt_fsrs_dynamics_and_zpd_window_sensitivity():
    t0 = 1_800_000_000.0
    obs = [
        SkillObservation("o1", t0 - 86400 * 10, "causal_refereeing", "feynman", 0.0, 1, "gold"),
        SkillObservation("o2", t0 - 86400 * 9, "causal_refereeing", "feynman", 0.2, 1, "gold"),
        SkillObservation("o3", t0 - 86400 * 1, "formal_proof_lean", "feynman", 0.0, 0, "gold"),
    ]
    posts = fit_skill_posteriors(obs, now=t0)
    assert posts["causal_refereeing"].mu > 0.0
    assert posts["formal_proof_lean"].mu < 0.0
    assert posts["causal_refereeing"].stability_d > 3.0
    assert posts["formal_proof_lean"].stability_d < 3.0
    # Decayed retrievability over 9 days
    assert 0.0 < posts["causal_refereeing"].retrievability < 1.0

    m = SynergyModel.fit([], obs, now=t0)
    # Feynman struggle beats delegate_auto on skill gain in peak window, and drops in trough
    g_feynman_peak = m.zpd_skill_gain("causal_refereeing", "feynman_struggle_first", "peak")
    g_delegate_peak = m.zpd_skill_gain("causal_refereeing", "delegate_auto", "peak")
    g_feynman_trough = m.zpd_skill_gain("causal_refereeing", "feynman_struggle_first", "trough")
    g_rederive_trough = m.zpd_skill_gain("causal_refereeing", "spaced_rederive", "trough")
    assert g_feynman_peak > g_delegate_peak * 4.0
    assert g_feynman_peak > g_feynman_trough
    assert g_rederive_trough > m.zpd_skill_gain("causal_refereeing", "spaced_rederive", "peak")


def test_chronological_referee_passes_with_structured_signal_and_stays_shadow_on_noise():
    base_ts = 1_800_000_000.0
    # 1. Strong signal where empirical reality differs from static weights: gev=90%, upstream=10%
    good_eps: list[Episode] = []
    for i in range(160):
        lane = "gev" if i % 2 == 0 else "upstream"
        ok = 1 if (lane == "gev" and i % 10 != 0) or (lane == "upstream" and i % 10 == 1) else 0
        good_eps.append(
            Episode(
                episode_id=f"e-{i}", ts=base_ts + i * 3600, source="northstar", lane=lane,
                skill_ids=("deterministic_verifiers",), synergy_mode="delegate_auto", window_state="peak",
                o14_cost=1.0, human_min=2.0, exec_ok=1, verified_ok=ok, rederive_ok=None,
                friction_type="none" if ok else "agent_defect", ns_delta=1.0 if ok else -0.3, evidence_tier="gold",
            )
        )
    ref_good = evaluate_chronological(good_eps, bootstrap_resamples=600)
    assert ref_good["promotion_status"] == "referee_passed"
    assert ref_good["model"]["brier"] < ref_good["baselines"]["global_base_rate"]["brier"]
    assert ref_good["baselines"]["global_base_rate"]["beats_with_95ci"] is True
    assert ref_good["baselines"]["static_northstar"]["beats_with_95ci"] is True
    assert ref_good["baselines"]["recency_rule"]["beats_with_95ci"] is True
    assert ref_good["model"]["conformal_coverage"] >= 0.80

    # 2. Pure 50/50 alternating noise: referee must refuse promotion (shadow_only)
    noisy_eps = [
        Episode(
            episode_id=f"n-{i}", ts=base_ts + i * 3600, source="northstar", lane="rsi",
            skill_ids=("causal_refereeing",), synergy_mode="delegate_auto", window_state="peak",
            o14_cost=1.0, human_min=2.0, exec_ok=1, verified_ok=i % 2, rederive_ok=None,
            friction_type="none", ns_delta=0.0, evidence_tier="gold",
        )
        for i in range(60)
    ]
    ref_noise = evaluate_chronological(noisy_eps, bootstrap_resamples=400)
    assert ref_noise["promotion_status"] == "shadow_only"


def test_monte_carlo_simulator_card_and_cli(tmp_path, capsys):
    db_path = tmp_path / "synergy.db"
    store = EpisodeStore(db_path)
    base_ts = 1_800_000_000.0
    eps = [
        Episode(
            f"ep-{i}", base_ts + i * 1800, "northstar", "upstream" if i % 2 == 0 else "rsi",
            ("deterministic_verifiers",), "delegate_auto", "peak", 1.0, 2.0, 1, 1 if i % 3 != 0 else 0,
            None, "agent_defect" if i % 3 == 0 else "none", 0.5, "gold",
        )
        for i in range(40)
    ]
    store.upsert_episodes(eps)

    model = SynergyModel.fit(eps)
    sim = simulate_bet(model, title="Ship Rung-0 gate for Hermes upstream", lane="upstream", window_state="peak", n_rollouts=500, seed=7)
    assert sim["recommended_mode"] in sim["modes"]
    assert sim["evpi"] >= 0.0
    card = render_card(model, sim, evaluate_chronological(eps, bootstrap_resamples=200))
    assert "SYNERGY DECISION CARD" in card and "Feynman:" in card and "XP" not in card and "streak" not in card.lower()

    assert synergy_cli_main(["--db", str(db_path), "skills", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["skills"]) == 20
    assert synergy_cli_main(["--db", str(db_path), "card", "--title", "Close O14 feedback loop", "--lane", "velocity"]) == 0
    assert "SYNERGY DECISION CARD" in capsys.readouterr().out
