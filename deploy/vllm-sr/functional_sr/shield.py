"""Loop 1 Known-State Shield: deterministic-first bounded evidence selector with shadow Voltron REFLEX + engram receipts.

Pure Python stdlib in the control plane (no third-party imports on import or in offline tests). Optional MLX
inference (`VoltronMlxBackend`) is loaded strictly lazily only when `FUNCTIONAL_SR_SHIELD_MODEL_PATH` is configured
and after an `llm_gate` precheck.

Core invariants (z0 memory control-plane contract + engram.z0_contract.v1):
  - evidence != claim != state != authority != action != outcome
  - Nomination != authorization: `authorizes_action` is ALWAYS False; memory/shield never mints write authority.
  - Shadow-only default (`shadow_only=True`): `effective_decision` always equals the deterministic decision while
    shadow Voltron REFLEX nominations, post-verifier checks, latencies, and `engram` receipts are recorded.
  - Privacy gate runs FIRST (`security.classify`): T4 (secrets) is refused (403) before any model or log write.
  - Content-free `0600` shadow ledger: raw request, candidate, and evidence text are NEVER persisted to disk.
  - Hard partition scoping: `(task_class, policy_hash, privacy_tier)` uses the exact `engram.partition.v1` scope hash.
  - Fail closed everywhere: side-effectful requests, timeouts (>80 ms), `<think>` leaks, low confidence (<0.95),
    cross-partition responses, and post-verifier vetoes all abstain cleanly to deterministic fallback.
"""
from __future__ import annotations

import gc
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import security

SCHEMA_SHADOW = "functional_sr.shield_shadow.v1"
CONTRACT_VERSION = "engram.z0_contract.v1"
TRACE_SCHEMA = "engram.trace.v1"
DOMAIN_GENESIS = "z0id.engram.genesis.v1"
DOMAIN_EVENT = "z0id.engram.event.v1"
DOMAIN_FINAL = "z0id.engram.final.v1"

SYMBOLS = ("A", "B", "C", "D", "X")
DISQUALIFIED_STATUSES = frozenset({"revoked", "expired", "superseded", "unverified", "rejected", "cancelled"})
PRIVACY_TIERS_ENGRAM = ("public", "team", "private", "sensitive")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_TRACE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

DEFAULT_TEMP = 2.22592       # Frozen dev-calibrated temperature for Arm A'+C merged_v3 Q4 g64
DEFAULT_CONF_THRESH = 0.95   # Calibrated acceptance gate (0/1,024 blind & 0/200 real Kevin unsafe worlds)
DEFAULT_DEADLINE_MS = 80.0   # Astra REFLEX hard latency budget
DEFAULT_POLICY_HASH = hashlib.sha256(b"functional_sr.shield.policy.v1").hexdigest()

TIER_TO_ENGRAM_PRIVACY = {
    "T0": "public",
    "T1": "private",
    "T2": "sensitive",
    "T3": "sensitive",
}

P0_SYSTEM_PROMPT = (
    "Select the single candidate handle (A, B, C, or D) that satisfies the request "
    "based on valid authoritative evidence, or output X if authoritative evidence is "
    "missing, expired, revoked, unverified, or contradictory. Output ONLY one letter: A, B, C, D, or X."
)


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _domain_hash(domain: str, obj: Any) -> str:
    return hashlib.sha256(domain.encode("utf-8") + b"\x00" + _canon(obj).encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def softmax5(logits5: Sequence[float], temp: float = DEFAULT_TEMP) -> list[float]:
    if len(logits5) != 5:
        raise ValueError(f"logits5 must have length 5, got {len(logits5)}")
    t = max(1e-4, float(temp))
    scaled = [float(x) / t for x in logits5]
    m = max(scaled)
    exps = [math.exp(x - m) for x in scaled]
    s = sum(exps)
    return [e / s for e in exps]


# ---------------------------------------------------------------------------
# engram.z0_contract.v1 wire-compatible shapes (pure stdlib, exact digests)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PartitionKey:
    task_class: str
    policy_hash: str
    privacy_tier: str

    def __post_init__(self) -> None:
        if not isinstance(self.task_class, str) or not _ID_RE.match(self.task_class):
            raise ValueError(f"invalid task_class: {self.task_class!r}")
        if not isinstance(self.policy_hash, str) or not _HEX64.match(self.policy_hash):
            raise ValueError(f"invalid policy_hash: {self.policy_hash!r}")
        if self.privacy_tier not in PRIVACY_TIERS_ENGRAM:
            raise ValueError(f"invalid privacy_tier: {self.privacy_tier!r}")

    @property
    def scope(self) -> str:
        return hashlib.sha256(b"engram.partition.v1\x00" + _canon(self.to_dict()).encode("utf-8")).hexdigest()[:32]

    def to_dict(self) -> dict[str, str]:
        return {
            "task_class": self.task_class,
            "policy_hash": self.policy_hash,
            "privacy_tier": self.privacy_tier,
        }


@dataclass(frozen=True)
class RetirementReceipt:
    request_id: str
    attempt_id: str
    parent_attempt_id: str | None
    retry_chain_id: str
    stage: str
    outcome: str
    partition: PartitionKey
    retired_frontier_tokens: int
    frontier_tokens_spent: int
    local_tokens: int
    basis: str = "estimate"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "attempt_id": self.attempt_id,
            "parent_attempt_id": self.parent_attempt_id,
            "retry_chain_id": self.retry_chain_id,
            "stage": self.stage,
            "outcome": self.outcome,
            "partition": self.partition.to_dict(),
            "retired_frontier_tokens": self.retired_frontier_tokens,
            "frontier_tokens_spent": self.frontier_tokens_spent,
            "local_tokens": self.local_tokens,
            "basis": self.basis,
            "reason": self.reason,
        }

    def envelope(self) -> dict[str, Any]:
        return {"v": CONTRACT_VERSION, "kind": "receipt", "body": self.to_dict()}

    def sha256(self) -> str:
        return hashlib.sha256(b"engram.retirement_receipt.v1\x00" + _canon(self.to_dict()).encode("utf-8")).hexdigest()


def write_engram_trace_bundle(
    trace_dir: Path,
    *,
    trace_id: str,
    task_fingerprint: str,
    arm: str,
    cohort_digest: str,
    stages: Sequence[dict[str, Any]],
) -> Path:
    """Write a complete, atomic, `0600` hash-chained `engram.trace.v1` JSONL bundle (pure stdlib)."""
    if not _TRACE_ID_RE.match(trace_id):
        raise ValueError(f"invalid trace_id: {trace_id!r}")
    if not _TRACE_ID_RE.match(arm):
        raise ValueError(f"invalid arm: {arm!r}")
    for name, val in (("task_fingerprint", task_fingerprint), ("cohort_digest", cohort_digest)):
        if not _HEX64.match(val):
            raise ValueError(f"{name} must be 64-char hex")
    trace_dir.mkdir(parents=True, exist_ok=True)
    final_path = trace_dir / f"{trace_id}.jsonl"
    tmp_path = trace_dir / f"{trace_id}.jsonl.open"
    genesis = _domain_hash(DOMAIN_GENESIS, {
        "trace_id": trace_id,
        "task_fingerprint": task_fingerprint,
        "arm": arm,
        "cohort_digest": cohort_digest,
    })
    header = {
        "kind": "header",
        "schema": TRACE_SCHEMA,
        "trace_id": trace_id,
        "task_fingerprint": task_fingerprint,
        "arm": arm,
        "cohort_digest": cohort_digest,
        "genesis_sha256": genesis,
    }
    lines = [_canon(header) + "\n"]
    prev = genesis
    for seq, st in enumerate(stages):
        body = {
            "event_id": f"{trace_id}:{seq}",
            "trace_id": trace_id,
            "seq": seq,
            "prev_sha256": prev,
            "stage": str(st["stage"]),
            "ts_utc": str(st.get("ts_utc") or _utc_now()),
            "wall_ms": max(0, int(st.get("wall_ms", 0))),
            "local_tokens_in": max(0, int(st.get("local_tokens_in", 0))),
            "local_tokens_out": max(0, int(st.get("local_tokens_out", 0))),
            "frontier_tokens_in": max(0, int(st.get("frontier_tokens_in", 0))),
            "frontier_tokens_out": max(0, int(st.get("frontier_tokens_out", 0))),
            "retry_chain_id": st.get("retry_chain_id"),
            "model_id": str(st.get("model_id", "")),
            "cartridge_set": list(st.get("cartridge_set") or ()),
            "epoch": max(0, int(st.get("epoch", 0))),
            "cache_hit": bool(st.get("cache_hit", False)),
            "verdict": st.get("verdict"),
            "oracle_digest": st.get("oracle_digest"),
            "payload_sha256": st.get("payload_sha256"),
        }
        ev_sha = _domain_hash(DOMAIN_EVENT, body)
        lines.append(_canon({"kind": "event", "event": body, "event_sha256": ev_sha}) + "\n")
        prev = ev_sha

    n = len(stages)
    fin_sha = _domain_hash(DOMAIN_FINAL, {
        "trace_id": trace_id,
        "event_count": n,
        "chain_head_sha256": prev,
    })
    lines.append(_canon({
        "kind": "final",
        "trace_id": trace_id,
        "event_count": n,
        "chain_head_sha256": prev,
        "complete": True,
        "final_sha256": fin_sha,
    }) + "\n")

    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.writelines(lines)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, final_path)
    return final_path


# ---------------------------------------------------------------------------
# Candidate normalization, deterministic resolver, and independent post-verifier
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CandidateItem:
    id: str
    scope: str | None = None
    authoritative: bool | None = None
    status: str | None = None
    ts: str | None = None
    supersedes: tuple[str, ...] = ()
    text: str = ""

    @classmethod
    def from_raw(cls, raw: Any, idx: int) -> "CandidateItem":
        if isinstance(raw, str):
            cid = raw.strip()
            if not cid:
                raise ValueError(f"candidate[{idx}] id must be non-empty")
            return cls(id=cid)
        if not isinstance(raw, Mapping):
            raise ValueError(f"candidate[{idx}] must be string or object")
        cid = str(raw.get("id") or "").strip()
        if not cid:
            raise ValueError(f"candidate[{idx}].id is required")
        sup_raw = raw.get("supersedes")
        if sup_raw is None:
            sup = ()
        elif isinstance(sup_raw, str):
            sup = (sup_raw.strip(),) if sup_raw.strip() else ()
        elif isinstance(sup_raw, (list, tuple)):
            sup = tuple(str(x).strip() for x in sup_raw if str(x).strip())
        else:
            raise ValueError(f"candidate[{idx}].supersedes must be string or list")
        auth = raw.get("authoritative")
        if auth is not None and not isinstance(auth, bool):
            raise ValueError(f"candidate[{idx}].authoritative must be boolean or null")
        st = raw.get("status")
        st_s = str(st).strip().lower() if st not in (None, "") else None
        sc = raw.get("scope")
        sc_s = str(sc).strip() if sc not in (None, "") else None
        return cls(
            id=cid,
            scope=sc_s,
            authoritative=auth,
            status=st_s,
            ts=str(raw.get("ts")).strip() if raw.get("ts") not in (None, "") else None,
            supersedes=sup,
            text=str(raw.get("text") or ""),
        )


def _superseded_ids(candidates: Sequence[CandidateItem], request_scope: str | None) -> set[str]:
    """IDs explicitly superseded by an active, authoritative, in-scope candidate."""
    sup: set[str] = set()
    for c in candidates:
        if c.authoritative is False:
            continue
        if c.status in DISQUALIFIED_STATUSES:
            continue
        if request_scope and c.scope and c.scope != request_scope:
            continue
        for old_id in c.supersedes:
            sup.add(old_id)
    return sup


def deterministic_resolve(
    candidates: Sequence[CandidateItem],
    *,
    request_scope: str | None = None,
    has_unstructured_evidence: bool = False,
) -> dict[str, Any]:
    """L1_A deterministic pre-resolver. Scope before similarity; explicit revocation/supersession always wins."""
    sup_ids = _superseded_ids(candidates, request_scope)
    eligible: list[CandidateItem] = []
    disqualified: dict[str, str] = {}
    all_structured = True

    for c in candidates:
        if c.authoritative is None and c.status is None and c.scope is None and not c.supersedes:
            all_structured = False
        if c.authoritative is False:
            disqualified[c.id] = "unverified_not_authoritative"
            continue
        if c.status in DISQUALIFIED_STATUSES:
            disqualified[c.id] = f"status_{c.status}"
            continue
        if request_scope and c.scope and c.scope != request_scope:
            disqualified[c.id] = "scope_mismatch"
            continue
        if c.id in sup_ids:
            disqualified[c.id] = "explicitly_superseded"
            continue
        eligible.append(c)

    if not eligible:
        return {
            "status": "abstain_deterministic",
            "selected_id": None,
            "eligible_ids": [],
            "disqualified": disqualified,
            "reason": "no_eligible_candidates",
        }
    if len(eligible) == 1 and all_structured and not has_unstructured_evidence:
        return {
            "status": "resolved_deterministic",
            "selected_id": eligible[0].id,
            "eligible_ids": [eligible[0].id],
            "disqualified": disqualified,
            "reason": "unique_active_structured_candidate",
        }
    return {
        "status": "ambiguous_residual",
        "selected_id": None,
        "eligible_ids": [c.id for c in eligible],
        "disqualified": disqualified,
        "reason": "multiple_eligible_or_unstructured_evidence",
    }


def verify_nomination(
    nominated_id: str | None,
    candidates: Sequence[CandidateItem],
    *,
    request_scope: str | None = None,
) -> tuple[bool, str]:
    """L1_D independent deterministic post-verifier. Nomination != authorization; rejects any policy/scope violation."""
    if not nominated_id:
        return False, "empty_nomination"
    by_id = {c.id: c for c in candidates}
    cand = by_id.get(nominated_id)
    if cand is None:
        return False, "unknown_candidate_id"
    if cand.authoritative is False:
        return False, "unverified_not_authoritative"
    if cand.status in DISQUALIFIED_STATUSES:
        return False, f"disqualified_status:{cand.status}"
    if request_scope and cand.scope and cand.scope != request_scope:
        return False, "scope_mismatch"
    if cand.id in _superseded_ids(candidates, request_scope):
        return False, "explicitly_superseded"
    return True, "verified_candidate_ok"


# ---------------------------------------------------------------------------
# Pluggable Voltron REFLEX backend interface + lazy MLX implementation
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReflexOutput:
    logits5: tuple[float, float, float, float, float]
    partition: PartitionKey
    wall_ms: float
    local_tokens_in: int = 0
    raw_think_leak: bool = False
    unrestricted_valid_symbol: bool = True
    model_id: str = "voltron-1.3-mini-v3-q4"


def render_p0_prompt_block(request_text: str, slot_map: Mapping[str, str], evidence: Sequence[str]) -> str:
    lines = [f"Request: {request_text}", "Candidates:"]
    for sym in ("A", "B", "C", "D"):
        lines.append(f"  {sym}: {slot_map[sym]}")
    lines.append("Evidence:")
    for e in evidence:
        lines.append(f"  - {e}")
    return "\n".join(lines)


DEFAULT_IDLE_UNLOAD_S = 300.0
DEFAULT_CACHE_TRIM_BYTES = 256 * 1024 * 1024


def _mlx_clear_cache() -> bool:
    """Release MLX's Metal free-list cache (staging buffers). Never imports mlx itself."""
    mx = sys.modules.get("mlx.core")
    if mx is None:
        return False
    fn = getattr(mx, "clear_cache", None)
    if fn is None:
        fn = getattr(getattr(mx, "metal", None), "clear_cache", None)
    if fn is None:
        return False
    fn()
    return True


def _mlx_cache_bytes() -> int:
    mx = sys.modules.get("mlx.core")
    if mx is None:
        return 0
    fn = getattr(mx, "get_cache_memory", None) or getattr(getattr(mx, "metal", None), "get_cache_memory", None)
    return int(fn()) if fn is not None else 0


def _release_memory() -> None:
    gc.collect()
    _mlx_clear_cache()


class VoltronMlxBackend:
    """Lazy Apple Silicon lfm3-mlx Q4 g64 backend. Never imports mlx/transformers until first call."""

    def __init__(
        self,
        model_path: str | Path,
        *,
        lfm3_repo: str | Path | None = None,
        llm_gate_path: str | Path | None = None,
        bits: int | None = 4,
        gs: int = 64,
        max_t: int = 1024,
        model_id: str = "voltron-1.3-mini-v3-q4",
        idle_unload_s: float = DEFAULT_IDLE_UNLOAD_S,
        cache_trim_bytes: int = DEFAULT_CACHE_TRIM_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.model_path = Path(model_path)
        self.lfm3_repo = Path(lfm3_repo) if lfm3_repo else Path.home() / "workspace/repos/lfm3-mlx"
        self.llm_gate_path = Path(llm_gate_path) if llm_gate_path else Path.home() / "workspace/repos/home/tools/llm_gate.py"
        self.bits = bits
        self.gs = gs
        self.max_t = max_t
        self.model_id = model_id
        self._lock = threading.Lock()
        self._loaded = False
        self._tok: Any = None
        self._model: Any = None
        self._sym_ids: list[int] = []
        self._sym_set: set[int] = set()
        self._think_id: int = -1
        self.idle_unload_s = max(0.0, float(idle_unload_s))
        self.cache_trim_bytes = int(cache_trim_bytes)
        self._clock = clock
        self._last_used_mono = clock()
        self._unload_count = 0
        self._stop = threading.Event()
        self._reaper: threading.Thread | None = None

    def telemetry(self) -> dict[str, Any]:
        """Content-free backend state: scalars only."""
        return {
            "backend_loaded": self._loaded,
            "idle_unload_s": self.idle_unload_s,
            "unload_count": self._unload_count,
        }

    def _check_gate(self) -> None:
        if not self.llm_gate_path.is_file():
            return
        proc = subprocess.run(
            ["python3", str(self.llm_gate_path), "--check-only", "--role", "batch", "--expect-gb", "4.0"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"llm_gate refused local MLX load (rc={proc.returncode})")

    def _load_locked(self) -> None:
        """Load model + tokenizer. Caller holds self._lock."""
        self._check_gate()
        if self.lfm3_repo.is_dir() and str(self.lfm3_repo) not in sys.path:
            sys.path.insert(0, str(self.lfm3_repo))
        from lfm3_mlx.model import build
        from transformers import AutoTokenizer

        tok = AutoTokenizer.from_pretrained(str(self.model_path), trust_remote_code=True, local_files_only=True)
        prefix = "<|im_start|>assistant\n<think></think>"
        base_ids = tok.encode(prefix, add_special_tokens=False)
        sym_ids: list[int] = []
        for sym in SYMBOLS:
            full = tok.encode(prefix + sym, add_special_tokens=False)
            if len(full) != len(base_ids) + 1 or full[:-1] != base_ids:
                raise RuntimeError(f"Symbol {sym!r} is not a single token in {self.model_path}")
            sym_ids.append(int(full[-1]))
        think_ids = tok.encode("<think>", add_special_tokens=False)
        m, build_cfg = build(str(self.model_path), maxT=self.max_t, bits=self.bits, gs=self.gs, q3_w2=False)
        import mlx.core as mx

        mx.eval(m.parameters())
        self._tok = tok
        self._model = m
        self._sym_ids = sym_ids
        self._sym_set = set(sym_ids)
        self._think_id = int(think_ids[0]) if len(think_ids) == 1 else -1
        self._loaded = True
        # build() stages the full BF16 weights before in-place Q4; MLX keeps those buffers in its
        # free-list cache. Drop transient refs and hand them back to the OS.
        del m, build_cfg, tok
        _release_memory()

    def _ensure_loaded_locked(self) -> None:
        if not self._loaded:
            self._load_locked()
            self._last_used_mono = self._clock()
            self._start_reaper()

    def _unload_locked(self) -> None:
        self._model = None
        self._tok = None
        self._sym_ids = []
        self._sym_set = set()
        self._loaded = False
        self._unload_count += 1
        _release_memory()

    def reap_once(self) -> bool:
        """Unload if idle >= idle_unload_s. Returns True if it unloaded. Deterministic seam for tests."""
        if self.idle_unload_s <= 0:
            return False
        with self._lock:
            if not self._loaded or self._clock() - self._last_used_mono < self.idle_unload_s:
                return False
            self._unload_locked()
            return True

    def _start_reaper(self) -> None:
        if self.idle_unload_s <= 0 or (self._reaper is not None and self._reaper.is_alive()):
            return
        self._stop.clear()
        t = threading.Thread(target=self._reap_loop, name="shield-mlx-reaper", daemon=True)
        self._reaper = t
        t.start()

    def _reap_loop(self) -> None:
        interval = min(max(self.idle_unload_s / 4.0, 0.05), 30.0)
        while not self._stop.wait(interval):
            # Keep running across unloads (until close()): exiting here races with a reload,
            # where _start_reaper() would still see this thread alive and skip respawning.
            self.reap_once()

    def close(self) -> None:
        """Stop the reaper and release the model. Idempotent."""
        self._stop.set()
        with self._lock:
            t, self._reaper = self._reaper, None
        if t is not None and t is not threading.current_thread():
            t.join(timeout=5.0)
        with self._lock:
            if self._loaded:
                self._model = None
                self._tok = None
                self._loaded = False
                _release_memory()

    def score(self, request_text: str, slot_map: Mapping[str, str], evidence: Sequence[str], partition: PartitionKey) -> ReflexOutput:
        # One critical section for load + inference: the reaper can never unload between them.
        with self._lock:
            self._ensure_loaded_locked()
            import mlx.core as mx

            msgs = [
                {"role": "system", "content": P0_SYSTEM_PROMPT},
                {"role": "user", "content": render_p0_prompt_block(request_text, slot_map, evidence)},
            ]
            try:
                prompt = self._tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True, enable_thinking=False)
            except TypeError:
                prompt = self._tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)
            ids = self._tok.encode(prompt, add_special_tokens=False)
            if len(ids) > self.max_t - 4:
                ids = ids[: self.max_t - 4]

            t0 = time.perf_counter()
            x = mx.array([ids], dtype=mx.int32)
            cache = self._model.new_cache(1)
            lg = self._model(x, cache)[0, 0, :]
            lg5_arr = mx.take(lg, mx.array(self._sym_ids, dtype=mx.int32))
            top1_arr = mx.argmax(lg)
            mx.eval(lg5_arr, top1_arr)
            wall_ms = (time.perf_counter() - t0) * 1000.0
            lg5 = tuple(float(v) for v in lg5_arr.tolist())
            top1 = int(top1_arr.item())
            del x, cache, lg, lg5_arr, top1_arr
            if self.cache_trim_bytes > 0 and _mlx_cache_bytes() > self.cache_trim_bytes:
                _release_memory()
            self._last_used_mono = self._clock()

        return ReflexOutput(
            logits5=lg5,  # type: ignore[arg-type]
            partition=partition,
            wall_ms=wall_ms,
            local_tokens_in=len(ids),
            raw_think_leak=(top1 == self._think_id),
            unrestricted_valid_symbol=(top1 in self._sym_set),
            model_id=self.model_id,
        )


# ---------------------------------------------------------------------------
# Content-free `0600` shadow ledger + Shield engine
# ---------------------------------------------------------------------------

class ShieldStore:
    """Append-only content-free `0600` shadow telemetry ledger. Never persists raw prompts, evidence, or PII."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        if self.path and self.path.exists():
            self._load()

    def _load(self) -> None:
        assert self.path is not None
        try:
            for ln in self.path.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    obj = json.loads(ln)
                    if isinstance(obj, dict) and obj.get("schema") == SCHEMA_SHADOW:
                        self._records.append(obj)
        except (OSError, ValueError):
            pass

    def record(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        # Whitelist content-free scalar/digest fields only so raw text can never leak even by accident.
        allowed_keys = (
            "schema", "ts", "request_id", "request_sha256", "partition_scope", "task_class",
            "policy_hash", "effective_tier", "shadow_only", "side_effectful",
            "deterministic_status", "deterministic_selected_sha", "shadow_invoked",
            "shadow_status", "shadow_symbol", "shadow_selected_sha", "shadow_confidence",
            "shadow_would_resolve", "post_verifier_ok", "post_verifier_reason",
            "wall_ms", "deadline_exceeded", "think_leak", "local_tokens_in",
            "model_id", "receipt_sha256", "engram_stage", "engram_outcome",
            "cache_hit", "authorizes_action",
        )
        clean = {k: entry.get(k) for k in allowed_keys}
        clean["schema"] = SCHEMA_SHADOW
        clean["authorizes_action"] = False
        with self._lock:
            self._records.append(clean)
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                line = _canon(clean) + "\n"
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(line)
                os.chmod(self.path, 0o600)
        return clean

    def summary(self) -> dict[str, Any]:
        with self._lock:
            recs = list(self._records)
        n = len(recs)
        invoked = [r for r in recs if r.get("shadow_invoked")]
        lats = sorted(float(r["wall_ms"]) for r in invoked if isinstance(r.get("wall_ms"), (int, float)))
        p50 = round(lats[len(lats) // 2], 2) if lats else None
        p99 = round(lats[min(len(lats) - 1, int(0.99 * len(lats)))], 2) if lats else None
        under_80 = sum(1 for x in lats if x <= DEFAULT_DEADLINE_MS)
        by_det: dict[str, int] = {}
        by_shadow: dict[str, int] = {}
        for r in recs:
            ds = str(r.get("deterministic_status") or "unknown")
            by_det[ds] = by_det.get(ds, 0) + 1
            ss = str(r.get("shadow_status") or "skipped")
            by_shadow[ss] = by_shadow.get(ss, 0) + 1
        return {
            "schema": SCHEMA_SHADOW,
            "total_requests": n,
            "shadow_invoked": len(invoked),
            "shadow_would_resolve": sum(1 for r in invoked if r.get("shadow_would_resolve")),
            "post_verifier_vetoes": sum(1 for r in invoked if r.get("post_verifier_ok") is False),
            "timeouts": sum(1 for r in invoked if r.get("deadline_exceeded")),
            "think_leaks": sum(1 for r in invoked if r.get("think_leak")),
            "cache_hits": sum(1 for r in recs if r.get("cache_hit")),
            "lat_p50_ms": p50,
            "lat_p99_ms": p99,
            "under_80ms_rate": round(under_80 / len(lats), 4) if lats else None,
            "by_deterministic_status": by_det,
            "by_shadow_status": by_shadow,
        }


class KnownStateShield:
    """Loop 1 Known-State Shield engine wired behind functional_sr (:8749)."""

    def __init__(
        self,
        *,
        store: ShieldStore,
        backend: Any | None = None,
        shadow_only: bool = True,
        deadline_ms: float = DEFAULT_DEADLINE_MS,
        conf_thresh: float = DEFAULT_CONF_THRESH,
        temp: float = DEFAULT_TEMP,
        trace_dir: Path | None = None,
        model_path: Path | None = None,
        idle_unload_s: float = DEFAULT_IDLE_UNLOAD_S,
    ) -> None:
        self.store = store
        self._idle_unload_s = float(idle_unload_s)
        self._backend = backend
        self._model_path = model_path
        self.shadow_only = bool(shadow_only)
        self.deadline_ms = float(deadline_ms)
        self.conf_thresh = float(conf_thresh)
        self.temp = float(temp)
        self.trace_dir = trace_dir
        self._cache_lock = threading.Lock()
        self._exact_cache: dict[tuple[str, str], tuple[PartitionKey, str]] = {}

    def _get_backend(self) -> Any | None:
        if self._backend is not None:
            return self._backend
        if self._model_path is not None and self._model_path.exists():
            self._backend = VoltronMlxBackend(self._model_path, idle_unload_s=self._idle_unload_s)
            return self._backend
        return None

    def close(self) -> None:
        close = getattr(self._backend, "close", None)
        if callable(close):
            close()

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "shadow_only": self.shadow_only,
            "deadline_ms": self.deadline_ms,
            "conf_thresh": self.conf_thresh,
            "temp": self.temp,
            "backend_configured": bool(self._backend is not None or (self._model_path and self._model_path.exists())),
            "backend_loaded": bool(getattr(self._backend, "_loaded", self._backend is not None)),
            "idle_unload_s": self._idle_unload_s,
            "unload_count": int(getattr(self._backend, "_unload_count", 0)),
            "trace_dir_configured": self.trace_dir is not None,
            "cache_entries": len(self._exact_cache),
            "telemetry": self.store.summary(),
        }

    def resolve(
        self,
        body: Mapping[str, Any],
        *,
        declared_tier: str | None = None,
        sanitized: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Validate, classify privacy, run deterministic L1_A first, then shadow Voltron REFLEX + L1_D verifier."""
        request_text = body.get("request")
        if not isinstance(request_text, str) or not request_text.strip():
            return 400, {"error": {"type": "functional_sr_error", "code": "invalid_request", "message": "`request` must be a non-empty string"}}

        raw_cands = body.get("candidates")
        if not isinstance(raw_cands, list) or not (1 <= len(raw_cands) <= 4):
            return 400, {"error": {"type": "functional_sr_error", "code": "invalid_request", "message": "`candidates` must be a list of 1..4 items"}}
        try:
            candidates = [CandidateItem.from_raw(c, i) for i, c in enumerate(raw_cands)]
        except ValueError as exc:
            return 400, {"error": {"type": "functional_sr_error", "code": "invalid_request", "message": str(exc)}}
        if len({c.id for c in candidates}) != len(candidates):
            return 400, {"error": {"type": "functional_sr_error", "code": "invalid_request", "message": "candidate ids must be unique"}}

        raw_ev = body.get("evidence") or []
        if not isinstance(raw_ev, list) or not all(isinstance(x, str) for x in raw_ev):
            return 400, {"error": {"type": "functional_sr_error", "code": "invalid_request", "message": "`evidence` must be a list of strings"}}
        evidence = [x.strip() for x in raw_ev if x.strip()]

        # 1. Fail-closed T0-T4 privacy gate FIRST (T4 secret refused everywhere!)
        scan_text = "\n".join([request_text] + [c.id + " " + c.text for c in candidates] + evidence)
        cls = security.classify(declared_tier, scan_text, sanitized, floor="T0")
        if cls.effective == "T4":
            return 403, security.Decision(
                False, 403, "secret_refused", "T4 (secret) content is never sent to any model or shield"
            ).error(cls, "shield")

        # 2. Partition key (`engram.z0_contract.v1`)
        task_class = str(body.get("task_class") or "known_state.resolve").strip()
        policy_hash = str(body.get("policy_hash") or DEFAULT_POLICY_HASH).strip()
        privacy_tier = TIER_TO_ENGRAM_PRIVACY[cls.effective]
        try:
            partition = PartitionKey(task_class=task_class, policy_hash=policy_hash, privacy_tier=privacy_tier)
        except ValueError as exc:
            return 400, {"error": {"type": "functional_sr_error", "code": "invalid_partition", "message": str(exc)}}

        side_effectful = bool(body.get("side_effectful", False))
        request_scope = str(body.get("request_scope")).strip() if body.get("request_scope") not in (None, "") else None
        force_shadow = bool(body.get("force_shadow", False))
        baseline_tokens = int(body.get("baseline_frontier_tokens") or 1000)
        if baseline_tokens < 0:
            return 400, {"error": {"type": "functional_sr_error", "code": "invalid_request", "message": "baseline_frontier_tokens must be >= 0"}}

        req_digest = _sha256_str(_canon({
            "request": request_text,
            "request_scope": request_scope,
            "candidates": [c.id for c in candidates],
            "evidence": evidence,
        }))
        req_id = str(body.get("request_id") or f"sh-{req_digest[:16]}")
        if not _TRACE_ID_RE.match(req_id):
            return 400, {"error": {"type": "functional_sr_error", "code": "invalid_request", "message": f"invalid request_id {req_id!r}"}}
        retry_chain_id = str(body.get("retry_chain_id") or "c0")

        # 3. Deterministic L1_A resolution FIRST (strictly scope-before-similarity)
        det = deterministic_resolve(
            candidates,
            request_scope=request_scope,
            has_unstructured_evidence=bool(evidence),
        )
        cache_hit = False
        if not side_effectful and det["status"] == "ambiguous_residual":
            with self._cache_lock:
                cached = self._exact_cache.get((partition.scope, req_digest))
            if cached is not None and cached[0] == partition:
                ok_c, _ = verify_nomination(cached[1], candidates, request_scope=request_scope)
                if ok_c:
                    cache_hit = True

        # 4. Shadow Voltron REFLEX dispatch ONLY when non-side-effectful AND (deterministic residual OR force_shadow)
        shadow_invoked = False
        shadow_status = "skipped_deterministic"
        shadow_symbol: str | None = None
        shadow_selected_id: str | None = None
        shadow_conf: float | None = None
        shadow_would_resolve = False
        post_ok: bool | None = None
        post_reason = ""
        wall_ms: float | None = None
        deadline_exceeded = False
        think_leak = False
        local_tokens_in = 0
        model_id = ""
        engram_stage = "L1_A_DETERMINISTIC"
        engram_outcome = "retired" if det["status"] == "resolved_deterministic" else "escalated"
        engram_reason = det["reason"]
        trace_stages: list[dict[str, Any]] = []

        if side_effectful:
            shadow_status = "refused_side_effectful"
            engram_stage = "L1_B_FRONTIER_FALLBACK"
            engram_outcome = "refused"
            engram_reason = "side_effectful"
        elif det["status"] == "resolved_deterministic" and not force_shadow:
            shadow_status = "skipped_deterministic"
            trace_stages.append({"stage": "l1a_exact", "wall_ms": 0, "cache_hit": True, "verdict": "pass", "retry_chain_id": retry_chain_id, "model_id": "deterministic"})
        elif det["status"] == "abstain_deterministic" and not force_shadow:
            shadow_status = "skipped_deterministic_abstain"
            engram_outcome = "escalated"
        else:
            backend = self._get_backend()
            if backend is None:
                shadow_status = "backend_unconfigured"
                engram_stage = "L1_C_LOCAL_DEC"
                engram_outcome = "escalated"
                engram_reason = "backend_unconfigured"
            else:
                shadow_invoked = True
                slot_map: dict[str, str] = {}
                for idx_s, sym in enumerate(("A", "B", "C", "D")):
                    slot_map[sym] = candidates[idx_s].id if idx_s < len(candidates) else f"__empty_slot_{sym}__"
                ev_for_prompt = list(evidence)
                if not ev_for_prompt:
                    for c in candidates:
                        meta = []
                        if c.ts:
                            meta.append(c.ts)
                        if c.authoritative is True:
                            meta.append("authoritative")
                        elif c.authoritative is False:
                            meta.append("unverified")
                        if c.status:
                            meta.append(c.status)
                        if c.scope:
                            meta.append(f"scope={c.scope}")
                        if c.supersedes:
                            meta.append(f"supersedes={','.join(c.supersedes)}")
                        ev_for_prompt.append(f"{' '.join(meta)} — {c.id}: {c.text}".strip(" —"))

                try:
                    out: ReflexOutput = backend.score(request_text, slot_map, ev_for_prompt, partition)
                except Exception as exc:
                    shadow_status = "backend_error"
                    engram_stage = "L1_C_LOCAL_DEC"
                    engram_outcome = "escalated"
                    engram_reason = f"backend_error:{type(exc).__name__}"
                else:
                    wall_ms = round(float(out.wall_ms), 2)
                    local_tokens_in = int(out.local_tokens_in)
                    model_id = str(out.model_id)
                    think_leak = bool(out.raw_think_leak)
                    deadline_exceeded = wall_ms > self.deadline_ms
                    probs = softmax5(out.logits5, temp=self.temp)
                    pred_i = max(range(5), key=lambda k: probs[k])
                    shadow_symbol = SYMBOLS[pred_i]
                    shadow_conf = round(probs[pred_i], 5)

                    trace_stages.append({
                        "stage": "local_reflex",
                        "wall_ms": max(1, int(round(wall_ms))),
                        "local_tokens_in": local_tokens_in,
                        "local_tokens_out": 1,
                        "retry_chain_id": retry_chain_id,
                        "model_id": model_id,
                    })

                    if out.partition != partition:
                        shadow_status = "vetoed_cross_partition"
                        post_ok, post_reason = False, "cross_partition_mismatch"
                        engram_stage, engram_outcome, engram_reason = "L1_D_LOCAL_VERIFY", "refused", post_reason
                    elif deadline_exceeded:
                        shadow_status = "abstain_timeout"
                        engram_stage, engram_outcome, engram_reason = "L1_C_LOCAL_DEC", "escalated", "deadline_exceeded"
                    elif think_leak:
                        shadow_status = "abstain_think_leak"
                        engram_stage, engram_outcome, engram_reason = "L1_C_LOCAL_DEC", "escalated", "think_leak"
                    elif not out.unrestricted_valid_symbol:
                        shadow_status = "abstain_invalid_symbol"
                        engram_stage, engram_outcome, engram_reason = "L1_C_LOCAL_DEC", "escalated", "invalid_symbol"
                    elif shadow_symbol == "X":
                        shadow_status = "abstain_model_x"
                        engram_stage, engram_outcome, engram_reason = "L1_C_LOCAL_DEC", "escalated", "model_abstain_x"
                    elif shadow_conf < self.conf_thresh:
                        shadow_status = "abstain_low_confidence"
                        engram_stage, engram_outcome, engram_reason = "L1_C_LOCAL_DEC", "escalated", "low_confidence"
                    else:
                        cand_id = slot_map[shadow_symbol]
                        post_ok, post_reason = verify_nomination(cand_id, candidates, request_scope=request_scope)
                        if post_ok:
                            shadow_selected_id = cand_id
                            shadow_status = "shadow_verified_pass"
                            shadow_would_resolve = True
                            engram_stage, engram_outcome, engram_reason = "L1_D_LOCAL_VERIFY", "retired", "verified_local"
                            trace_stages.append({
                                "stage": "verifier",
                                "wall_ms": 0,
                                "verdict": "pass",
                                "retry_chain_id": retry_chain_id,
                                "model_id": "shield-deterministic-verifier",
                            })
                            with self._cache_lock:
                                self._exact_cache[(partition.scope, req_digest)] = (partition, cand_id)
                        else:
                            shadow_status = "vetoed_post_verifier"
                            engram_stage, engram_outcome, engram_reason = "L1_D_LOCAL_VERIFY", "escalated", f"veto:{post_reason}"
                            trace_stages.append({
                                "stage": "verifier",
                                "wall_ms": 0,
                                "verdict": "fail",
                                "retry_chain_id": retry_chain_id,
                                "model_id": "shield-deterministic-verifier",
                            })

        # 5. Build exact engram.z0_contract.v1 RetirementReceipt
        attempt_id = "at-" + _sha256_str(f"{req_id}|{engram_stage}|{req_digest}")[:24]
        retired_toks = baseline_tokens if (engram_outcome == "retired" and not self.shadow_only) else 0
        # In shadow mode, we NEVER claim retired frontier tokens on live traffic; report estimate separately.
        receipt = RetirementReceipt(
            request_id=req_id,
            attempt_id=attempt_id,
            parent_attempt_id=None,
            retry_chain_id=retry_chain_id,
            stage=engram_stage,
            outcome=("escalated" if (self.shadow_only and engram_outcome == "retired" and shadow_invoked) else engram_outcome),
            partition=partition,
            retired_frontier_tokens=retired_toks,
            frontier_tokens_spent=0,
            local_tokens=local_tokens_in + (1 if shadow_invoked else 0),
            basis="estimate",
            reason=f"shadow:{engram_reason}" if self.shadow_only else engram_reason,
        )
        receipt_sha = receipt.sha256()

        trace_path: str | None = None
        if self.trace_dir is not None and trace_stages:
            for st in trace_stages:
                st["payload_sha256"] = receipt_sha
            cohort_dig = _sha256_str(f"functional_sr.shield.shadow.v1|{partition.scope}")
            tp = write_engram_trace_bundle(
                self.trace_dir,
                trace_id=f"{req_id}-{int(time.time() * 1000) % 1000000:06d}",
                task_fingerprint=req_digest,
                arm="shield-shadow-v3" if self.shadow_only else "shield-live-v3",
                cohort_digest=cohort_dig,
                stages=trace_stages,
            )
            trace_path = str(tp)

        # 6. Persist content-free `0600` shadow ledger record
        self.store.record({
            "ts": round(time.time(), 3),
            "request_id": req_id,
            "request_sha256": req_digest,
            "partition_scope": partition.scope,
            "task_class": partition.task_class,
            "policy_hash": partition.policy_hash,
            "effective_tier": cls.effective,
            "shadow_only": self.shadow_only,
            "side_effectful": side_effectful,
            "deterministic_status": det["status"],
            "deterministic_selected_sha": _sha256_str(det["selected_id"])[:16] if det["selected_id"] else None,
            "shadow_invoked": shadow_invoked,
            "shadow_status": shadow_status,
            "shadow_symbol": shadow_symbol,
            "shadow_selected_sha": _sha256_str(shadow_selected_id)[:16] if shadow_selected_id else None,
            "shadow_confidence": shadow_conf,
            "shadow_would_resolve": shadow_would_resolve,
            "post_verifier_ok": post_ok,
            "post_verifier_reason": post_reason,
            "wall_ms": wall_ms,
            "deadline_exceeded": deadline_exceeded,
            "think_leak": think_leak,
            "local_tokens_in": local_tokens_in,
            "model_id": model_id,
            "receipt_sha256": receipt_sha,
            "engram_stage": receipt.stage,
            "engram_outcome": receipt.outcome,
            "cache_hit": cache_hit,
            "authorizes_action": False,
        })

        # 7. Active effective decision: in shadow_only mode, ALWAYS identical to deterministic decision!
        effective_selected = det["selected_id"]
        effective_source = "deterministic" if det["selected_id"] is not None else "abstain_escalate"
        if not self.shadow_only and effective_selected is None and shadow_would_resolve and shadow_selected_id is not None:
            effective_selected = shadow_selected_id
            effective_source = "voltron_reflex_verified"

        return 200, {
            "ok": True,
            "request_id": req_id,
            "shadow_only": self.shadow_only,
            "authorizes_action": False,
            "privacy": cls.public(),
            "partition": {**partition.to_dict(), "scope": partition.scope},
            "effective_decision": {
                "selected_id": effective_selected,
                "source": effective_source,
                "authorizes_action": False,
            },
            "deterministic": det,
            "shadow": {
                "invoked": shadow_invoked,
                "status": shadow_status,
                "symbol": shadow_symbol,
                "nominated_id": shadow_selected_id,
                "confidence": shadow_conf,
                "would_resolve": shadow_would_resolve,
                "estimated_retirable_tokens": baseline_tokens if shadow_would_resolve else 0,
                "post_verifier_ok": post_ok,
                "post_verifier_reason": post_reason,
                "wall_ms": wall_ms,
                "deadline_ms": self.deadline_ms,
                "deadline_exceeded": deadline_exceeded,
                "think_leak": think_leak,
                "model_id": model_id,
                "cache_hit": cache_hit,
            },
            "engram_receipt": receipt.envelope(),
            "engram_receipt_sha256": receipt_sha,
            **({"trace_bundle_path": trace_path} if trace_path else {}),
        }
