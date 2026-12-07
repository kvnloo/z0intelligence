"""SynergyBayes: local-first probabilistic model for North-Star outcomes & human skill acquisition.

Phase 0 + Phase 1 implementation:
  - Canonical North-Star Skill DAG & shadow prices (`skills.py`)
  - Read-only local store episode joiner into 0600 SQLite (`episodes.py`)
  - Hierarchical Bayesian SCM + Dynamic IRT/FSRS + Monte Carlo EIG/CVaR simulator +
    chronological z0-referee calibration gate + 1-screen Peak Decision Card (`model.py`)
  - CLI (`cli.py`, exposed via `z0int synergy`)
"""
from __future__ import annotations

from .episodes import DEFAULT_DB_PATH, EpisodeStore, sync_local_stores
from .model import (
    SYNERGY_MODES,
    SynergyModel,
    evaluate_chronological,
    fit_skill_posteriors,
    render_card,
    simulate_bet,
)
from .skills import NORTH_STAR_GOALS, SKILL_DAG, compute_shadow_prices, infer_skills

__all__ = [
    "DEFAULT_DB_PATH",
    "EpisodeStore",
    "NORTH_STAR_GOALS",
    "SKILL_DAG",
    "SYNERGY_MODES",
    "SynergyModel",
    "compute_shadow_prices",
    "evaluate_chronological",
    "fit_skill_posteriors",
    "infer_skills",
    "render_card",
    "simulate_bet",
    "sync_local_stores",
]
