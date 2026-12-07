"""CLI for SynergyBayes: `z0int synergy <sync|fit|eval|simulate|card|skills>`."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .episodes import DEFAULT_DB_PATH, EpisodeStore, sync_local_stores
from .model import SynergyModel, evaluate_chronological, render_card, simulate_bet
from .skills import SKILL_DAG, compute_shadow_prices


def _add_common(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="z0int synergy", description="Local-first SynergyBayes skill & North-Star probabilistic model")
    p.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to private 0600 SQLite store")
    p.add_argument("--json", dest="as_json", action="store_true", default=False, help="Emit JSON output")
    sub = p.add_subparsers(dest="cmd", required=True)

    _add_common(sub.add_parser("sync", help="Read-only join of local telemetry stores into synergy_model.db"))
    _add_common(sub.add_parser("fit", help="Fit Hierarchical Bayesian SCM + IRT/FSRS skill posteriors"))
    ev = sub.add_parser("eval", help="Run strict chronological z0-referee evaluation vs 3 baselines")
    ev.add_argument("--resamples", type=int, default=2000)
    _add_common(ev)

    for name, h in (("simulate", "Run 1,000-rollout Monte Carlo simulation for a candidate bet"), ("card", "Render 1-screen Peak Decision Card")):
        sp = sub.add_parser(name, help=h)
        sp.add_argument("--title", required=True, help="Candidate bet or task description")
        sp.add_argument("--lane", default="rsi", help="North-Star lane (upstream/z0live/rsi/limitless/velocity/physics/gev/monetize)")
        sp.add_argument("--window", default="peak", choices=["peak", "trough", "wind_down", "asleep", "unknown"])
        sp.add_argument("--difficulty", type=float, default=0.25)
        sp.add_argument("--o14-cost", type=float, default=1.5)
        sp.add_argument("--rollouts", type=int, default=1000)
        sp.add_argument("--seed", type=int, default=42)
        _add_common(sp)

    _add_common(sub.add_parser("skills", help="List North-Star Skill DAG ranked by shadow price"))
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = EpisodeStore(Path(args.db))

    if args.cmd == "skills":
        prices = compute_shadow_prices()
        rows = [
            {"skill_id": sid, "name": SKILL_DAG[sid].name, "layer": SKILL_DAG[sid].layer,
             "shadow_price": prices[sid], "prerequisites": list(SKILL_DAG[sid].prerequisites)}
            for sid in prices
        ]
        if args.as_json:
            print(json.dumps({"skills": rows}, indent=2))
        else:
            for r in rows:
                print(f"{r['shadow_price']:.3f}  [{r['layer']:<10}] {r['skill_id']:<32} {r['name']}")
        return 0

    if args.cmd == "sync":
        out = sync_local_stores(store)
        print(json.dumps(out, indent=2))
        return 0

    eps = store.load_episodes()
    obs = store.load_skill_observations()
    model = SynergyModel.fit(eps, obs)

    if args.cmd == "fit":
        print(json.dumps(model.summary(), indent=2))
        return 0

    if args.cmd == "eval":
        res = evaluate_chronological(eps, obs, bootstrap_resamples=args.resamples)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd in ("simulate", "card"):
        ref = evaluate_chronological(eps, obs, bootstrap_resamples=500)
        if "model" in ref:
            model.conformal_q90 = float(ref["model"]["conformal_q90"])
        sim = simulate_bet(
            model,
            title=args.title,
            lane=args.lane,
            window_state=args.window,
            difficulty=args.difficulty,
            o14_base_cost=args.o14_cost,
            n_rollouts=args.rollouts,
            seed=args.seed,
        )
        if args.cmd == "simulate" or args.as_json:
            print(json.dumps({"simulation": sim, "referee": ref}, indent=2))
        else:
            print(render_card(model, sim, ref))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
