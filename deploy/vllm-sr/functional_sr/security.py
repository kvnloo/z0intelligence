"""Per-endpoint T0-T4 privacy and spend gate. Deterministic, fail closed, no LLM in the loop.

Tier table (policy/RULES.md 11-29, z0intelligence O18 #306; free lanes never see personal data):

  tier  meaning              may go to
  T0    public               free (mbp vllm-sr, Boat), local llama-server, paid seats
  T1    personal-safe        paid seats or local ONLY. Free only after a paid/local model anonymized it (sanitized flag)
  T2    sensitive            local only (never leaves Studio)
  T3    third-party          local only
  T4    secret               refused everywhere

A request's effective tier is the join of what the caller declared and what the content scan finds, so a caller can
raise but never lower it. No declared tier => T1 (ambiguous => not free). Paid never goes through vllm-sr
(Anthropic 400 + ToS), never spills unless allow_paid is true (O19), and Google/Gemini never touches a free lane.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field

from .registry import FREE_KINDS, GOOGLE_RE, TIERS, Endpoint, join, tier_rank

SANITIZERS = ("paid", "local")  # a free model may only see data that one of these anonymized first

# --- content scan -------------------------------------------------------------------------------------------------
_SECRET = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{24,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("assigned_secret", re.compile(r"(?i)\b(api[_-]?key|secret|passw(or)?d|passwd|token)\b\s*[:=]\s*[\"']?[^\s\"']{8,}")),
]
_PII = [
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("phone", re.compile(r"(?<!\d)(\+\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)")),
    ("ssn", re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)")),
    ("home_path", re.compile(r"(?:/Users|/home)/[A-Za-z0-9._-]+|~/\.(?:ssh|aws|gnupg|config|claude|hermes)")),
    ("tailnet_ip", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("private_hint", re.compile(r"(?i)\b(confidential|internal only|do not share|under nda|attorney[- ]client)\b")),
    ("card_number", re.compile(r"(?<!\d)(?:\d[ -]?){15,16}(?!\d)")),
]


def _luhn(digits: str) -> bool:
    s, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        s, alt = s + d, not alt
    return s % 10 == 0


def scan(text: str) -> tuple[str, list[str]]:
    """Return (tier found by content, marker names). Secrets => T4, PII/paths/private hints => T2, nothing => T0."""
    markers = [n for n, rx in _SECRET if rx.search(text)]
    if markers:
        return "T4", markers
    for n, rx in _PII:
        m = rx.search(text)
        if not m:
            continue
        if n == "card_number" and not _luhn(re.sub(r"\D", "", m.group(0))):
            continue
        markers.append(n)
    return ("T2" if markers else "T0"), markers


def extract_text(body: dict) -> str:
    """Every string that would leave the host: messages (all parts), prompt, input, tools, system, plus the strippable context keys."""
    parts: list[str] = []

    def walk(x):
        if isinstance(x, str):
            parts.append(x)
        elif isinstance(x, dict):
            for k, v in x.items():
                if k in ("model", "role", "stream", "temperature", "max_tokens", "n"):
                    continue
                walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v)

    walk({k: v for k, v in body.items() if k not in ("tier", "privacy_tier", "sanitized", "allow_paid")})
    return "\n".join(parts)


# --- classification -----------------------------------------------------------------------------------------------
def parse_tier(value) -> str | None:
    """'T0'..'T4' (case-insensitive, also 0..4). None for missing. ValueError for anything else (fail closed, no guessing)."""
    if value is None or value == "":
        return None
    v = str(value).strip().upper()
    if v.isdigit():
        v = "T" + v
    if v not in TIERS:
        raise ValueError(f"invalid privacy tier {value!r}; expected one of {', '.join(TIERS)}")
    return v


@dataclass
class Classification:
    declared: str | None
    detected: str
    effective: str          # what T2+ lanes are judged on
    free_tier: str          # what free lanes are judged on (effective, or T0 after a valid sanitize attestation)
    markers: list = field(default_factory=list)
    sanitized_by: str | None = None
    notes: list = field(default_factory=list)

    def public(self) -> dict:
        return {"declared": self.declared, "detected": self.detected, "effective": self.effective,
                "free_tier": self.free_tier, "markers": self.markers, "sanitized_by": self.sanitized_by, "notes": self.notes}


def classify(declared: str | None, text: str, sanitized: str | None = None, floor: str | None = None) -> Classification:
    """join(declared or T1, scan, lane floor). `sanitized` = "paid"|"local": the sanitizer that anonymized T1 text for a free lane."""
    detected, markers = scan(text)
    notes: list[str] = []
    base = declared or "T1"
    if declared is None:
        notes.append("no tier declared: treated as T1 (not free-lane eligible)")
    eff = join(base, detected, floor or "T0")
    if declared and tier_rank(detected) > tier_rank(declared):
        notes.append(f"content scan found {detected} markers ({', '.join(markers)}); declared {declared} cannot lower it")
    free_tier, by = eff, None
    if sanitized:
        s = str(sanitized).strip().lower()
        if s not in SANITIZERS:
            notes.append(f"sanitized={sanitized!r} ignored: must name the sanitizer lane ({'/'.join(SANITIZERS)})")
        elif declared != "T1":
            notes.append("sanitized attestation ignored: only an explicit T1 request can be anonymized for a free lane")
        elif detected != "T0":
            notes.append(f"sanitized attestation rejected: {', '.join(markers)} still present after anonymization")
        else:
            free_tier, by = "T0", s
            notes.append(f"T1 text attested anonymized by {s} model: free lanes see it as T0")
    return Classification(declared, detected, eff, free_tier, markers, by, notes)


# --- decisions ----------------------------------------------------------------------------------------------------
@dataclass
class Decision:
    allow: bool
    status: int = 200
    code: str = "ok"
    reason: str = ""

    def error(self, cls: Classification | None = None, lane: str | None = None, **extra) -> dict:
        e = {"type": "privacy_gate", "code": self.code, "message": self.reason, "param": "model"}
        if cls:
            e["tier"] = cls.effective
            e["classification"] = cls.public()
        if lane:
            e["lane"] = lane
        e.update(extra)
        return {"error": e}


ALLOW = Decision(True)
_PAID_MODEL = re.compile(r"(?i)\b(claude|opus|sonnet|haiku|fable|gpt-(?!oss)|sol\b|grok|codex)")


def allowed_lanes(tier: str, allow_paid: bool, free_ok: bool) -> list[str]:
    """Human-readable lane list for error payloads."""
    if tier == "T4":
        return []
    lanes = ["local"]
    if tier_rank(tier) <= 1 and allow_paid:
        lanes.append("paid")
    if free_ok:
        lanes += ["free"]
    return lanes


def authorize(ep: Endpoint, cls: Classification, allow_paid: bool, sr_urls: tuple = ()) -> Decision:
    """May a request classified as `cls` be sent to `ep`? First failing rule wins; every rule is independent of the others."""
    if cls.effective == "T4":
        return Decision(False, 403, "secret_refused", "T4 (secret) content is never sent to any model; remove the secret and retry")
    if ep.kind == "paid":
        if not allow_paid:
            return Decision(False, 403, "paid_spill_blocked",
                            f"{ep.id} is a paid seat and allow_paid is false (O19: no paid spill unless the request opts in)")
        if any(ep.base_url.rstrip("/").startswith(u.rstrip("/")) for u in sr_urls if u):
            return Decision(False, 403, "paid_via_sr_forbidden", "paid seats never route through vllm-sr (Anthropic 400 + ToS)")
        if tier_rank(cls.effective) > tier_rank(ep.ceiling):
            return Decision(False, 403, "tier_exceeds_lane",
                            f"{cls.effective} data may not go to a paid seat (ceiling {ep.ceiling}); use the local lane")
        if not ep.configured:
            return Decision(False, 503, "seat_unconfigured", f"{ep.id} has no bridge endpoint configured (FUNCTIONAL_SR_SEAT_BRIDGE_URL / seats.json)")
        return ALLOW
    if ep.kind in FREE_KINDS:
        if GOOGLE_RE.search(ep.model) or GOOGLE_RE.search(ep.id):
            return Decision(False, 403, "google_banned_on_free", f"{ep.id}: Google/Gemini models are banned on free lanes (Gemini only via agy)")
        if tier_rank(cls.free_tier) > tier_rank(ep.ceiling):
            return Decision(False, 403, "tier_exceeds_lane",
                            f"{cls.effective} data may not go to a free lane (T0 public only). Send X-Privacy-Tier: T0 for public data, "
                            f"or anonymize T1 text with a paid/local model and send X-Privacy-Tier: T1 + X-Privacy-Sanitized: paid|local")
        if _PAID_MODEL.search(ep.model) and ep.kind == "sr_free":
            return Decision(False, 403, "paid_via_sr_forbidden", f"{ep.model} looks like a paid model; paid never routes through vllm-sr")
        return ALLOW
    if ep.kind == "local":
        if tier_rank(cls.effective) > tier_rank(ep.ceiling):
            return Decision(False, 403, "tier_exceeds_lane", f"{cls.effective} data has no lane")
        return ALLOW
    return Decision(False, 403, "unknown_endpoint_kind", f"unknown endpoint kind {ep.kind!r}")


def check_request_model(model: str, sr_urls_hit: bool) -> Decision:
    """A request naming a paid model on a vllm-sr virtual endpoint is refused before any lookup."""
    if sr_urls_hit and _PAID_MODEL.search(model or ""):
        return Decision(False, 403, "paid_via_sr_forbidden", f"{model!r} is a paid model; paid never routes through vllm-sr")
    return ALLOW


# --- virtual models -----------------------------------------------------------------------------------------------
@dataclass
class Route:
    kind: str            # local | private | free-private | turbo | free | auto | m | b | endpoint
    arg: str = ""
    floor: str = "T0"    # tier the lane itself implies (vllm-sr/local => T2: caller asked for the private lane)
    implies_paid: bool = False
    pinned: bool = False


def parse_model(model: str) -> Route | None:
    m = (model or "").strip()
    if m.startswith("vllm-sr/"):
        rest = m[len("vllm-sr/"):]
    else:
        rest = None
    if rest is None:
        return Route("endpoint", m) if m else None
    if rest == "local":
        return Route("local", floor="T0")  # local accepts everything up to T3; floor stays T0 so T0 text still works
    if rest == "voltron":
        return Route("voltron", floor="T0")  # Studio local Voltron-1.3 Arm C Q4 MLX (:11531), T0-T3
    if rest == "private":
        return Route("private", implies_paid=True)
    if rest == "free-private":
        return Route("free-private")
    if rest in ("turbo", "free", "auto"):
        return Route(rest)
    if rest in ("groq", "groq-first"):
        return Route("free", "groq")
    if rest.startswith("free-"):
        return Route("free", rest)
    if rest.startswith("m/"):
        return Route("m", rest[2:])
    if rest.startswith("b/"):
        return Route("b", rest[2:], pinned=True)
    return None


# --- context stripping --------------------------------------------------------------------------------------------
STRIP_KEYS = ("brief", "tv_state", "exchanges")


def strip_to_bare_request(body: dict) -> tuple[dict, list[str]]:
    """T0 turbo calls are independent small units: drop the caller's session context (brief, tv_state, exchanges) so it
    can never reach a free provider. Removes those keys at top level and under metadata/extra_body, and any message
    whose `name` is one of them. Returns (new body, what was removed)."""
    out, removed = copy.deepcopy(body), []
    for k in STRIP_KEYS:
        if k in out:
            out.pop(k)
            removed.append(k)
    for holder in ("metadata", "extra_body", "context"):
        sub = out.get(holder)
        if isinstance(sub, dict):
            for k in STRIP_KEYS:
                if k in sub:
                    sub.pop(k)
                    removed.append(f"{holder}.{k}")
            if not sub:
                out.pop(holder)
    msgs = out.get("messages")
    if isinstance(msgs, list):
        keep = [m for m in msgs if not (isinstance(m, dict) and m.get("name") in STRIP_KEYS)]
        if len(keep) != len(msgs):
            removed.append(f"messages[{len(msgs) - len(keep)}]")
            out["messages"] = keep
    return out, removed
