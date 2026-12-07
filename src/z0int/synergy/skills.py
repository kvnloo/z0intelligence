"""Canonical North-Star Skill DAG, goal weights, and skill shadow prices.

Grounded in kvnloo/home/docs/NORTH-STAR.md (Ethos + 8 ranked goals + 2-Lane Active Focus WIP contract).
All structures are pure stdlib data so the model has zero external dependencies and runs locally on Studio.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

# Canonical weights from home/docs/NORTH-STAR.md (read by kanban_steward.py)
NORTH_STAR_GOALS: dict[str, dict[str, object]] = {
    "upstream": {"rank": 1, "weight": 10.0, "label": "Hermes upstream top contributor (real impact)"},
    "z0live": {"rank": 2, "weight": 9.0, "label": "z0live Dessa-level voice + Hermes intelligence"},
    "rsi": {"rank": 3, "weight": 8.0, "label": "RSI on personal intelligence stack (memory, z0id, vault, JEPA)"},
    "limitless": {"rank": 4, "weight": 7.0, "label": "Limitless peak-performance & learning closed loop"},
    "velocity": {"rank": 5, "weight": 6.0, "label": "Use all hardware fully, self-optimizing 100x velocity"},
    "physics": {"rank": 6, "weight": 6.0, "label": "physics-agent fast verified prover (100 proofs/hr)"},
    "gev": {"rank": 7, "weight": 5.0, "label": "GEV imagine-anything Earth twin 24/7 factory"},
    "monetize": {"rank": 8, "weight": 5.0, "label": "Monetize the factory via rapid experiments"},
}

DEFAULT_ACTIVE_FOCUS_LANES: frozenset[str] = frozenset({"upstream", "z0live"})
ACTIVE_FOCUS_MULTIPLIER = 1.35


@dataclass(frozen=True)
class SkillNode:
    id: str
    name: str
    layer: str  # foundation | core | frontier
    prerequisites: tuple[str, ...]
    goal_sensitivity: Mapping[str, float]  # partial dP(Y_g) / dS_k in [0, 1]
    keywords: tuple[str, ...]
    feynman_prompt: str


SKILL_DAG: dict[str, SkillNode] = {
    s.id: s
    for s in (
        # --- Foundation layer (unlocks everything downstream) ---
        SkillNode(
            id="deterministic_verifiers",
            name="Deterministic Verifiers & Rung-0 Gates",
            layer="foundation",
            prerequisites=(),
            goal_sensitivity={"upstream": 0.9, "z0live": 0.7, "rsi": 0.95, "limitless": 0.6, "velocity": 0.9, "physics": 0.85, "gev": 0.5, "monetize": 0.4},
            keywords=("verify", "verifier", "rung0", "rung-0", "gate", "done-gate", "receipt", "test", "pytest", "invariant", "contract", "regression"),
            feynman_prompt="Explain from first principles why a <1ms deterministic pre-check gate beats a larger prompt on local 4B models, and name one failure mode it cannot catch.",
        ),
        SkillNode(
            id="causal_refereeing",
            name="Causal Experimental Design & Refereeing",
            layer="foundation",
            prerequisites=(),
            goal_sensitivity={"upstream": 0.6, "z0live": 0.75, "rsi": 1.0, "limitless": 0.85, "velocity": 0.8, "physics": 0.75, "gev": 0.6, "monetize": 0.7},
            keywords=("referee", "ab", "abab", "bootstrap", "brier", "ece", "calibration", "conformal", "holdout", "sealed", "prereg", "experiment", "eval", "hillclimb", "hill-climb"),
            feynman_prompt="Derive why reusing an eval split or skipping an A/A noise floor produces false KEEP verdicts, and specify a falsifier for your current experiment.",
        ),
        SkillNode(
            id="problem_specification",
            name="First-Principles Problem & Scope Specification",
            layer="foundation",
            prerequisites=(),
            goal_sensitivity={"upstream": 0.85, "z0live": 0.7, "rsi": 0.7, "limitless": 0.7, "velocity": 0.85, "physics": 0.6, "gev": 0.6, "monetize": 0.75},
            keywords=("spec", "rfc", "aodl", "scope", "contract", "ask", "intent", "drift", "clarify", "north-star", "plan"),
            feynman_prompt="State the minimal falsifiable acceptance contract for this task in two sentences without naming an implementation.",
        ),
        SkillNode(
            id="attention_bio_hygiene",
            name="Circadian Flow, Sleep & Attention Hygiene",
            layer="foundation",
            prerequisites=(),
            goal_sensitivity={"upstream": 0.5, "z0live": 0.45, "rsi": 0.5, "limitless": 1.0, "velocity": 0.65, "physics": 0.4, "gev": 0.35, "monetize": 0.5},
            keywords=("sleep", "oura", "noop", "limitless", "flow", "peak", "trough", "focus", "habit", "feed", "rehit", "carol", "feynman", "anki"),
            feynman_prompt="Explain why matching struggle-first derivation to peak windows and spaced recall to trough windows outperforms uniform daily schedules.",
        ),
        SkillNode(
            id="privacy_security_boundaries",
            name="Fail-Closed Privacy, Sandbox & Secret Isolation",
            layer="foundation",
            prerequisites=(),
            goal_sensitivity={"upstream": 0.65, "z0live": 0.75, "rsi": 0.85, "limitless": 0.9, "velocity": 0.7, "physics": 0.3, "gev": 0.25, "monetize": 0.5},
            keywords=("privacy", "t0", "t1", "t2", "t3", "t4", "vault", "secret", "passd", "sandbox", "redact", "fail-closed", "security", "o18", "o19"),
            feynman_prompt="Trace what happens when undeclared personal text hits a free-tier proxy, and explain why fail-closed defaults prevent silent leaks.",
        ),
        # --- Core layer (high-leverage engineering & modeling skills) ---
        SkillNode(
            id="upstream_architecture_taste",
            name="Upstream OSS Architecture Taste & Maintainer Leverage",
            layer="core",
            prerequisites=("deterministic_verifiers", "problem_specification"),
            goal_sensitivity={"upstream": 1.0, "z0live": 0.55, "rsi": 0.5, "limitless": 0.3, "velocity": 0.65, "physics": 0.3, "gev": 0.55, "monetize": 0.5},
            keywords=("upstream", "hermes", "nousresearch", "pr", "review", "maintainer", "oss", "diff", "salvage", "omarchy", "t3code"),
            feynman_prompt="Explain what distinguishes a 40-line upstream PR a maintainer merges immediately from a 900-line agent PR that rots.",
        ),
        SkillNode(
            id="harness_distillation",
            name="Agent Harness & Routine Distillation (NS1)",
            layer="core",
            prerequisites=("deterministic_verifiers", "causal_refereeing"),
            goal_sensitivity={"upstream": 0.85, "z0live": 0.8, "rsi": 0.9, "limitless": 0.55, "velocity": 0.95, "physics": 0.6, "gev": 0.4, "monetize": 0.55},
            keywords=("routine", "distill", "compile", "harness", "prompt", "bloat", "obspack", "state-packet", "compaction", "skill-router", "cascade", "agentsview"),
            feynman_prompt="Explain why stripping system-prompt bloat and compiling recurring tool sequences into deterministic routines beats training a tiny black-box policy first.",
        ),
        SkillNode(
            id="bayesian_probabilistic_modeling",
            name="Hierarchical Bayesian & Decision-Theoretic Modeling",
            layer="core",
            prerequisites=("causal_refereeing",),
            goal_sensitivity={"upstream": 0.45, "z0live": 0.6, "rsi": 0.95, "limitless": 0.85, "velocity": 0.8, "physics": 0.75, "gev": 0.45, "monetize": 0.8},
            keywords=("bayes", "bayesian", "probabilistic", "posterior", "eig", "evpi", "cvar", "irt", "fsrs", "bandit", "thompson", "shrinkage", "synergy", "outcome"),
            feynman_prompt="Explain why empirical-Bayes shrinkage + split-conformal intervals prevent overconfident routing on sparse cells where uncalibrated tiny models fail.",
        ),
        SkillNode(
            id="compute_tokenomics_allocation",
            name="Scarce Compute & Perishable Quota Economics (O14/Rivers)",
            layer="core",
            prerequisites=("bayesian_probabilistic_modeling", "privacy_security_boundaries"),
            goal_sensitivity={"upstream": 0.65, "z0live": 0.75, "rsi": 0.7, "limitless": 0.4, "velocity": 1.0, "physics": 0.7, "gev": 0.65, "monetize": 0.75},
            keywords=("kerdoios", "o14", "rivers", "tokenomics", "quota", "burn", "pace", "sr:free", "vllm-sr", "functional_sr", "turbo", "boat", "lanes", "routing"),
            feynman_prompt="Derive each term of the O14 score (ttft + out/tps)*(1 + lam*burn_pace)/p_accept and show how an unmeasured tps default can distort lane allocation.",
        ),
        SkillNode(
            id="systems_latency_profiling",
            name="Systems, Memory, Metal/CUDA & Latency Profiling",
            layer="core",
            prerequisites=("deterministic_verifiers",),
            goal_sensitivity={"upstream": 0.5, "z0live": 0.95, "rsi": 0.7, "limitless": 0.4, "velocity": 0.9, "physics": 0.85, "gev": 0.9, "monetize": 0.35},
            keywords=("latency", "ttft", "tps", "cuda", "mlx", "metal", "kernel", "llama-server", "gguf", "swap", "ram", "vram", "profile", "perf", "fps", "benchmark"),
            feynman_prompt="Given a 12.9s cold model swap vs 195ms warm inference, explain how residency and batching dominate architecture choice on 36GB unified memory.",
        ),
        SkillNode(
            id="realtime_voice_multilane",
            name="Real-Time Voice, Turn-Taking & Multi-Lane UX",
            layer="core",
            prerequisites=("systems_latency_profiling", "harness_distillation"),
            goal_sensitivity={"upstream": 0.35, "z0live": 1.0, "rsi": 0.55, "limitless": 0.55, "velocity": 0.6, "physics": 0.1, "gev": 0.3, "monetize": 0.6},
            keywords=("z0live", "voice", "tts", "stt", "asr", "barge", "dessa", "lure", "kokoro", "audio", "call", "tv", "ripple", "s-pen"),
            feynman_prompt="Explain how fast-lane acoustic/floor control and slow-lane deep reasoning coordinate to stay under 500ms p50 EOS-to-first-audio without stale replies.",
        ),
        SkillNode(
            id="memory_provenance_retrieval",
            name="Provenance-Backed Memory & Retrieval Engineering",
            layer="core",
            prerequisites=("deterministic_verifiers", "privacy_security_boundaries"),
            goal_sensitivity={"upstream": 0.6, "z0live": 0.85, "rsi": 0.95, "limitless": 0.8, "velocity": 0.75, "physics": 0.4, "gev": 0.3, "monetize": 0.45},
            keywords=("memory", "recall", "fts", "fts5", "mcp", "z0id", "index", "retrieval", "context", "supersession", "provenance", "episode"),
            feynman_prompt="Explain why keeping raw sources authoritative (`evidence != belief`) prevents hallucinated memory drift across harnesses.",
        ),
        SkillNode(
            id="distributed_fleet_iac",
            name="Declarative Fleet IaC, Isolation & Self-Healing Ops",
            layer="core",
            prerequisites=("privacy_security_boundaries", "systems_latency_profiling"),
            goal_sensitivity={"upstream": 0.55, "z0live": 0.65, "rsi": 0.65, "limitless": 0.5, "velocity": 0.95, "physics": 0.6, "gev": 0.7, "monetize": 0.5},
            keywords=("iac", "k3s", "launchd", "systemd", "mbp", "groot", "studio", "worktree", "deploy", "disk", "memguard", "tailscale", "adb", "display"),
            feynman_prompt="Explain why declarative per-host manifests + task-scoped cleanup prevent host drift and OOM cascades across Studio, MBP, groot, and Boat.",
        ),
        SkillNode(
            id="learning_science_transfer",
            name="Meta-Learning, Feynman Generation & Spaced Transfer",
            layer="core",
            prerequisites=("attention_bio_hygiene", "causal_refereeing"),
            goal_sensitivity={"upstream": 0.55, "z0live": 0.5, "rsi": 0.65, "limitless": 0.95, "velocity": 0.6, "physics": 0.7, "gev": 0.4, "monetize": 0.6},
            keywords=("learn", "learning", "feynman", "galen", "anki", "fsrs", "retention", "transfer", "explain-back", "rederive", "neuroforge", "palace", "synergy"),
            feynman_prompt="Explain the difference between passive fluency (reading an AI answer) and active transfer (re-deriving after a 3-day delay without hints).",
        ),
        # --- Frontier layer (specialized breakthroughs) ---
        SkillNode(
            id="small_model_posttraining",
            name="Local SLM SFT/LoRA, Distillation & Calibration",
            layer="frontier",
            prerequisites=("harness_distillation", "systems_latency_profiling", "bayesian_probabilistic_modeling"),
            goal_sensitivity={"upstream": 0.4, "z0live": 0.85, "rsi": 0.95, "limitless": 0.65, "velocity": 0.8, "physics": 0.85, "gev": 0.3, "monetize": 0.5},
            keywords=("sft", "lora", "qlora", "finetune", "distillation", "calibration", "openjev", "slm", "qwen", "hammer", "weights", "teacher"),
            feynman_prompt="Explain why compiling a deterministic program first and training a <=10k or 4B student strictly on the abstained residual beats end-to-end tiny-model replacement.",
        ),
        SkillNode(
            id="world_models_jepa",
            name="Latent World Models, JEPA & Representation Learning",
            layer="frontier",
            prerequisites=("bayesian_probabilistic_modeling", "small_model_posttraining"),
            goal_sensitivity={"upstream": 0.2, "z0live": 0.45, "rsi": 0.9, "limitless": 0.4, "velocity": 0.4, "physics": 0.55, "gev": 0.65, "monetize": 0.35},
            keywords=("jepa", "world-model", "vicreg", "sigreg", "latent", "embedding", "representation", "mushroom-body", "evolution-lab"),
            feynman_prompt="Diagnose why a JEPA risk head got 0.54 AUC on confounded Hermes turns and what data/label precondition must hold before training again.",
        ),
        SkillNode(
            id="formal_proof_lean",
            name="Formal Verification, Lean4 & Automated Theorem Proving",
            layer="frontier",
            prerequisites=("deterministic_verifiers", "small_model_posttraining"),
            goal_sensitivity={"upstream": 0.25, "z0live": 0.1, "rsi": 0.5, "limitless": 0.15, "velocity": 0.3, "physics": 1.0, "gev": 0.1, "monetize": 0.25},
            keywords=("lean", "lean4", "proof", "prover", "physics", "axiom", "theorem", "bend", "formal", "gdp-wired"),
            feynman_prompt="Explain how decoupling cheap GPU proof sampling from deterministic Lean kernel verification scales verified proofs/hour without hallucination risk.",
        ),
        SkillNode(
            id="spatial_3d_rendering",
            name="Real-Time 3D Graphics, WebGPU, Blender & Digital Twins",
            layer="frontier",
            prerequisites=("systems_latency_profiling",),
            goal_sensitivity={"upstream": 0.15, "z0live": 0.25, "rsi": 0.2, "limitless": 0.15, "velocity": 0.3, "physics": 0.2, "gev": 1.0, "monetize": 0.55},
            keywords=("gev", "blender", "threejs", "webgpu", "shader", "render", "optix", "3d", "twin", "earth", "atlas", "unrender"),
            feynman_prompt="Identify the dominant frame-time bottleneck between draw calls, shader complexity, and geometry streaming in a 60fps browser Earth twin.",
        ),
        SkillNode(
            id="product_taste_ux",
            name="High-Agency Product Taste & Minimal Cognitive-Load UX",
            layer="frontier",
            prerequisites=("problem_specification", "attention_bio_hygiene"),
            goal_sensitivity={"upstream": 0.55, "z0live": 0.9, "rsi": 0.5, "limitless": 0.85, "velocity": 0.55, "physics": 0.15, "gev": 0.85, "monetize": 0.9},
            keywords=("ux", "ui", "elements", "dash", "taste", "design", "mobile", "cockpit", "card", "brief", "visual", "portfolio"),
            feynman_prompt="Explain how to design a phone decision surface for 1 fovea and 4 working-memory slots so the user steers faster than typing.",
        ),
        SkillNode(
            id="distribution_monetization",
            name="Empirical Distribution, Positioning & Factory Monetization",
            layer="frontier",
            prerequisites=("product_taste_ux", "causal_refereeing"),
            goal_sensitivity={"upstream": 0.4, "z0live": 0.45, "rsi": 0.3, "limitless": 0.4, "velocity": 0.4, "physics": 0.1, "gev": 0.5, "monetize": 1.0},
            keywords=("monetize", "revenue", "factory-revenue", "pricing", "launch", "video", "growth", "customer", "market", "offer", "credits"),
            feynman_prompt="Define one falsifiable distribution test with a hard stop rule that proves willingness to pay before writing 1,000 lines of product code.",
        ),
    )
}

LANE_DEFAULT_SKILLS: dict[str, tuple[str, ...]] = {
    "upstream": ("upstream_architecture_taste", "deterministic_verifiers"),
    "z0live": ("realtime_voice_multilane", "systems_latency_profiling"),
    "rsi": ("causal_refereeing", "harness_distillation", "bayesian_probabilistic_modeling"),
    "limitless": ("attention_bio_hygiene", "learning_science_transfer"),
    "velocity": ("compute_tokenomics_allocation", "distributed_fleet_iac"),
    "default": ("deterministic_verifiers", "distributed_fleet_iac"),
    "physics": ("formal_proof_lean", "systems_latency_profiling"),
    "gev": ("spatial_3d_rendering", "systems_latency_profiling"),
    "monetize": ("distribution_monetization", "product_taste_ux"),
}


def goal_weight(goal_id: str, focus_lanes: frozenset[str] = DEFAULT_ACTIVE_FOCUS_LANES) -> float:
    base = float(NORTH_STAR_GOALS.get(goal_id, {}).get("weight", 3.0))
    return base * (ACTIVE_FOCUS_MULTIPLIER if goal_id in focus_lanes else 1.0)


def compute_shadow_prices(
    focus_lanes: frozenset[str] = DEFAULT_ACTIVE_FOCUS_LANES,
) -> dict[str, float]:
    """Shadow price v_k(w) = sum_g w_g * m_focus(g) * (dP(Y_g)/dS_k), normalized so max = 1.0."""
    raw: dict[str, float] = {}
    for sid, node in SKILL_DAG.items():
        val = 0.0
        for gid, sens in node.goal_sensitivity.items():
            val += goal_weight(gid, focus_lanes) * float(sens)
        raw[sid] = val
    top = max(raw.values()) if raw else 1.0
    return {k: round(v / max(top, 1e-9), 4) for k, v in sorted(raw.items(), key=lambda kv: (-kv[1], kv[0]))}


def infer_skills(text: str = "", lane: str = "", max_skills: int = 3) -> list[str]:
    """Deterministic keyword + lane tagger onto SKILL_DAG (zero LLM calls)."""
    low = (text or "").lower()
    scores: dict[str, int] = {}
    if low:
        for sid, node in SKILL_DAG.items():
            hits = sum(1 for kw in node.keywords if kw in low)
            if hits > 0:
                scores[sid] = hits
    ranked = [sid for sid, _ in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:max_skills]]
    if ranked:
        return ranked
    defaults = LANE_DEFAULT_SKILLS.get((lane or "").lower(), ("deterministic_verifiers",))
    return list(defaults[:max_skills])


def normalize_lane(raw: str | None) -> str:
    s = (raw or "").strip().lower()
    if not s:
        return "default"
    if any(k in s for k in ("upstream", "hermes-agent", "nous")):
        return "upstream"
    if any(k in s for k in ("z0live", "voice", "ripple", "dream-loop", "tv")):
        return "z0live"
    if any(k in s for k in ("rsi", "z0int", "z0eval", "jepa", "evolve", "memory", "recall", "z0id", "synergy")):
        return "rsi"
    if any(k in s for k in ("limitless", "noop", "oura", "feynman", "anki", "learn")):
        return "limitless"
    if any(k in s for k in ("physics", "lean", "prover")):
        return "physics"
    if any(k in s for k in ("gev", "gods-eye", "blender", "earth", "3d")):
        return "gev"
    if any(k in s for k in ("monetize", "revenue", "sales")):
        return "monetize"
    if any(k in s for k in ("sr", "kerdo", "router", "routing", "boat", "pc", "fleet", "velocity", "infra", "flow")):
        return "velocity"
    return "default"
