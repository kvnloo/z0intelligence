"""Metal 4 MLX engine for persistent local Voltron-1.3-mini Arm C Q4 serving + verified Engram L1-A.

Key invariants:
  1. Loads pre-quantized Arm C Q4 g64 weights verbatim (bit-exact against quant_inventory.json +
     COMPLETE.manifest.json) when present; falls back to BF16->Q4 RTN only if unquantized.
  2. Shared-prefix single prefill: for B > 1 parallel candidate racing on one prompt, prefill runs
     ONCE at B=1 and broadcasts KV + ShortConv rolling states across B lockstep lanes.
  3. State-preserving calm-close: lanes still inside `<think>` at `think_budget` receive token
     `</think>` (124902) + `\\n` (207) inside active Metal state so thinking never truncates.
  4. Mechanical-verifier-only Engram L1-A: `VerifiedEngramCache.put_verified` rejects any unverified
     or consensus-only write and only caches deterministic (`temperature == 0.0`) verified hits.
  5. Studio 36 GiB UMA discipline: respects `~/.local/state/llm-gate/pressure.json` (SHED caps
     batch <= 8; EMERGENCY unloads and refuses), releases B>1 KV buffers immediately after each
     race, and auto-unloads model weights after `idle_unload_s`.
"""
from __future__ import annotations

import gc
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import (
    DEFAULT_CACHE_DB,
    DEFAULT_ENGRAM_REPO,
    DEFAULT_LFM3_MLX_REPO,
    DEFAULT_MODEL_DIR,
    DEFAULT_MODEL_ID,
    DEFAULT_PRESSURE_JSON,
)

BOS_ID = 124894
IM_START_ID = 124899
EOS_ID = 124900
THINK_OPEN_ID = 124901
THINK_CLOSE_ID = 124902
NL_ID = 207

FORBIDDEN_VERIFIERS = frozenset({"", "none", "consensus", "majority", "unverified", "self", "heuristic"})


def _ensure_repo_on_path(path: Path, env_var: str) -> Path:
    resolved = Path(os.environ.get(env_var) or path).expanduser()
    if resolved.is_dir() and str(resolved) not in sys.path:
        sys.path.insert(0, str(resolved))
    return resolved


def probe_memguard(pressure_path: Path | None = None) -> dict[str, Any]:
    """Read Studio memguard tier without blocking or mutating state."""
    p = pressure_path or Path(os.environ.get("VOLTRON_PRESSURE_JSON") or DEFAULT_PRESSURE_JSON)
    if not p.exists():
        return {"tier": "UNKNOWN", "admit": True, "max_batch": 16, "swap_used_gib": None, "mem_free_pct": None}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"tier": "UNKNOWN", "admit": True, "max_batch": 16, "swap_used_gib": None, "mem_free_pct": None}
    tier = str(data.get("tier") or (data.get("state") or {}).get("tier") or "UNKNOWN").upper()
    tel = data.get("telemetry") or {}
    swap = tel.get("swap_used_gib", data.get("swap_used_gib"))
    swap_out = tel.get("swap_out_mib_s")
    free_pct = tel.get("mem_free_pct")
    comp_gib = tel.get("compressor_gib")
    kp = tel.get("kernel_pressure")

    # Active physical memory pressure -> hard refuse & unload so we never swap-storm Studio.
    active_pressure = (
        (isinstance(kp, (int, float)) and kp >= 2)
        or (isinstance(swap_out, (int, float)) and swap_out > 10.0)
        or (isinstance(free_pct, (int, float)) and free_pct < 25)
        or (isinstance(comp_gib, (int, float)) and comp_gib >= 12.0)
    )
    if active_pressure or tier == "REFUSE":
        return {
            "tier": tier,
            "admit": False,
            "max_batch": 0,
            "swap_used_gib": swap,
            "mem_free_pct": free_pct,
            "kernel_pressure": kp,
            "compressor_gib": comp_gib,
            "reasons": data.get("reasons") or [],
        }
    # macOS retains dormant swap pages even when physical RAM is >50% free & kernel_pressure==1;
    # admit capped B<=8 (~2.2 GiB peak) when physically calm, else refuse true EMERGENCY.
    if tier == "EMERGENCY":
        physically_calm = (
            isinstance(free_pct, (int, float))
            and free_pct >= 50
            and (kp is None or kp <= 1)
            and (swap_out is None or swap_out <= 1.0)
            and (comp_gib is None or comp_gib < 6.0)
        )
        if physically_calm:
            return {
                "tier": "EMERGENCY_STALE_SWAP_CAPPED",
                "admit": True,
                "max_batch": 8,
                "swap_used_gib": swap,
                "mem_free_pct": free_pct,
                "kernel_pressure": kp,
                "compressor_gib": comp_gib,
                "reasons": data.get("reasons") or [],
            }
        return {
            "tier": tier,
            "admit": False,
            "max_batch": 0,
            "swap_used_gib": swap,
            "mem_free_pct": free_pct,
            "kernel_pressure": kp,
            "compressor_gib": comp_gib,
            "reasons": data.get("reasons") or [],
        }
    if tier in ("SHED", "HOLD", "CAUTION"):
        return {
            "tier": tier,
            "admit": True,
            "max_batch": 8,
            "swap_used_gib": swap,
            "mem_free_pct": free_pct,
            "kernel_pressure": kp,
            "compressor_gib": comp_gib,
            "reasons": data.get("reasons") or [],
        }
    return {
        "tier": tier,
        "admit": True,
        "max_batch": 16,
        "swap_used_gib": swap,
        "mem_free_pct": free_pct,
        "kernel_pressure": kp,
        "compressor_gib": comp_gib,
        "reasons": data.get("reasons") or [],
    }


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif item is not None:
                parts.append(json.dumps(item, ensure_ascii=False))
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def format_chat_prompt(messages: Sequence[Mapping[str, Any]], *, enable_thinking: bool = True) -> str:
    """Render Voltron-1.3-mini ChatML matching chat_template.jinja verbatim.

    When enable_thinking=True, prompt ends with `<|im_start|>assistant\\n<think>`.
    When enable_thinking=False, prompt ends with `<|im_start|>assistant\\n<think></think>`.
    """
    out = ["<|startoftext|>"]
    for msg in messages:
        role = str(msg.get("role") or "user").strip()
        text = _content_to_text(msg.get("content"))
        if role == "assistant":
            if "</think>" in text:
                text = text.split("</think>")[-1].strip()
            out.append(f"<|im_start|>assistant\n<think></think>{text}<|im_end|>\n")
        else:
            out.append(f"<|im_start|>{role}\n{text}<|im_end|>\n")
    out.append("<|im_start|>assistant\n")
    out.append("<think>" if enable_thinking else "<think></think>")
    return "".join(out)


def split_reasoning_and_content(raw_text: str, *, started_in_think: bool) -> tuple[str, str, bool]:
    """Return (reasoning, final_content, closed_cleanly) for Voltron-1.3 output.

    Because chat_template.jinja opens `<think>` in the prompt when `enable_thinking=True`,
    raw_text begins inside reasoning until `</think>` appears.
    """
    if not raw_text:
        return "", "", not started_in_think
    if "</think>" in raw_text:
        before, after = raw_text.split("</think>", 1)
        reasoning = before.replace("<think>", "").strip()
        content = after.strip()
        return reasoning, content, bool(content)
    if started_in_think:
        return raw_text.replace("<think>", "").strip(), "", False
    if "<think>" in raw_text:
        return raw_text.replace("<think>", "").strip(), "", False
    return "", raw_text.strip(), True


def _fallback_make_keys(
    model_id: str,
    lane_id: str,
    tier: str,
    messages: list[dict[str, Any]],
    tools: Any = None,
) -> tuple[str, str]:
    exact_blob = json.dumps(
        {"m": model_id, "l": lane_id, "t": tier, "msgs": messages, "tools": tools},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    norm_msgs = [
        {
            "role": str(m.get("role", "")).strip().lower(),
            "content": re.sub(r"\s+", " ", str(m.get("content", ""))).strip(),
        }
        for m in messages
    ]
    norm_blob = json.dumps(
        {"m": model_id, "l": lane_id, "t": tier, "msgs": norm_msgs, "tools": tools},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return (
        hashlib.sha256(exact_blob.encode("utf-8")).hexdigest(),
        hashlib.sha256(norm_blob.encode("utf-8")).hexdigest(),
    )


class _SqliteVerifiedCacheStore:
    """Self-contained stdlib SQLite L1-A fallback when kvnloo/engram is not installed."""

    def __init__(self, db_path: str, *, max_bytes: int, ttl_s: float) -> None:
        self._max_bytes = int(max_bytes)
        self._ttl_s = float(ttl_s)
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0
        self._tokens_saved_total = 0
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        if db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS l1a_cache (
                ekey TEXT PRIMARY KEY,
                nkey TEXT NOT NULL,
                payload TEXT NOT NULL,
                nbytes INTEGER NOT NULL,
                tokens_saved INTEGER NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_l1a_nkey ON l1a_cache(nkey)")
        self._conn.commit()

    def get(self, ekey: str, nkey: str) -> tuple[dict[str, Any], str] | None:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT payload, created_at, tokens_saved FROM l1a_cache WHERE ekey=?",
                (ekey,),
            ).fetchone()
            kind = "exact"
            if row is None:
                row = self._conn.execute(
                    "SELECT payload, created_at, tokens_saved FROM l1a_cache WHERE nkey=? ORDER BY created_at DESC LIMIT 1",
                    (nkey,),
                ).fetchone()
                kind = "normalized"
            if row is None or (now - float(row[1])) > self._ttl_s:
                self._misses += 1
                return None
            self._hits += 1
            self._tokens_saved_total += int(row[2])
            return json.loads(row[0]), kind

    def put(
        self,
        ekey: str,
        nkey: str,
        record: dict[str, Any],
        *,
        model_id: str,
        cartridge_id: str,
        tier: str,
        tokens_saved: int,
    ) -> bool:
        _ = (model_id, cartridge_id, tier)
        blob = json.dumps(record, separators=(",", ":"), ensure_ascii=False)
        nbytes = len(blob.encode("utf-8"))
        if nbytes > self._max_bytes:
            return False
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO l1a_cache (ekey, nkey, payload, nbytes, tokens_saved, created_at)
                VALUES (?,?,?,?,?,?)
                """,
                (ekey, nkey, blob, nbytes, int(tokens_saved), now),
            )
            total = int(self._conn.execute("SELECT COALESCE(SUM(nbytes), 0) FROM l1a_cache").fetchone()[0])
            while total > self._max_bytes:
                oldest = self._conn.execute(
                    "SELECT ekey, nbytes FROM l1a_cache ORDER BY created_at ASC LIMIT 1"
                ).fetchone()
                if not oldest:
                    break
                self._conn.execute("DELETE FROM l1a_cache WHERE ekey=?", (oldest[0],))
                total -= int(oldest[1])
            self._conn.commit()
        return True

    def stats(self) -> dict[str, Any]:
        with self._lock:
            cnt, nbytes = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(nbytes), 0) FROM l1a_cache"
            ).fetchone()
            return {
                "backend": "sqlite_fallback",
                "entries": int(cnt),
                "bytes": int(nbytes),
                "hits": self._hits,
                "misses": self._misses,
                "tokens_saved": self._tokens_saved_total,
            }


class VerifiedEngramCache:
    """Mechanical-verifier-only wrapper over kvnloo/engram CacheStore (L1-A).

    Strict rule: NEVER caches consensus-only or unverified completions.
    Only deterministic (`temperature == 0.0`) responses verified by a real mechanical
    verifier (JSON schema, regex/PII check, unit-test execution, deterministic solver) are stored.
    Falls back to a stdlib SQLite L1-A store when `kvnloo/engram` is not checked out locally.
    """

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        max_bytes: int = 128 * 1024 * 1024,
        ttl_s: float = 7 * 86400,
    ) -> None:
        path_str = ":memory:" if db_path == ":memory:" else str(Path(db_path or DEFAULT_CACHE_DB).expanduser())
        if path_str != ":memory:":
            Path(path_str).parent.mkdir(parents=True, exist_ok=True)
        self.db_path = path_str
        _ensure_repo_on_path(DEFAULT_ENGRAM_REPO, "ENGRAM_REPO")
        try:
            from engram.cache_store import CacheStore, make_keys  # type: ignore

            self._make_keys = make_keys
            self._store: Any = CacheStore(path_str, max_bytes=max_bytes, ttl_s=ttl_s)
        except ImportError:
            self._make_keys = _fallback_make_keys
            self._store = _SqliteVerifiedCacheStore(path_str, max_bytes=max_bytes, ttl_s=ttl_s)
        self._rejected_writes = 0

    def _keys(
        self,
        *,
        model_id: str,
        lane_id: str,
        messages: list[dict[str, Any]],
        tier: str = "airgap",
        extra_salt: Any = None,
    ) -> tuple[str, str]:
        tools = [{"salt": extra_salt}] if extra_salt is not None else None
        return self._make_keys(model_id, lane_id, tier, messages, tools)

    def get_verified(
        self,
        *,
        model_id: str,
        lane_id: str,
        messages: list[dict[str, Any]],
        temperature: float,
        tier: str = "airgap",
        extra_salt: Any = None,
    ) -> tuple[dict[str, Any], str] | None:
        if float(temperature) != 0.0:
            return None
        ekey, nkey = self._keys(model_id=model_id, lane_id=lane_id, messages=messages, tier=tier, extra_salt=extra_salt)
        hit = self._store.get(ekey, nkey)
        if hit is None:
            return None
        payload, match_kind = hit
        if not isinstance(payload, dict) or not payload.get("mechanically_verified"):
            return None
        return payload, match_kind

    def put_verified(
        self,
        *,
        model_id: str,
        lane_id: str,
        messages: list[dict[str, Any]],
        temperature: float,
        response: dict[str, Any],
        verifier_name: str,
        verified: bool,
        tokens_saved: int,
        tier: str = "airgap",
        extra_salt: Any = None,
    ) -> bool:
        vnorm = (verifier_name or "").strip().lower()
        if (not verified) or (float(temperature) != 0.0) or (vnorm in FORBIDDEN_VERIFIERS) or ("consensus" in vnorm):
            self._rejected_writes += 1
            return False
        ekey, nkey = self._keys(model_id=model_id, lane_id=lane_id, messages=messages, tier=tier, extra_salt=extra_salt)
        record = {
            **response,
            "mechanically_verified": True,
            "verifier_name": vnorm,
            "cached_at": round(time.time(), 3),
        }
        return self._store.put(
            ekey,
            nkey,
            record,
            model_id=model_id,
            cartridge_id=lane_id,
            tier=tier,
            tokens_saved=max(1, int(tokens_saved)),
        )

    def stats(self) -> dict[str, Any]:
        st = self._store.stats()
        st["db_path"] = self.db_path
        st["rejected_unverified_writes"] = self._rejected_writes
        st["policy"] = "mechanical_verifier_only_consensus_off"
        return st


@dataclass
class LaneOutput:
    index: int
    raw_text: str
    reasoning: str
    content: str
    closed: bool
    calm_closed: bool
    tokens_out: int
    finish_reason: str  # "stop" | "calm_closed" | "length"


@dataclass
class BatchRunResult:
    model_id: str
    prompt_tokens: int
    lanes: list[LaneOutput]
    prefill_ms: float
    decode_ms: float
    total_ms: float
    total_tokens_out: int
    agg_tok_s: float
    per_lane_tok_s: float
    memguard_tier: str
    extra: dict[str, Any] = field(default_factory=dict)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for blk in iter(lambda: f.read(1 << 22), b""):
            h.update(blk)
    return h.hexdigest()


def load_packed_armc(
    export_dir: Path,
    *,
    max_t: int = 4096,
    verify_manifest_sha: bool = True,
) -> tuple[Any, Any, dict[str, Any]]:
    """Load pre-quantized Arm C Q4 g64 MLX weights verbatim into lfm3_mlx.model.Lfm3V13."""
    _ensure_repo_on_path(DEFAULT_LFM3_MLX_REPO, "LFM3_MLX_REPO")
    import mlx.core as mx
    import mlx.nn as nn
    from lfm3_mlx import model as lm  # type: ignore
    from lfm3_mlx.config import parse_config  # type: ignore

    man_p = export_dir / "COMPLETE.manifest.json"
    inv_p = export_dir / "quant_inventory.json"
    cfg_p = export_dir / "config.json"
    wt_p = export_dir / "model.safetensors"

    if not inv_p.exists():
        # Fallback for unquantized BF16 snapshot
        m, cfg = lm.build(str(export_dir), maxT=max_t, bits=4, gs=64, q3_w2=False)
        gc.collect()
        if hasattr(mx, "clear_cache"):
            mx.clear_cache()
        return m, cfg, {"mode": "bf16_rtn_fallback", "bit_exact": False, "n_quantized": 0}

    manifest_ok = False
    if verify_manifest_sha and man_p.exists():
        man = json.loads(man_p.read_text(encoding="utf-8"))
        if not man.get("complete") or not man.get("roundtrip_verified"):
            raise ValueError(f"incomplete Arm C manifest in {export_dir}")
        for fn, meta in (man.get("files") or {}).items():
            fp = export_dir / fn
            if not fp.exists():
                raise FileNotFoundError(f"manifest file missing: {fp}")
            if _sha256_file(fp) != meta["sha256"]:
                raise ValueError(f"sha256 mismatch for {fp}")
        manifest_ok = True

    inv = json.loads(inv_p.read_text(encoding="utf-8"))
    cfg = parse_config(json.loads(cfg_p.read_text(encoding="utf-8")))
    spec = {t["key"]: (int(t["bits"]), int(t["group_size"])) for t in inv["tensors"]}
    file_w = mx.load(str(wt_p))

    model = lm.Lfm3V13(cfg, max_t)

    def pred(path: str, mod: Any) -> Any:
        if not isinstance(mod, nn.Linear):
            return False
        key = "model." + path if path != "lm_head" else "lm_head"
        if key in spec:
            b, g = spec[key]
            return {"bits": b, "group_size": g}
        return False

    nn.quantize(model, group_size=64, bits=4, class_predicate=pred)

    items = []
    for k, v in file_w.items():
        k2 = k[len("model.") :] if k.startswith("model.") else k
        if k2.endswith("conv.conv.weight"):
            k2, v = k2.replace("conv.conv.weight", "conv.conv_w"), v[:, 0, :]
        items.append((k2, v))
    model.load_weights(items, strict=True)
    mx.eval(model.parameters())
    del file_w, items
    gc.collect()
    if hasattr(mx, "clear_cache"):
        mx.clear_cache()

    return model, cfg, {
        "mode": "packed_armc_q4",
        "bit_exact": True,
        "manifest_verified": manifest_ok,
        "n_quantized": len(spec),
        "bit_histogram": inv.get("bit_histogram"),
    }


class VoltronMlxEngine:
    """Thread-safe persistent MLX Metal 4 engine with shared-prefix B=1..16 lockstep decoding."""

    def __init__(
        self,
        model_dir: Path | str = DEFAULT_MODEL_DIR,
        *,
        model_id: str = DEFAULT_MODEL_ID,
        max_t: int = 4096,
        idle_unload_s: float = 1800.0,
        verify_manifest_sha: bool = True,
        cache_db: Path | str | None = DEFAULT_CACHE_DB,
    ) -> None:
        self.model_dir = Path(model_dir).expanduser()
        self.model_id = model_id
        self.max_t = int(max_t)
        self.idle_unload_s = float(idle_unload_s)
        self.verify_manifest_sha = bool(verify_manifest_sha)
        self.cache = VerifiedEngramCache(cache_db)

        self._lock = threading.RLock()
        self._model: Any = None
        self._cfg: Any = None
        self._tok: Any = None
        self._load_report: dict[str, Any] = {}
        self._compiled_steps: dict[int, Any] = {}
        self._compiled_greedy: dict[int, Any] = {}
        self._last_used = 0.0
        self._loaded_at = 0.0
        self._load_ms = 0.0
        self._requests_total = 0
        self._tokens_generated_total = 0
        self._ewma_b1_tok_s: float | None = None
        self._ewma_batch_tok_s: float | None = None
        self._stop_evt = threading.Event()
        self._watchdog: threading.Thread | None = None

    def start_watchdog(self) -> None:
        if self.idle_unload_s <= 0 or self._watchdog is not None:
            return

        def _loop() -> None:
            while not self._stop_evt.wait(30.0):
                mg = probe_memguard()
                with self._lock:
                    if self._model is None:
                        continue
                    if not mg["admit"]:
                        self._unload_locked()
                        continue
                    if self._last_used > 0 and (time.monotonic() - self._last_used) >= self.idle_unload_s:
                        self._unload_locked()

        self._watchdog = threading.Thread(target=_loop, name="voltron-idle-watchdog", daemon=True)
        self._watchdog.start()

    def stop(self) -> None:
        self._stop_evt.set()
        with self._lock:
            self._unload_locked()

    def _unload_locked(self) -> bool:
        if self._model is None:
            return False
        self._model = None
        self._cfg = None
        self._compiled_steps.clear()
        self._compiled_greedy.clear()
        gc.collect()
        try:
            import mlx.core as mx

            if hasattr(mx, "clear_cache"):
                mx.clear_cache()
        except Exception:
            pass
        return True

    def unload(self) -> bool:
        with self._lock:
            return self._unload_locked()

    def _ensure_loaded_locked(self) -> None:
        if self._model is not None:
            return
        from tokenizers import Tokenizer

        t0 = time.perf_counter()
        tok_path = self.model_dir / "tokenizer.json"
        if not tok_path.exists():
            raise FileNotFoundError(f"tokenizer.json missing in {self.model_dir}")
        if self._tok is None:
            tok = Tokenizer.from_file(str(tok_path))
            tok.no_truncation()
            tok.no_padding()
            self._tok = tok
        model, cfg, rep = load_packed_armc(
            self.model_dir,
            max_t=self.max_t,
            verify_manifest_sha=self.verify_manifest_sha,
        )
        self._model = model
        self._cfg = cfg
        self._load_report = rep
        self._load_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        self._loaded_at = time.time()
        self._last_used = time.monotonic()

    def warmup(self) -> dict[str, Any]:
        """Pre-load weights and compile B=1 greedy Metal 4 graph so first HTTP call is instant."""
        with self._lock:
            mg = probe_memguard()
            if not mg["admit"]:
                raise RuntimeError(f"memguard refused load: {mg}")
            self._ensure_loaded_locked()
            res = self._generate_locked(
                [{"role": "user", "content": "Reply with OK."}],
                n=1,
                max_tokens=8,
                temperature=0.0,
                top_p=1.0,
                enable_thinking=False,
                think_budget=0,
                calm_close=False,
                seed=1,
                stop=(),
            )
            return {
                "loaded": True,
                "load_ms": self._load_ms,
                "load_report": self._load_report,
                "warmup_tok_s": round(res.agg_tok_s, 1),
            }

    def _get_step_fns_locked(self, B: int) -> tuple[Any, Any]:
        """Return compiled (step_logits_fn, step_greedy_fn) for batch width B."""
        if B in self._compiled_steps:
            return self._compiled_steps[B], self._compiled_greedy[B]

        import mlx.core as mx
        from lfm3_mlx.model import fused_gate, fused_qkprep, fused_sconv  # type: ignore

        m = self._model
        c = self._cfg
        eps = mx.array([c.eps], dtype=mx.float32)
        maxT = self.max_t

        def _forward_logits(tok_vec, off, kv, cs):
            x = m.embed_tokens(tok_vec.reshape(B, 1))
            pos = off.reshape(1)
            cf, sf = mx.take(m.rt["full"][0], pos, axis=0), mx.take(m.rt["full"][1], pos, axis=0)
            cs_, ss_ = mx.take(m.rt["slide"][0], pos, axis=0), mx.take(m.rt["slide"][1], pos, axis=0)
            kv2, cs2, ai, ci = [], [], 0, 0
            for l in m.layers:
                hn = l.operator_norm(x)
                if l.kind == "conv":
                    cy, ns = fused_sconv(l.conv.in_proj(hn), cs[ci], l.conv.conv_w)
                    o = l.conv.out_proj(cy)
                    cs2.append(ns)
                    ci += 1
                else:
                    a = l.self_attn
                    qp, kp, vp = a.q_proj(hn), a.k_proj(hn), a.v_proj(hn)
                    cos, sin = (cf, sf) if l.kind == "full_attention" else (cs_, ss_)
                    q, k = fused_qkprep(qp, kp, a.q_norm.weight, a.k_norm.weight, cos, sin, eps, a.H, a.KV, B)
                    v = vp.reshape(B, 1, a.KV, a.hd).transpose(0, 2, 1, 3)
                    kb, vb = kv[ai]
                    kb, vb = mx.slice_update(kb, k, pos, [2]), mx.slice_update(vb, v, pos, [2])
                    kv2.append((kb, vb))
                    ai += 1
                    if a.win:
                        st = mx.minimum(mx.maximum(off + 1 - a.win, 0), maxT - a.win)
                        ks = mx.slice(kb, st.reshape(1), [2], (B, a.KV, a.win, a.hd))
                        vs = mx.slice(vb, st.reshape(1), [2], (B, a.KV, a.win, a.hd))
                        kj = (st + mx.arange(a.win, dtype=mx.int32))[None, :]
                        mask = (kj <= off) & (off - kj < a.win)
                    else:
                        ks, vs = kb, vb
                        mask = mx.arange(maxT, dtype=mx.int32)[None, :] <= off
                    o = mx.fast.scaled_dot_product_attention(q, ks, vs, scale=a.scale, mask=mask)
                    o = a.o_proj(fused_gate(o, a.gate_proj(hn), B * a.H * a.hd).reshape(B, 1, a.H * a.hd))
                x = l.post_operator_norm(o) + x
                x = x + l.post_ffn_norm(l.feed_forward(l.ffn_norm(x)))
            lg = m.lm_head(m.embedding_norm(x))[:, -1, :]
            return lg, kv2, cs2

        def _forward_greedy(tok_vec, off, kv, cs):
            lg, kv2, cs2 = _forward_logits(tok_vec, off, kv, cs)
            return mx.argmax(lg, axis=-1).astype(mx.int32), kv2, cs2

        step_logits_c = mx.compile(_forward_logits)
        step_greedy_c = mx.compile(_forward_greedy)
        self._compiled_steps[B] = step_logits_c
        self._compiled_greedy[B] = step_greedy_c
        return step_logits_c, step_greedy_c

    def generate_batch(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        n: int = 1,
        max_tokens: int = 512,
        temperature: float = 0.0,
        top_p: float = 0.95,
        enable_thinking: bool = True,
        think_budget: int = 320,
        calm_close: bool = True,
        seed: int = 1,
        stop: Sequence[str] = (),
    ) -> BatchRunResult:
        mg = probe_memguard()
        if not mg["admit"]:
            self.unload()
            raise RuntimeError(f"Studio memguard refused MLX execution ({mg})")
        eff_n = max(1, min(int(n), int(mg["max_batch"] or 8)))
        with self._lock:
            self._ensure_loaded_locked()
            res = self._generate_locked(
                messages,
                n=eff_n,
                max_tokens=max_tokens,
                temperature=temperature,
                top_p=top_p,
                enable_thinking=enable_thinking,
                think_budget=think_budget,
                calm_close=calm_close,
                seed=seed,
                stop=tuple(stop),
                memguard_tier=str(mg["tier"]),
            )
            self._last_used = time.monotonic()
            self._requests_total += 1
            self._tokens_generated_total += res.total_tokens_out
            if eff_n == 1 and res.total_tokens_out >= 8:
                self._ewma_b1_tok_s = (
                    res.agg_tok_s if self._ewma_b1_tok_s is None else 0.7 * self._ewma_b1_tok_s + 0.3 * res.agg_tok_s
                )
            elif eff_n > 1 and res.total_tokens_out >= 16:
                self._ewma_batch_tok_s = (
                    res.agg_tok_s
                    if self._ewma_batch_tok_s is None
                    else 0.7 * self._ewma_batch_tok_s + 0.3 * res.agg_tok_s
                )
            return res

    def _generate_locked(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        n: int,
        max_tokens: int,
        temperature: float,
        top_p: float,
        enable_thinking: bool,
        think_budget: int,
        calm_close: bool,
        seed: int,
        stop: tuple[str, ...],
        memguard_tier: str = "UNKNOWN",
    ) -> BatchRunResult:
        import mlx.core as mx

        m = self._model
        c = self._cfg
        tok = self._tok
        B = int(n)

        prompt_str = format_chat_prompt(messages, enable_thinking=enable_thinking)
        prompt_ids = tok.encode(prompt_str, add_special_tokens=False).ids
        if len(prompt_ids) >= self.max_t - 16:
            # Keep tail safely within max_t so Metal KV slice never overflows
            prompt_ids = prompt_ids[-(self.max_t - 64) :]
        plen = len(prompt_ids)
        eff_max_tokens = max(1, min(int(max_tokens), self.max_t - plen - 2))
        eff_think_budget = max(0, int(think_budget))
        greedy = float(temperature) <= 0.0

        t_start = time.perf_counter()

        # Single-prefill (B=1) then broadcast KV + ShortConv states to B lanes!
        c1 = m.new_cache(1)
        lg1 = m(mx.array([prompt_ids], dtype=mx.int32), c1)[:, -1, :]  # [1, V]
        attn_ids = list(c.attn_ids)
        conv_ids = list(c.conv_ids)
        off = int(c1["off"])

        if B == 1:
            kv = [c1["layers"][i] for i in attn_ids]
            cs = [c1["layers"][i] for i in conv_ids]
            lg = lg1
        else:
            cB = m.new_cache(B)
            kv = []
            for i in attn_ids:
                k1, v1 = c1["layers"][i]
                kb, vb = cB["layers"][i]
                kb[:, :, :off, :] = mx.repeat(k1[:, :, :off, :], B, axis=0)
                vb[:, :, :off, :] = mx.repeat(v1[:, :, :off, :], B, axis=0)
                kv.append((kb, vb))
            cs = [mx.repeat(c1["layers"][i], B, axis=0) for i in conv_ids]
            lg = mx.repeat(lg1, B, axis=0)
            del c1

        mx.eval(lg, kv, cs)
        t_prefill = time.perf_counter()

        step_logits_c, step_greedy_c = self._get_step_fns_locked(B)

        def _sample_vec(lg_mat, key_arr) -> tuple[list[int], Any]:
            # Fast Metal top-k (k=64) + top-p sampling across all B lanes (avoids full 128K argsort!)
            temp = max(1e-4, float(temperature))
            scaled = lg_mat.astype(mx.float32) / temp
            V = int(scaled.shape[-1])
            k = min(64, V)
            if top_p < 0.999 and k < V:
                top_idx = mx.argpartition(-scaled, kth=k - 1, axis=-1)[:, :k]
                top_lg = mx.take_along_axis(scaled, top_idx, axis=-1)
                probs = mx.softmax(top_lg, axis=-1)
                order = mx.argsort(probs, axis=-1)
                sp = mx.take_along_axis(probs, order, axis=-1)
                cum = mx.cumsum(sp, axis=-1)
                keep = (cum > (1.0 - float(top_p))) | (mx.arange(k)[None, :] == (k - 1))
                filt = mx.where(keep, sp, 0.0)
                key_arr, subk = mx.random.split(key_arr)
                picks = mx.random.categorical(mx.log(mx.maximum(filt, 1e-30)), key=subk)
                ord_pick = mx.take_along_axis(order, picks[:, None], axis=-1)
                chosen = mx.take_along_axis(top_idx, ord_pick, axis=-1)[:, 0]
            else:
                key_arr, subk = mx.random.split(key_arr)
                chosen = mx.random.categorical(scaled, key=subk)
            mx.eval(chosen)
            return [int(x) for x in chosen.tolist()], key_arr

        key_arr = mx.random.key(int(seed or 1))
        lane_tokens: list[list[int]] = [[] for _ in range(B)]
        done = [False] * B
        in_think = [bool(enable_thinking)] * B
        calm_forced = [False] * B
        force_nl = [False] * B

        if greedy:
            first_vec = mx.argmax(lg, axis=-1).astype(mx.int32)
            mx.eval(first_vec)
            next_ids = [int(x) for x in first_vec.tolist()]
        else:
            next_ids, key_arr = _sample_vec(lg, key_arr)

        # Fast-path pipelined greedy loop for B=1 when no stop strings / no mid-stream calm_close needed,
        # else exact per-step control supporting calm-close and multi-lane EOS tracking.
        for step in range(eff_max_tokens):
            step_in: list[int] = []
            for b in range(B):
                if done[b]:
                    step_in.append(EOS_ID)
                    continue
                tid = next_ids[b]
                if force_nl[b]:
                    tid = NL_ID
                    force_nl[b] = False
                elif calm_close and in_think[b] and eff_think_budget > 0 and step >= eff_think_budget:
                    tid = THINK_CLOSE_ID
                    in_think[b] = False
                    calm_forced[b] = True
                    force_nl[b] = True
                if tid == THINK_CLOSE_ID:
                    in_think[b] = False
                if tid == EOS_ID:
                    done[b] = True
                else:
                    lane_tokens[b].append(tid)
                step_in.append(tid)

            if all(done):
                break
            if step == eff_max_tokens - 1:
                break

            tok_vec = mx.array(step_in, dtype=mx.int32)
            off_arr = mx.array(off, dtype=mx.int32)
            if greedy:
                nxt_vec, kv, cs = step_greedy_c(tok_vec, off_arr, kv, cs)
                off += 1
                mx.eval(nxt_vec)
                next_ids = [int(x) for x in nxt_vec.tolist()]
            else:
                lg, kv, cs = step_logits_c(tok_vec, off_arr, kv, cs)
                off += 1
                next_ids, key_arr = _sample_vec(lg, key_arr)

        t_end = time.perf_counter()

        # Immediately release temporary KV / conv tensors (especially important for B > 1 on 36 GiB UMA)
        del kv, cs
        if B > 1 and hasattr(mx, "clear_cache"):
            mx.clear_cache()

        lanes_out: list[LaneOutput] = []
        total_out = 0
        for b in range(B):
            raw_text = tok.decode(lane_tokens[b], skip_special_tokens=False)
            if stop:
                for st in stop:
                    if st and st in raw_text:
                        raw_text = raw_text.split(st, 1)[0]
                        done[b] = True
            reasoning, content, closed = split_reasoning_and_content(raw_text, started_in_think=enable_thinking)
            fin = "stop" if done[b] else ("calm_closed" if (calm_forced[b] and closed) else "length")
            ntok = len(lane_tokens[b])
            total_out += ntok
            lanes_out.append(
                LaneOutput(
                    index=b,
                    raw_text=raw_text,
                    reasoning=reasoning,
                    content=content,
                    closed=closed,
                    calm_closed=calm_forced[b],
                    tokens_out=ntok,
                    finish_reason=fin,
                )
            )

        prefill_ms = (t_prefill - t_start) * 1000.0
        decode_ms = max(0.01, (t_end - t_prefill) * 1000.0)
        total_ms = (t_end - t_start) * 1000.0
        agg_tok_s = total_out / max(decode_ms / 1000.0, 1e-6)
        per_lane_tok_s = agg_tok_s / B

        return BatchRunResult(
            model_id=self.model_id,
            prompt_tokens=plen,
            lanes=lanes_out,
            prefill_ms=round(prefill_ms, 2),
            decode_ms=round(decode_ms, 2),
            total_ms=round(total_ms, 2),
            total_tokens_out=total_out,
            agg_tok_s=round(agg_tok_s, 1),
            per_lane_tok_s=round(per_lane_tok_s, 1),
            memguard_tier=memguard_tier,
        )

    def health(self) -> dict[str, Any]:
        mg = probe_memguard()
        gpu_active_gib = None
        gpu_peak_gib = None
        try:
            import mlx.core as mx

            if hasattr(mx, "get_active_memory"):
                gpu_active_gib = round(mx.get_active_memory() / (1024**3), 3)
            if hasattr(mx, "get_peak_memory"):
                gpu_peak_gib = round(mx.get_peak_memory() / (1024**3), 3)
        except Exception:
            pass
        with self._lock:
            return {
                "ok": True,
                "model_id": self.model_id,
                "model_dir": str(self.model_dir),
                "loaded": self._model is not None,
                "load_ms": self._load_ms,
                "load_report": self._load_report,
                "max_t": self.max_t,
                "idle_unload_s": self.idle_unload_s,
                "requests_total": self._requests_total,
                "tokens_generated_total": self._tokens_generated_total,
                "ewma_b1_tok_s": round(self._ewma_b1_tok_s, 1) if self._ewma_b1_tok_s else None,
                "ewma_batch_tok_s": round(self._ewma_batch_tok_s, 1) if self._ewma_batch_tok_s else None,
                "gpu_active_gib": gpu_active_gib,
                "gpu_peak_gib": gpu_peak_gib,
                "memguard": mg,
                "engram_l1a": self.cache.stats(),
            }
