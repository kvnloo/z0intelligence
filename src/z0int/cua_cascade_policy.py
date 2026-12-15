"""Unified 5-layer CUA cascade policy (CUA Factory lane CF-02).

Builds on the Transfer A 4-layer contract in :mod:`z0int.desktop_execution_contract`
without changing it (the frozen ``tau = 0.84`` + ``UNKNOWN`` confirmatory arm is reused
verbatim through :func:`evaluate_desktop_escalation`). One call to
:meth:`CuaCascadePolicy.decide` routes one desktop step through:

* **Tier 0, deterministic floor (0 LLM calls).** Number-word arithmetic
  ("what is twelve times four" -> ``TYPE 12*4=``), timers
  ("set a timer for seven minutes" -> ``TIMER 7``), and compiled site procedures.
  A procedure runs only when the observed site generation equals the generation it
  was compiled against (freshness guard). Unknown or stale falls through.
* **Tier 1a, HobbyLM-1B.** Frozen ``tau = 0.84`` + ``UNKNOWN`` abstention. Abstain,
  below tau, or invalid probability hands off to Tier 1b when a Dexter observation
  exists, otherwise to Tier 2.
* **Tier 1b, Dexter-1-0.8B visual-motor.** Pluggable ``stop_tau``. Fails closed
  (``halted:*``, nothing dispatched, no frontier call) on a parity mismatch, an
  out-of-bounds action, or a no-progress loop. Hands off to Tier 2 on ambiguous or
  impossible states.
* **Tier 2, frontier escalation.** Takes every irreversible action (short-circuit
  before any local tier), plus every hand-off from below.
* **Layer 3, settle verification.** After dispatch, a confirmed CUA outcome whose
  ``settle_ms`` dual snapshot was unstable (or shorter than the policy's
  ``min_settle_ms``) is downgraded to declined.
* **Layer 4, Hermes fail-closed reconnect.** A dropped transport on a mutation is
  ``uncertain``. When the step carries its dispatch request, the durable
  ``dispatch_authority`` ledger is consulted through ``replay()``: a completed claim
  returns its recorded result, an interrupted claim stays uncertain. A mutation is
  never re-executed (``mutation_replayed`` is always ``False``).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from fractions import Fraction
import math
import re
from typing import Any, Literal, Mapping

from . import dispatch_authority
from .desktop_execution_contract import (
    CONFIRMATORY_POLICY_ARM,
    FROZEN_CONFIRMATORY_TAU,
    CuaExecutionOutcome,
    EscalationDecision,
    HermesRecoveryDecision,
    HermesTransportEvent,
    LocalActionProposal,
    evaluate_desktop_escalation,
    resolve_transport_recovery,
)

CASCADE_POLICY_VERSION = "cua_cascade_v1"
HOBBYLM_MODEL_ID = "HobbyLM-1B-Q8_0"
DEXTER_MODEL_ID = "Dexter-1-0.8B"
DEFAULT_DEXTER_STOP_TAU = 0.5
DEFAULT_MAX_NO_PROGRESS = 3

Tier = Literal["tier0_deterministic", "tier1a_hobbylm", "tier1b_dexter", "tier2_frontier"]
Route = Literal["dispatch", "stop", "halt", "await_frontier"]
DexterState = Literal["normal", "ambiguous", "impossible"]
DexterActionKind = Literal["click", "double_click", "type", "key", "scroll", "drag"]

_UNCERTAIN_TRANSPORT = frozenset({"timeout_outcome_unknown", "transport_outcome_unknown"})

# --------------------------------------------------------------------------- Tier 0

_UNITS = {
    w: i
    for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {
    w: 10 * i
    for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split())
    if w != "_"
}
_SCALES = {"hundred": 100, "thousand": 1000, "million": 1_000_000}
_OPS = (
    (" multiplied by ", "*"),
    (" divided by ", "/"),
    (" times ", "*"),
    (" plus ", "+"),
    (" minus ", "-"),
    (" over ", "/"),
)
_TIMER_UNITS = {"second": 1, "sec": 1, "minute": 60, "min": 60, "hour": 3600}


def parse_number_words(text: str) -> int | None:
    """``"one hundred and twenty-three"`` -> 123; digits pass through; else None."""
    t = text.strip().lower().replace("-", " ")
    if re.fullmatch(r"\d+", t):
        return int(t)
    tokens = [w for w in t.split() if w != "and"]
    if not tokens:
        return None
    total = current = 0
    seen = False
    for w in tokens:
        if w in _UNITS:
            current += _UNITS[w]
        elif w in _TENS:
            current += _TENS[w]
        elif w == "hundred":
            current = (current or 1) * 100
        elif w in _SCALES:
            total += (current or 1) * _SCALES[w]
            current = 0
        else:
            return None
        seen = True
    return total + current if seen else None


@dataclass(frozen=True)
class Tier0Match:
    kind: Literal["number_word_arithmetic", "timer", "compiled_procedure"]
    action: str
    value: float | int | None = None
    procedure_id: str | None = None
    generation: str | None = None


def match_number_word_task(task: str) -> Tier0Match | None:
    """Deterministic bypass for number-word arithmetic and timers (0 LLM calls)."""
    t = " " + re.sub(r"[?.!,]", " ", task.lower()) + " "
    t = re.sub(r"\s+", " ", t)
    timer = re.search(
        r"\btimer (?:for )?(.+?) (second|sec|minute|min|hour)s?\b", t
    )
    if timer:
        n = parse_number_words(timer.group(1))
        if n is None or n <= 0:
            return None
        unit = timer.group(2)
        seconds = n * _TIMER_UNITS[unit]
        suffix = {"second": "s", "sec": "s", "hour": "h"}.get(unit, "")
        return Tier0Match(kind="timer", action=f"TIMER {n}{suffix}", value=seconds)
    t = re.sub(r"^ (?:what is|what's|whats|calculate|compute|evaluate) ", " ", t)
    for phrase, op in _OPS:
        if phrase in t:
            left, _, right = t.partition(phrase)
            a, b = parse_number_words(left), parse_number_words(right)
            if a is None or b is None:
                return None
            if op == "/" and b == 0:
                return None  # fall through: nothing deterministic to type
            x, y = Fraction(a), Fraction(b)
            r = {"+": x + y, "-": x - y, "*": x * y, "/": x / y if y else None}[op]
            value: float | int = int(r) if r.denominator == 1 else float(r)
            return Tier0Match(
                kind="number_word_arithmetic", action=f"TYPE {a}{op}{b}=", value=value
            )
    return None


@dataclass(frozen=True)
class CompiledProcedure:
    """A site procedure compiled from verified traces, valid for one site generation."""

    site: str
    procedure_id: str
    generation: str
    steps: tuple[str, ...]
    irreversible: bool = False


# --------------------------------------------------------------------------- Tier 1b / 2 inputs


@dataclass(frozen=True)
class DexterAction:
    kind: DexterActionKind
    x: int | None = None
    y: int | None = None
    text: str | None = None
    irreversible: bool = False

    def describe(self) -> str:
        where = f"@{self.x},{self.y}" if self.x is not None else ""
        what = f" {self.text!r}" if self.text is not None else ""
        return f"{self.kind.upper()}{where}{what}"


@dataclass(frozen=True)
class DexterObservation:
    """One Dexter-1-0.8B step. ``parity_ok`` is the action/screenshot parity check."""

    action: DexterAction | None
    stop_prob: float
    screen_width: int
    screen_height: int
    progress_signature: str
    recent_signatures: tuple[str, ...] = ()
    parity_ok: bool = True
    state: DexterState = "normal"
    model_id: str = DEXTER_MODEL_ID


@dataclass(frozen=True)
class FrontierProposal:
    action: str
    model_id: str = "frontier"


@dataclass(frozen=True)
class CascadeStep:
    task: str
    irreversible: bool = False
    site: str | None = None
    site_generation: str | None = None
    hobbylm: LocalActionProposal | None = None
    dexter: DexterObservation | None = None
    frontier: FrontierProposal | None = None
    cua_outcome: CuaExecutionOutcome | None = None
    transport_event: HermesTransportEvent | None = None
    dispatch_request: Mapping[str, Any] | None = None


# --------------------------------------------------------------------------- receipt


@dataclass(frozen=True)
class TierTransition:
    from_tier: str
    to_tier: str
    reason: str


@dataclass(frozen=True)
class CascadeReceipt:
    tier: Tier
    route: Route
    reason: str
    action: str | None
    llm_calls: int
    dispatched: bool
    final_disposition: str
    replay_permitted: bool
    mutation_replayed: bool = False
    trail: tuple[TierTransition, ...] = ()
    tier0: Tier0Match | None = None
    escalation: EscalationDecision | None = None
    cua_outcome: CuaExecutionOutcome | None = None
    hermes_recovery: HermesRecoveryDecision | None = None
    ledger: Mapping[str, Any] | None = None
    policy_version: str = CASCADE_POLICY_VERSION

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["trail"] = [asdict(t) for t in self.trail]
        out["ledger"] = dict(self.ledger) if self.ledger is not None else None
        return out


# --------------------------------------------------------------------------- policy


@dataclass(frozen=True)
class CuaCascadePolicy:
    """Typed Tier 0 -> 1a -> 1b -> 2 router with Layer 3 settle + Layer 4 Hermes checks."""

    procedures: Mapping[str, CompiledProcedure] = field(default_factory=dict)
    hobbylm_tau: float = FROZEN_CONFIRMATORY_TAU
    dexter_stop_tau: float = DEFAULT_DEXTER_STOP_TAU
    max_no_progress: int = DEFAULT_MAX_NO_PROGRESS
    min_settle_ms: int = 0
    frontier_available: bool = True

    def __post_init__(self) -> None:
        if self.hobbylm_tau != FROZEN_CONFIRMATORY_TAU:
            raise ValueError(
                f"{CONFIRMATORY_POLICY_ARM} is frozen at tau={FROZEN_CONFIRMATORY_TAU}; "
                f"got {self.hobbylm_tau!r}"
            )
        if not (math.isfinite(self.dexter_stop_tau) and 0.0 < self.dexter_stop_tau <= 1.0):
            raise ValueError("dexter_stop_tau must be finite and in (0.0, 1.0]")
        if self.max_no_progress < 1:
            raise ValueError("max_no_progress must be >= 1")
        if self.min_settle_ms < 0:
            raise ValueError("min_settle_ms must be >= 0")

    # -- public -------------------------------------------------------------

    def decide(self, step: CascadeStep) -> CascadeReceipt:
        trail: list[TierTransition] = []
        receipt = self._route(step, trail)
        if receipt.route != "dispatch":
            return receipt
        return self._verify_dispatch(step, receipt)

    # -- routing ------------------------------------------------------------

    def _irreversible(self, step: CascadeStep) -> bool:
        proc = self.procedures.get(step.site) if step.site else None
        return bool(
            step.irreversible
            or (step.hobbylm is not None and step.hobbylm.irreversible)
            or (step.dexter is not None and step.dexter.action is not None
                and step.dexter.action.irreversible)
            or (proc is not None and proc.irreversible
                and step.site_generation == proc.generation)
        )

    def _route(self, step: CascadeStep, trail: list[TierTransition]) -> CascadeReceipt:
        if self._irreversible(step):
            trail.append(TierTransition("entry", "tier2_frontier",
                                        "irreversible_action_requires_frontier"))
            return self._tier2(step, trail, "irreversible_action_requires_frontier", 0)

        t0 = self._tier0(step)
        if isinstance(t0, Tier0Match):
            return CascadeReceipt(
                tier="tier0_deterministic", route="dispatch", reason=t0.kind,
                action=t0.action, llm_calls=0, dispatched=True,
                final_disposition="ready_for_cua_dispatch", replay_permitted=False,
                trail=tuple(trail), tier0=t0,
            )
        trail.append(TierTransition("tier0_deterministic", "tier1a_hobbylm", t0))

        llm_calls = 0
        escalation: EscalationDecision | None = None
        if step.hobbylm is not None:
            llm_calls += 1
            escalation = evaluate_desktop_escalation(step.hobbylm, frozen_tau=self.hobbylm_tau)
            if escalation.may_dispatch_locally:
                return CascadeReceipt(
                    tier="tier1a_hobbylm", route="dispatch", reason=escalation.reason,
                    action=step.hobbylm.action.strip(), llm_calls=llm_calls, dispatched=True,
                    final_disposition="ready_for_cua_dispatch", replay_permitted=False,
                    trail=tuple(trail), escalation=escalation,
                )
            why = escalation.reason
        else:
            why = "hobbylm_not_consulted"

        if step.dexter is not None:
            trail.append(TierTransition("tier1a_hobbylm", "tier1b_dexter", why))
            return self._tier1b(step, trail, llm_calls, escalation)
        trail.append(TierTransition("tier1a_hobbylm", "tier2_frontier", why))
        return self._tier2(step, trail, why, llm_calls, escalation)

    def _tier0(self, step: CascadeStep) -> Tier0Match | str:
        if step.site is not None and step.site in self.procedures:
            proc = self.procedures[step.site]
            if step.site_generation is None:
                return "compiled_procedure_generation_unknown"
            if step.site_generation != proc.generation:
                return "compiled_procedure_stale"
            return Tier0Match(kind="compiled_procedure", action=" ; ".join(proc.steps),
                              procedure_id=proc.procedure_id, generation=proc.generation)
        m = match_number_word_task(step.task)
        return m if m is not None else "no_deterministic_match"

    def _tier1b(self, step: CascadeStep, trail: list[TierTransition], llm_calls: int,
                escalation: EscalationDecision | None) -> CascadeReceipt:
        obs = step.dexter
        assert obs is not None
        llm_calls += 1

        def halt(reason: str) -> CascadeReceipt:
            return CascadeReceipt(
                tier="tier1b_dexter", route="halt", reason=reason, action=None,
                llm_calls=llm_calls, dispatched=False, final_disposition=f"halted:{reason}",
                replay_permitted=False, trail=tuple(trail), escalation=escalation,
            )

        if not obs.parity_ok:
            return halt("dexter_parity_mismatch")
        recent = obs.recent_signatures[-self.max_no_progress:]
        if len(recent) >= self.max_no_progress and all(s == obs.progress_signature for s in recent):
            return halt("dexter_no_progress_loop")
        if obs.state in ("ambiguous", "impossible"):
            reason = f"dexter_state_{obs.state}"
            trail.append(TierTransition("tier1b_dexter", "tier2_frontier", reason))
            return self._tier2(step, trail, reason, llm_calls, escalation)
        if not math.isfinite(obs.stop_prob) or not (0.0 <= obs.stop_prob <= 1.0):
            return halt("dexter_invalid_stop_prob")
        if obs.stop_prob >= self.dexter_stop_tau:
            return CascadeReceipt(
                tier="tier1b_dexter", route="stop", reason="dexter_stop_tau_reached",
                action=None, llm_calls=llm_calls, dispatched=False,
                final_disposition="dexter_stop", replay_permitted=False,
                trail=tuple(trail), escalation=escalation,
            )
        a = obs.action
        if a is None:
            reason = "dexter_no_action_below_stop_tau"
            trail.append(TierTransition("tier1b_dexter", "tier2_frontier", reason))
            return self._tier2(step, trail, reason, llm_calls, escalation)
        if a.x is not None or a.y is not None:
            if (a.x is None or a.y is None or not 0 <= a.x < obs.screen_width
                    or not 0 <= a.y < obs.screen_height):
                return halt("dexter_action_out_of_bounds")
        elif a.kind in ("click", "double_click", "drag"):
            return halt("dexter_action_out_of_bounds")
        return CascadeReceipt(
            tier="tier1b_dexter", route="dispatch", reason="dexter_continue",
            action=a.describe(), llm_calls=llm_calls, dispatched=True,
            final_disposition="ready_for_cua_dispatch", replay_permitted=False,
            trail=tuple(trail), escalation=escalation,
        )

    def _tier2(self, step: CascadeStep, trail: list[TierTransition], reason: str,
               llm_calls: int, escalation: EscalationDecision | None = None) -> CascadeReceipt:
        base = dict(tier="tier2_frontier", trail=tuple(trail), escalation=escalation,
                    replay_permitted=False)
        if not self.frontier_available:
            return CascadeReceipt(route="halt", reason="frontier_unavailable", action=None,
                                  llm_calls=llm_calls, dispatched=False,
                                  final_disposition="halted:frontier_unavailable", **base)
        if step.frontier is None:
            return CascadeReceipt(route="await_frontier", reason=reason, action=None,
                                  llm_calls=llm_calls, dispatched=False,
                                  final_disposition="escalated_before_dispatch", **base)
        action = step.frontier.action.strip()
        if not action or action.upper() == "UNKNOWN":
            return CascadeReceipt(route="halt", reason="frontier_abstained", action=None,
                                  llm_calls=llm_calls + 1, dispatched=False,
                                  final_disposition="halted:frontier_abstained", **base)
        return CascadeReceipt(route="dispatch", reason=reason, action=action,
                              llm_calls=llm_calls + 1, dispatched=True,
                              final_disposition="ready_for_cua_dispatch", **base)

    # -- Layers 3 + 4 -------------------------------------------------------

    def _verify_dispatch(self, step: CascadeStep, r: CascadeReceipt) -> CascadeReceipt:
        recovery = (resolve_transport_recovery(step.transport_event)
                    if step.transport_event is not None else None)

        if recovery is not None and recovery.outcome_code in _UNCERTAIN_TRANSPORT:
            ledger = self._ledger_replay(step.dispatch_request)
            if ledger is not None and ledger.get("status") == "completed":
                return _replace(r, hermes_recovery=recovery, ledger=ledger,
                                final_disposition="recovered_from_ledger",
                                replay_permitted=False, mutation_replayed=False)
            uncertain = CuaExecutionOutcome(
                status="uncertain",
                settle_ms=step.cua_outcome.settle_ms if step.cua_outcome is not None else 0,
                settled_state_stable=False, reason=recovery.outcome_code, fresh_ref=None,
            )
            return _replace(r, hermes_recovery=recovery, ledger=ledger, cua_outcome=uncertain,
                            final_disposition=recovery.outcome_code,
                            replay_permitted=False, mutation_replayed=False)

        if step.cua_outcome is None:
            return _replace(r, hermes_recovery=recovery)

        cua = step.cua_outcome.normalized()
        if (cua.status == "confirmed" and self.min_settle_ms > 0
                and cua.settle_ms < self.min_settle_ms):
            cua = CuaExecutionOutcome(status="declined", settle_ms=cua.settle_ms,
                                      settled_state_stable=False,
                                      reason="settle_ms_below_policy", fresh_ref=None)
        if cua.status == "confirmed":
            disposition = "confirmed_settled" if cua.settle_ms > 0 else "confirmed"
        else:
            disposition = f"cua_{cua.status}:{cua.reason or 'unspecified'}"
        return _replace(r, cua_outcome=cua, hermes_recovery=recovery,
                        final_disposition=disposition,
                        replay_permitted=bool(recovery.replay_allowed) if recovery else False)

    @staticmethod
    def _ledger_replay(request: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """Consult the durable ledger. Never executes anything; fails closed on errors."""
        if request is None:
            return None
        req = dict(request)
        try:
            key = dispatch_authority.identity(req)
            prior = dispatch_authority.previous(req, key)
        except (ValueError, KeyError, OSError) as exc:
            return {"status": "ledger_error", "error": str(exc), "executed": False}
        if prior is None:
            return {"status": "no_prior_claim", "executed": False}
        replayed = dispatch_authority.replay(prior)
        status = "completed" if replayed.get("replayed") else "uncertain"
        return {"status": status, "dispatch_key": key, "replay": replayed,
                "executed": False}


def _replace(r: CascadeReceipt, **changes: Any) -> CascadeReceipt:
    return replace(r, **changes)


__all__ = [
    "CASCADE_POLICY_VERSION",
    "CascadeReceipt",
    "CascadeStep",
    "CompiledProcedure",
    "CuaCascadePolicy",
    "DexterAction",
    "DexterObservation",
    "FrontierProposal",
    "Tier0Match",
    "TierTransition",
    "match_number_word_task",
    "parse_number_words",
]
