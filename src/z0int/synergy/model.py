"""Phase 1: Hierarchical Bayesian SCM + Dynamic IRT/FSRS + Conformal Referee + Monte Carlo Simulator.

Pure Python stdlib (zero NumPy/PyTorch required), executes 1,000 posterior rollouts in milliseconds
over local SQLite episodes. Enforces the z0-referee contract:
  - Strictly chronological train/holdout split (zero leakage)
  - Proper scoring rules (Brier score, Log-Loss, 10-bin ECE, split-conformal coverage)
  - Must beat global_base_rate, static_northstar, and recency_rule with 95% paired bootstrap CI > 0
    before leaving `shadow_only` status.
  - Zero gamification (no XP/streaks/opaque scalar confidence).
"""
from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, field
from typing import Any

from .episodes import Episode, SkillObservation
from .skills import (
    DEFAULT_ACTIVE_FOCUS_LANES,
    NORTH_STAR_GOALS,
    SKILL_DAG,
    compute_shadow_prices,
    goal_weight,
    infer_skills,
    normalize_lane,
)

SYNERGY_MODES: tuple[str, ...] = (
    "delegate_auto",
    "co_build_scaffold",
    "feynman_struggle_first",
    "spaced_rederive",
    "cheap_probe",
)

HALF_LIFE_DAYS = 14.0
PRIOR_STRENGTH = 6.0  # Empirical-Bayes pooling pseudo-count toward global prior
ZPD_TARGET_P = 0.80   # Optimal challenge / 85%-rule target probability for skill transfer

# Typical resource profiles per synergy mode: (human_attention_min, o14_cost_factor, base_learning_cap)
MODE_PROFILES: dict[str, tuple[float, float, float]] = {
    "delegate_auto": (1.5, 1.4, 0.03),
    "co_build_scaffold": (12.0, 1.0, 0.28),
    "feynman_struggle_first": (15.0, 0.4, 0.42),
    "spaced_rederive": (4.0, 0.1, 0.24),
    "cheap_probe": (2.5, 0.15, 0.12),
}

# Circadian/attention efficiency multipliers by (window_state, synergy_mode)
WINDOW_SKILL_FIT: dict[str, dict[str, float]] = {
    "peak": {
        "delegate_auto": 0.90,
        "co_build_scaffold": 1.18,
        "feynman_struggle_first": 1.30,
        "spaced_rederive": 0.70,
        "cheap_probe": 1.00,
    },
    "trough": {
        "delegate_auto": 1.05,
        "co_build_scaffold": 0.75,
        "feynman_struggle_first": 0.55,
        "spaced_rederive": 1.35,
        "cheap_probe": 1.15,
    },
    "wind_down": {
        "delegate_auto": 1.00,
        "co_build_scaffold": 0.65,
        "feynman_struggle_first": 0.50,
        "spaced_rederive": 1.15,
        "cheap_probe": 1.10,
    },
    "asleep": {
        "delegate_auto": 1.10,
        "co_build_scaffold": 0.05,
        "feynman_struggle_first": 0.05,
        "spaced_rederive": 0.05,
        "cheap_probe": 1.20,
    },
    "unknown": {m: 1.0 for m in SYNERGY_MODES},
}

WINDOW_ATTENTION_PENALTY: dict[str, float] = {
    "peak": 1.0,
    "trough": 1.45,
    "wind_down": 1.65,
    "asleep": 10.0,
    "unknown": 1.15,
}


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


def _decay(age_s: float, half_life_days: float = HALF_LIFE_DAYS) -> float:
    if age_s <= 0.0:
        return 1.0
    return math.pow(0.5, age_s / (half_life_days * 86400.0))


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


@dataclass
class SkillPosterior:
    skill_id: str
    mu: float = 0.0         # latent mastery (logit scale)
    sigma2: float = 1.0     # epistemic variance
    stability_d: float = 3.0  # FSRS stability in days
    n_obs: int = 0
    last_ts: float | None = None
    retrievability: float = 1.0

    def public(self, shadow_price: float = 0.0) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "mu": round(self.mu, 4),
            "sigma": round(math.sqrt(max(self.sigma2, 1e-6)), 4),
            "stability_d": round(self.stability_d, 2),
            "retrievability": round(self.retrievability, 4),
            "n_obs": self.n_obs,
            "shadow_price": round(shadow_price, 4),
            "priority_gap": round(shadow_price * (1.0 - _sigmoid(self.mu) * self.retrievability) * (0.5 + 0.5 * math.sqrt(self.sigma2)), 4),
        }


def fit_skill_posteriors(
    observations: list[SkillObservation],
    now: float | None = None,
) -> dict[str, SkillPosterior]:
    """Sequential Laplace-IRT + FSRS forgetting dynamics over chronological skill observations."""
    now_ts = time.time() if now is None else float(now)
    states = {sid: SkillPosterior(skill_id=sid) for sid in SKILL_DAG}
    ordered = sorted(observations, key=lambda o: (o.ts, o.obs_id))

    for obs in ordered:
        st = states.get(obs.skill_id)
        if st is None:
            continue
        if st.last_ts is not None and obs.ts > st.last_ts:
            dt_d = (obs.ts - st.last_ts) / 86400.0
            ret = 1.0 / (1.0 + dt_d / max(9.0 * st.stability_d, 1e-3))
            st.mu *= ret
            st.sigma2 = min(1.5, st.sigma2 + 0.015 * dt_d)
        # Evidence-tier discrimination weight alpha_k
        tier_alpha = 1.25 if obs.evidence_tier == "gold" else (0.75 if obs.evidence_tier == "proxy" else 0.45)
        p = _sigmoid(tier_alpha * (st.mu - obs.difficulty))
        info = (tier_alpha ** 2) * p * (1.0 - p)
        prec = (1.0 / max(st.sigma2, 1e-4)) + info
        new_var = 1.0 / prec
        st.mu = _clamp(st.mu + new_var * tier_alpha * (float(obs.outcome) - p), -3.5, 3.5)
        st.sigma2 = _clamp(new_var, 0.04, 1.5)
        if obs.outcome == 1:
            st.stability_d = min(180.0, st.stability_d * (1.8 if p < 0.85 else 1.35))
        else:
            st.stability_d = max(1.0, st.stability_d * 0.55)
        st.n_obs += 1
        st.last_ts = obs.ts

    # Project forgetting from last_ts to `now_ts`
    for st in states.values():
        if st.last_ts is not None and now_ts > st.last_ts:
            dt_d = (now_ts - st.last_ts) / 86400.0
            st.retrievability = 1.0 / (1.0 + dt_d / max(9.0 * st.stability_d, 1e-3))
        else:
            st.retrievability = 1.0
    return states


@dataclass
class BetaPosterior:
    alpha: float
    beta: float
    effective_n: float = 0.0

    @property
    def mean(self) -> float:
        return self.alpha / max(self.alpha + self.beta, 1e-9)

    @property
    def variance(self) -> float:
        s = self.alpha + self.beta
        return (self.alpha * self.beta) / max((s * s) * (s + 1.0), 1e-9)

    def sample(self, rng: random.Random) -> float:
        return rng.betavariate(max(self.alpha, 1e-3), max(self.beta, 1e-3))


@dataclass
class SynergyModel:
    """4-Factor Hierarchical Bayesian SCM for North-Star & Skill Synergy."""

    global_exec: BetaPosterior = field(default_factory=lambda: BetaPosterior(2.0, 1.0))
    global_ver: BetaPosterior = field(default_factory=lambda: BetaPosterior(1.5, 3.5))
    lane_exec: dict[str, BetaPosterior] = field(default_factory=dict)
    lane_ver: dict[str, BetaPosterior] = field(default_factory=dict)
    cell_ver: dict[tuple[str, str], BetaPosterior] = field(default_factory=dict)
    skill_posteriors: dict[str, SkillPosterior] = field(default_factory=dict)
    shadow_prices: dict[str, float] = field(default_factory=compute_shadow_prices)
    error_split: dict[str, float] = field(default_factory=lambda: {"theta_agent": 0.34, "theta_human": 0.33, "theta_ux": 0.33})
    conformal_q90: float = 0.35
    fitted_at: float = 0.0
    n_episodes: int = 0
    n_verified_labeled: int = 0

    @classmethod
    def fit(
        cls,
        episodes: list[Episode],
        observations: list[SkillObservation] | None = None,
        *,
        now: float | None = None,
        focus_lanes: frozenset[str] = DEFAULT_ACTIVE_FOCUS_LANES,
        half_life_days: float = HALF_LIFE_DAYS,
    ) -> "SynergyModel":
        now_ts = (max((e.ts for e in episodes), default=time.time()) if now is None else float(now))
        m = cls(
            shadow_prices=compute_shadow_prices(focus_lanes),
            skill_posteriors=fit_skill_posteriors(observations or [], now=now_ts),
            fitted_at=now_ts,
            n_episodes=len(episodes),
        )
        # 1. Global recency-weighted priors
        g_e_ok = g_e_tot = 0.0
        g_v_ok = g_v_tot = 0.0
        fric_counts = {"agent_defect": 1.0, "human_gap": 1.0, "ux_friction": 1.0}

        lane_e: dict[str, list[float]] = {}
        lane_v: dict[str, list[float]] = {}
        cell_v: dict[tuple[str, str], list[float]] = {}

        for ep in episodes:
            w = _decay(max(0.0, now_ts - ep.ts), half_life_days)
            if ep.friction_type in fric_counts:
                fric_counts[ep.friction_type] += w
            if ep.exec_ok is not None:
                g_e_tot += w
                g_e_ok += w * ep.exec_ok
                le = lane_e.setdefault(ep.lane, [0.0, 0.0])
                le[0] += w * ep.exec_ok
                le[1] += w
            if ep.verified_ok is not None:
                m.n_verified_labeled += 1
                # Condition Factor 2 strictly on exec_ok != 0 so P(E) * P(V|E) never double-counts execution failures.
                if ep.exec_ok != 0:
                    g_v_tot += w
                    g_v_ok += w * ep.verified_ok
                    lv = lane_v.setdefault(ep.lane, [0.0, 0.0])
                    lv[0] += w * ep.verified_ok
                    lv[1] += w
                    cv = cell_v.setdefault((ep.lane, ep.synergy_mode), [0.0, 0.0])
                    cv[0] += w * ep.verified_ok
                    cv[1] += w

        m.global_exec = BetaPosterior(2.0 + g_e_ok, 1.0 + max(0.0, g_e_tot - g_e_ok), round(g_e_tot, 3))
        m.global_ver = BetaPosterior(1.5 + g_v_ok, 3.5 + max(0.0, g_v_tot - g_v_ok), round(g_v_tot, 3))

        # Hierarchical Empirical-Bayes pooling: lane pools toward global; (lane, mode) pools toward lane
        ge_mean = m.global_exec.mean
        gv_mean = m.global_ver.mean
        for lane, (ok_w, tot_w) in lane_e.items():
            a0, b0 = PRIOR_STRENGTH * ge_mean, PRIOR_STRENGTH * (1.0 - ge_mean)
            m.lane_exec[lane] = BetaPosterior(a0 + ok_w, b0 + max(0.0, tot_w - ok_w), round(tot_w, 3))
        for lane, (ok_w, tot_w) in lane_v.items():
            a0, b0 = PRIOR_STRENGTH * gv_mean, PRIOR_STRENGTH * (1.0 - gv_mean)
            m.lane_ver[lane] = BetaPosterior(a0 + ok_w, b0 + max(0.0, tot_w - ok_w), round(tot_w, 3))
        for (lane, mode), (ok_w, tot_w) in cell_v.items():
            parent_mean = m.lane_ver[lane].mean if lane in m.lane_ver else gv_mean
            a0, b0 = PRIOR_STRENGTH * parent_mean, PRIOR_STRENGTH * (1.0 - parent_mean)
            m.cell_ver[(lane, mode)] = BetaPosterior(a0 + ok_w, b0 + max(0.0, tot_w - ok_w), round(tot_w, 3))

        ftot = sum(fric_counts.values())
        m.error_split = {
            "theta_agent": round(fric_counts["agent_defect"] / ftot, 4),
            "theta_human": round(fric_counts["human_gap"] / ftot, 4),
            "theta_ux": round(fric_counts["ux_friction"] / ftot, 4),
        }
        return m

    def exec_posterior(self, lane: str) -> BetaPosterior:
        return self.lane_exec.get(normalize_lane(lane), self.global_exec)

    def verified_posterior(self, lane: str, synergy_mode: str = "delegate_auto") -> BetaPosterior:
        ln = normalize_lane(lane)
        if (ln, synergy_mode) in self.cell_ver:
            return self.cell_ver[(ln, synergy_mode)]
        if ln in self.lane_ver:
            return self.lane_ver[ln]
        return self.global_ver

    def predict_verified_prob(self, lane: str, synergy_mode: str = "delegate_auto") -> float:
        p_e = self.exec_posterior(lane).mean
        p_v = self.verified_posterior(lane, synergy_mode).mean
        # Exact factorization P(verified) = P(exec) * P(verified | exec), bounded strictly in (0.01, 0.99)
        return _clamp(p_e * p_v, 0.01, 0.99)

    def online_update(self, ep: Episode, *, decay: float = 0.96) -> None:
        """Strictly causal 1-step conjugate Beta update applied AFTER scoring episode `ep`."""
        ln = normalize_lane(ep.lane)
        if ep.exec_ok is not None:
            ge = self.global_exec
            ge.alpha = 2.0 + decay * max(0.0, ge.alpha - 2.0) + ep.exec_ok
            ge.beta = 1.0 + decay * max(0.0, ge.beta - 1.0) + (1 - ep.exec_ok)
            ge.effective_n = round(decay * ge.effective_n + 1.0, 3)
            le = self.lane_exec.get(ln)
            a0, b0 = PRIOR_STRENGTH * ge.mean, PRIOR_STRENGTH * (1.0 - ge.mean)
            if le is None:
                le = BetaPosterior(a0 + ep.exec_ok, b0 + (1 - ep.exec_ok), 1.0)
                self.lane_exec[ln] = le
            else:
                le.alpha = a0 + decay * max(0.0, le.alpha - a0) + ep.exec_ok
                le.beta = b0 + decay * max(0.0, le.beta - b0) + (1 - ep.exec_ok)
                le.effective_n = round(decay * le.effective_n + 1.0, 3)
        if ep.verified_ok is not None and ep.exec_ok != 0:
            gv = self.global_ver
            gv.alpha = 1.5 + decay * max(0.0, gv.alpha - 1.5) + ep.verified_ok
            gv.beta = 3.5 + decay * max(0.0, gv.beta - 3.5) + (1 - ep.verified_ok)
            gv.effective_n = round(decay * gv.effective_n + 1.0, 3)
            lv = self.lane_ver.get(ln)
            a0, b0 = PRIOR_STRENGTH * gv.mean, PRIOR_STRENGTH * (1.0 - gv.mean)
            if lv is None:
                lv = BetaPosterior(a0 + ep.verified_ok, b0 + (1 - ep.verified_ok), 1.0)
                self.lane_ver[ln] = lv
            else:
                lv.alpha = a0 + decay * max(0.0, lv.alpha - a0) + ep.verified_ok
                lv.beta = b0 + decay * max(0.0, lv.beta - b0) + (1 - ep.verified_ok)
                lv.effective_n = round(decay * lv.effective_n + 1.0, 3)
            key = (ln, ep.synergy_mode)
            cv = self.cell_ver.get(key)
            ca0, cb0 = PRIOR_STRENGTH * lv.mean, PRIOR_STRENGTH * (1.0 - lv.mean)
            if cv is None:
                self.cell_ver[key] = BetaPosterior(ca0 + ep.verified_ok, cb0 + (1 - ep.verified_ok), 1.0)
            else:
                cv.alpha = ca0 + decay * max(0.0, cv.alpha - ca0) + ep.verified_ok
                cv.beta = cb0 + decay * max(0.0, cv.beta - cb0) + (1 - ep.verified_ok)
                cv.effective_n = round(decay * cv.effective_n + 1.0, 3)

    def zpd_skill_gain(
        self,
        skill_id: str,
        synergy_mode: str,
        window_state: str,
        difficulty: float = 0.2,
    ) -> float:
        """Expected latent skill gain E[Delta S_k] using inverse-U ZPD kernel + prerequisite boost."""
        st = self.skill_posteriors.get(skill_id, SkillPosterior(skill_id=skill_id))
        node = SKILL_DAG.get(skill_id)
        _, _, base_cap = MODE_PROFILES.get(synergy_mode, (5.0, 1.0, 0.1))
        win_fit = WINDOW_SKILL_FIT.get(window_state, WINDOW_SKILL_FIT["unknown"]).get(synergy_mode, 1.0)
        eff_mu = st.mu * st.retrievability
        p_solve = _sigmoid(eff_mu - difficulty)

        if synergy_mode == "spaced_rederive":
            # Spaced retrieval pays most when memory has partially decayed (retrievability < 0.9)
            zpd = 0.35 + 1.15 * (1.0 - st.retrievability)
        elif synergy_mode == "delegate_auto":
            zpd = 0.25
        else:
            # Inverse-U desirable difficulty peaking near p_solve = ZPD_TARGET_P (0.80)
            zpd = math.exp(-((p_solve - ZPD_TARGET_P) ** 2) / (2.0 * (0.28 ** 2)))

        # Prerequisite DAG boost: stronger foundations raise transfer efficiency
        prereq_mult = 1.0
        if node and node.prerequisites:
            p_vals = [_sigmoid(self.skill_posteriors[p].mu * self.skill_posteriors[p].retrievability)
                      for p in node.prerequisites if p in self.skill_posteriors]
            if p_vals:
                prereq_mult = 0.75 + 0.50 * (sum(p_vals) / len(p_vals))

        return round(base_cap * win_fit * zpd * prereq_mult, 4)

    def top_skill_gaps(self, limit: int = 5) -> list[dict[str, Any]]:
        rows = [st.public(self.shadow_prices.get(sid, 0.0)) for sid, st in self.skill_posteriors.items()]
        rows.sort(key=lambda r: (-r["priority_gap"], -r["shadow_price"], r["skill_id"]))
        return rows[:limit]

    def summary(self) -> dict[str, Any]:
        return {
            "fitted_at": round(self.fitted_at, 3),
            "n_episodes": self.n_episodes,
            "n_verified_labeled": self.n_verified_labeled,
            "global_p_exec": round(self.global_exec.mean, 4),
            "global_p_verified": round(self.global_ver.mean, 4),
            "error_split": self.error_split,
            "conformal_q90": round(self.conformal_q90, 4),
            "top_skill_gaps": self.top_skill_gaps(5),
            "lanes": {
                ln: {
                    "p_exec": round(self.exec_posterior(ln).mean, 4),
                    "p_verified": round(self.verified_posterior(ln).mean, 4),
                    "effective_n_ver": self.verified_posterior(ln).effective_n,
                }
                for ln in sorted(set(self.lane_exec) | set(self.lane_ver))
            },
        }


# --- Monte Carlo Outcome Simulator (K = 1,000 posterior rollouts) -------------------------------------------------
def simulate_bet(
    model: SynergyModel,
    *,
    title: str,
    lane: str = "rsi",
    skill_ids: list[str] | None = None,
    window_state: str = "peak",
    difficulty: float = 0.25,
    o14_base_cost: float = 1.5,
    gamma_skill: float = 1.4,
    beta_eig: float = 0.9,
    n_rollouts: int = 1000,
    seed: int = 42,
    focus_lanes: frozenset[str] = DEFAULT_ACTIVE_FOCUS_LANES,
) -> dict[str, Any]:
    """Run K posterior rollouts across all 5 synergy modes; compute utility, CVaR_10, EIG & EVPI."""
    ln = normalize_lane(lane or title)
    skills = skill_ids if skill_ids else infer_skills(title, ln, max_skills=2)
    w_goal = goal_weight(ln, focus_lanes) / 10.0
    attn_pen = WINDOW_ATTENTION_PENALTY.get(window_state, 1.15)
    rng = random.Random(seed)

    per_mode: dict[str, dict[str, Any]] = {}
    mode_samples: dict[str, list[float]] = {}

    for mode in SYNERGY_MODES:
        exec_post = model.exec_posterior(ln)
        ver_post = model.verified_posterior(ln, mode)
        human_min, o14_mult, _ = MODE_PROFILES[mode]
        skill_gains = [model.zpd_skill_gain(sk, mode, window_state, difficulty) for sk in skills]
        skill_equity_mean = sum(model.shadow_prices.get(sk, 0.5) * g for sk, g in zip(skills, skill_gains))

        # Expected Information Gain: larger when posterior variance of verified_rate & skill mastery is wide
        skill_unc = sum(model.skill_posteriors.get(sk, SkillPosterior(sk)).sigma2 for sk in skills) / max(len(skills), 1)
        eig_mult = 1.35 if mode == "cheap_probe" else (1.15 if mode == "feynman_struggle_first" else 0.75)
        eig = eig_mult * (ver_post.variance * 6.0 + 0.35 * skill_unc)

        cost_denom = 0.45 * (human_min / 15.0) * attn_pen + 0.35 * (o14_base_cost * o14_mult) + 0.25
        utils: list[float] = []
        pos_count = 0
        for _ in range(n_rollouts):
            pe = exec_post.sample(rng)
            pv = ver_post.sample(rng)
            # Bernoulli realization of verified outcome + noisy skill transfer
            ver_hit = 1.0 if rng.random() < (pe * pv) else 0.0
            direct_ns = w_goal * (1.0 if ver_hit else -0.35 * model.error_split["theta_agent"])
            skill_realized = skill_equity_mean * (1.0 if (ver_hit or mode in ("feynman_struggle_first", "cheap_probe")) else 0.35)
            noise = rng.gauss(0.0, 0.08 * math.sqrt(max(skill_unc, 0.05)))
            net_val = direct_ns + gamma_skill * max(0.0, skill_realized + noise) + beta_eig * eig
            u = net_val / max(cost_denom, 0.2)
            utils.append(u)
            if net_val > 0.0:
                pos_count += 1

        utils_sorted = sorted(utils)
        tail_n = max(1, int(0.10 * len(utils_sorted)))
        cvar_10 = sum(utils_sorted[:tail_n]) / tail_n
        mean_u = sum(utils) / len(utils)
        p_ver_point = model.predict_verified_prob(ln, mode)
        lo = _clamp(p_ver_point - model.conformal_q90, 0.0, 1.0)
        hi = _clamp(p_ver_point + model.conformal_q90, 0.0, 1.0)

        mode_samples[mode] = utils
        per_mode[mode] = {
            "mode": mode,
            "p_exec": round(exec_post.mean, 4),
            "p_verified": round(p_ver_point, 4),
            "conformal_90": [round(lo, 3), round(hi, 3)],
            "effective_n": ver_post.effective_n,
            "expected_skill_equity": round(skill_equity_mean, 4),
            "eig": round(eig, 4),
            "expected_utility": round(mean_u, 4),
            "cvar_10": round(cvar_10, 4),
            "p_positive_return": round(pos_count / n_rollouts, 4),
            "human_min": human_min,
            "o14_cost": round(o14_base_cost * o14_mult, 3),
        }

    # Risk-adjusted selection: maximize expected_utility + 0.25 * cvar_10
    ranked = sorted(per_mode.values(), key=lambda r: -(r["expected_utility"] + 0.25 * r["cvar_10"]))
    best = ranked[0]

    # EVPI = E[max_m U(m, theta)] - max_m E[U(m, theta)]
    ev_perfect = sum(max(mode_samples[m][i] for m in SYNERGY_MODES) for i in range(n_rollouts)) / n_rollouts
    ev_now = max(r["expected_utility"] for r in per_mode.values())
    evpi = max(0.0, ev_perfect - ev_now)
    probe_advised = evpi > 0.25 or best["effective_n"] < 5.0

    return {
        "title": title,
        "lane": ln,
        "skills": skills,
        "window_state": window_state,
        "recommended_mode": best["mode"],
        "evpi": round(evpi, 4),
        "probe_first_advised": probe_advised,
        "best": best,
        "modes": per_mode,
        "rollouts": n_rollouts,
    }


# --- Strict Chronological z0-Referee Evaluation -------------------------------------------------------------------
def _brier(preds: list[float], ys: list[int]) -> float:
    return sum((p - y) ** 2 for p, y in zip(preds, ys)) / max(len(ys), 1)


def _logloss(preds: list[float], ys: list[int]) -> float:
    tot = 0.0
    for p, y in zip(preds, ys):
        pc = _clamp(p, 1e-6, 1.0 - 1e-6)
        tot += -(y * math.log(pc) + (1 - y) * math.log(1.0 - pc))
    return tot / max(len(ys), 1)


def _ece(preds: list[float], ys: list[int], n_bins: int = 10) -> float:
    n = len(ys)
    if n == 0:
        return 0.0
    ece = 0.0
    for b in range(n_bins):
        lo, hi = b / n_bins, (b + 1) / n_bins
        idx = [i for i, p in enumerate(preds) if (lo <= p < hi) or (b == n_bins - 1 and p == 1.0)]
        if not idx:
            continue
        avg_p = sum(preds[i] for i in idx) / len(idx)
        avg_y = sum(ys[i] for i in idx) / len(idx)
        ece += (len(idx) / n) * abs(avg_p - avg_y)
    return ece


def _paired_bootstrap_ci(
    baseline_preds: list[float],
    model_preds: list[float],
    ys: list[int],
    *,
    resamples: int = 2000,
    seed: int = 1337,
) -> tuple[float, float, float]:
    """Return (mean_delta, ci_low, ci_high) where delta = baseline_brier - model_brier (positive = model wins)."""
    n = len(ys)
    if n == 0:
        return 0.0, 0.0, 0.0
    diffs = [(bp - y) ** 2 - (mp - y) ** 2 for bp, mp, y in zip(baseline_preds, model_preds, ys)]
    mean_d = sum(diffs) / n
    rng = random.Random(seed)
    boots: list[float] = []
    for _ in range(resamples):
        s = 0.0
        for _ in range(n):
            s += diffs[rng.randrange(n)]
        boots.append(s / n)
    boots.sort()
    return round(mean_d, 5), round(boots[int(0.025 * resamples)], 5), round(boots[int(0.975 * resamples)], 5)


def evaluate_chronological(
    episodes: list[Episode],
    observations: list[SkillObservation] | None = None,
    *,
    train_frac: float = 0.70,
    bootstrap_resamples: int = 2000,
    seed: int = 1337,
) -> dict[str, Any]:
    """Evaluate SynergyBayes on strictly future chronological verified outcomes vs 3 mandatory baselines."""
    labeled = sorted([e for e in episodes if e.verified_ok is not None], key=lambda e: (e.ts, e.episode_id))
    n = len(labeled)
    if n < 10:
        return {
            "schema": "z0int.synergy_referee.v1",
            "n_labeled": n,
            "n_train": 0,
            "n_holdout": 0,
            "promotion_status": "shadow_only",
            "reason": f"insufficient chronological verified episodes ({n} < 10)",
        }

    split_idx = max(5, min(n - 3, int(n * train_frac)))
    train_eps = labeled[:split_idx]
    holdout_eps = labeled[split_idx:]
    split_ts = train_eps[-1].ts

    # Fit strictly on train split (zero leakage from future observations!)
    train_obs = [o for o in (observations or []) if o.ts <= split_ts]
    frozen_model = SynergyModel.fit(train_eps, train_obs, now=split_ts)
    online_model = SynergyModel.fit(train_eps, train_obs, now=split_ts)

    # Split-conformal nonconformity score on calibration tail of train split (last 25% of train)
    cal_idx = max(1, int(len(train_eps) * 0.75))
    cal_model = SynergyModel.fit(train_eps[:cal_idx], [o for o in train_obs if o.ts <= train_eps[cal_idx - 1].ts], now=train_eps[cal_idx - 1].ts)
    cal_scores: list[float] = []
    for e in train_eps[cal_idx:]:
        cal_scores.append(abs(int(e.verified_ok) - cal_model.predict_verified_prob(e.lane, e.synergy_mode)))
        cal_model.online_update(e)
    cal_scores.sort()
    q_idx = min(len(cal_scores) - 1, max(0, int(math.ceil(0.90 * (len(cal_scores) + 1))) - 1))
    q90 = cal_scores[q_idx] if cal_scores else 0.35
    online_model.conformal_q90 = q90

    # Baseline 1: global_base_rate (train mean)
    global_rate = sum(int(e.verified_ok) for e in train_eps) / len(train_eps)
    # Baseline 2: static_northstar (normalized goal weight proxy in [0.25, 0.85])
    # Baseline 3: recency_rule (prequential rolling last-10 window)
    recent_window = [int(e.verified_ok) for e in train_eps[-10:]]

    ys: list[int] = []
    p_model: list[float] = []
    p_frozen: list[float] = []
    p_global: list[float] = []
    p_static: list[float] = []
    p_recency: list[float] = []
    covered = 0

    for e in holdout_eps:
        y = int(e.verified_ok)
        # Predict STRICTLY before observing y (same causal filtration F_{t-1} as recency_rule)
        pm = online_model.predict_verified_prob(e.lane, e.synergy_mode)
        pf = frozen_model.predict_verified_prob(e.lane, e.synergy_mode)
        pg = _clamp(global_rate, 0.01, 0.99)
        ps = _clamp(0.25 + 0.055 * float(NORTH_STAR_GOALS.get(e.lane, {}).get("weight", 3.0)), 0.05, 0.95)
        pr = _clamp(sum(recent_window) / max(len(recent_window), 1), 0.01, 0.99)

        ys.append(y)
        p_model.append(pm)
        p_frozen.append(pf)
        p_global.append(pg)
        p_static.append(ps)
        p_recency.append(pr)
        if _clamp(pm - q90, 0.0, 1.0) <= y <= _clamp(pm + q90, 0.0, 1.0):
            covered += 1
        # Update online states AFTER scoring
        online_model.online_update(e)
        recent_window.append(y)
        if len(recent_window) > 10:
            recent_window.pop(0)

    model_metrics = {
        "brier": round(_brier(p_model, ys), 5),
        "frozen_brier": round(_brier(p_frozen, ys), 5),
        "log_loss": round(_logloss(p_model, ys), 5),
        "ece": round(_ece(p_model, ys), 5),
        "conformal_q90": round(q90, 4),
        "conformal_coverage": round(covered / len(ys), 4),
    }
    baselines = {}
    all_beaten = True
    for name, bp in (("global_base_rate", p_global), ("static_northstar", p_static), ("recency_rule", p_recency)):
        delta, ci_lo, ci_hi = _paired_bootstrap_ci(bp, p_model, ys, resamples=bootstrap_resamples, seed=seed)
        beat = ci_lo > 0.0
        if not beat:
            all_beaten = False
        baselines[name] = {
            "brier": round(_brier(bp, ys), 5),
            "log_loss": round(_logloss(bp, ys), 5),
            "ece": round(_ece(bp, ys), 5),
            "brier_gain_vs_baseline": delta,
            "ci_95": [ci_lo, ci_hi],
            "beats_with_95ci": beat,
        }

    promoted = len(ys) >= 20 and all_beaten and model_metrics["ece"] <= 0.12
    reason = (
        "passed chronological holdout against all 3 baselines with 95% bootstrap CI > 0 and ECE <= 0.12"
        if promoted
        else "shadow_only: has not yet cleared all referee promotion gates (n>=20, 95% CI > 0 vs all baselines, ECE <= 0.12)"
    )
    return {
        "schema": "z0int.synergy_referee.v1",
        "n_labeled": n,
        "n_train": len(train_eps),
        "n_holdout": len(holdout_eps),
        "model": model_metrics,
        "baselines": baselines,
        "promotion_status": "referee_passed" if promoted else "shadow_only",
        "reason": reason,
    }


# --- 1-Screen Peak Decision Card (Zero Gamification) --------------------------------------------------------------
def render_card(
    model: SynergyModel,
    sim: dict[str, Any],
    referee: dict[str, Any] | None = None,
) -> str:
    """Human-first 1-screen Peak Decision Card (zero XP/streaks/opaque scalar confidence)."""
    best = sim["best"]
    top_sk = sim["skills"][0] if sim["skills"] else "deterministic_verifiers"
    node = SKILL_DAG.get(top_sk)
    sh_price = model.shadow_prices.get(top_sk, 0.0)
    lo, hi = best["conformal_90"]
    status = (referee or {}).get("promotion_status", "shadow_only")

    mode_split = {
        "delegate_auto": "AI executes end-to-end under Rung-0 verifier; you inspect the 1-line receipt only.",
        "co_build_scaffold": "AI compiles harness/tests & drafts diffs; you lock the architecture invariants and boundary tests.",
        "feynman_struggle_first": "You derive the core mechanism first (no hints, <=15m); AI critiques gaps and schedules 1/3/7d re-derivation.",
        "spaced_rederive": "Trough-only 4-min retrieval pass on decayed concepts; zero peak-flow interruption.",
        "cheap_probe": "Run a 20-min $0 sr:free / local-4B falsifier probe before committing peak hours or paid quota.",
    }[best["mode"]]

    lines = [
        f"SYNERGY DECISION CARD [{status.upper()}]",
        f"Bet:       {sim['title']}",
        f"Lane:      {sim['lane']}  |  Window: {sim['window_state']}  |  Recommended mode: {best['mode']}",
        f"Verified:  [{lo:.0%} .. {hi:.0%}] (90% conformal, point {best['p_verified']:.0%}, effective_n={best['effective_n']:.1f})",
        f"Risk/Info: P(net>0)={best['p_positive_return']:.0%}  |  CVaR10={best['cvar_10']:+.2f}  |  EVPI={sim['evpi']:.3f}"
        + ("  -> RUN CHEAP PROBE FIRST" if sim["probe_first_advised"] else ""),
        f"Skill:     {node.name if node else top_sk} (shadow price {sh_price:.2f}, E[dS]={best['expected_skill_equity']:.3f})",
        f"Synergy:   {mode_split}",
        f"Feynman:   {node.feynman_prompt if node else 'Explain the invariant from scratch in 2 sentences.'}",
        f"Errors:    agent={model.error_split['theta_agent']:.0%}  human_gap={model.error_split['theta_human']:.0%}  ux={model.error_split['theta_ux']:.0%}",
    ]
    return "\n".join(lines)
