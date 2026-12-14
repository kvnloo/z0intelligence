"""Direct accelerator backends for Voltron Turbo Swarm (ZERO semantic-router bloat).

Priority order (when backend="auto"):
  1. `cluster`    — Direct warm GPU/TPU cluster endpoint (VOLTRON_TURBO_ENDPOINT / --endpoint).
                    Hits native vLLM/SGLang/JAX/CUDA servers directly (A100 24.1K tok/s,
                    L4 6.4K tok/s, TPU v6e 56K–216K tok/s) with shared-prefix KV reuse.
  2. `mlx`        — Direct local Apple Silicon `lfm3-mlx` Q4 g64 batched Metal 4 decoder
                    (B=8..64 -> 3.3K–6.1K tok/s at $0/hr, 0.6s load, T0-T3 private),
                    gated by Studio memguard/swap check and immediate cache release.
  3. `local_http` — Direct local Studio llama-server (127.0.0.1:11530/v1, $0/hr, T0-T3)
                    when Studio swap pressure blocks new MLX batch allocations.
  4. `groq_direct`— Opt-in ONLY (--allow-t0-groq) AND T0-public ONLY: direct HTTPS to
                    api.groq.com/openai/v1 (still zero vllm-sr / zero MBP hop).
"""
from __future__ import annotations

import concurrent.futures as cf
import gc
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

THINK_CLOSE_ID = 124902
EOS_ID = 124900
DEFAULT_TEMP = 0.6
DEFAULT_TOP_P = 0.95

DEFAULT_LOCAL_HTTP_URL = "http://127.0.0.1:11530/v1"
DEFAULT_GROQ_URL = "https://api.groq.com/openai/v1"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-20b"
DEFAULT_LFM3_MLX_REPO = Path.home() / "workspace/repos/lfm3-mlx"
DEFAULT_MLX_VENV_PY = Path.home() / ".local/share/z0int/venvs/voltron-mlx/bin/python"
DEFAULT_PRESSURE_JSON = Path.home() / ".local/state/llm-gate/pressure.json"
DEFAULT_MODEL_CANDIDATES = (
    Path.home() / ".local/share/z0int/models/voltron-1.3-mini",
    Path.home() / ".local/share/z0int/models/voltron-1.3-mini-bf16",
    Path.home() / ".local/share/z0int/models/voltron-1.3-mini-v3-bf16",
)


@dataclass(frozen=True)
class BackendSpec:
    kind: str  # "cluster" | "mlx" | "local_http" | "groq_direct"
    endpoint: str
    model: str
    max_batch: int
    privacy_max_tier: str  # "T3" for owned/local, "T0" for external free
    supports_prefix_cache: bool = True
    router_bypassed: bool = True
    reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GenerationRequest:
    lane_id: str
    angle: str
    system_prompt: str
    user_prompt: str
    max_tokens: int = 768
    think_budget: int = 384
    temperature: float = DEFAULT_TEMP
    top_p: float = DEFAULT_TOP_P
    seed: int = 0
    enable_thinking: bool = True
    calm_close: bool = True
    stop: tuple[str, ...] = ()


@dataclass
class GenerationResult:
    lane_id: str
    angle: str
    text: str
    raw_text: str
    tokens_out: int
    wall_ms: float
    finish_reason: str  # "stop" | "calm_closed" | "length" | "error"
    calm_closed: bool = False
    error: str | None = None


def _normalize_v1(url: str) -> str:
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return ""
    for tail in ("/chat/completions", "/models"):
        if raw.endswith(tail):
            raw = raw[: -len(tail)]
    if not raw.endswith("/v1"):
        raw = raw + "/v1"
    return raw


def _read_dotenv_key(env_name: str, dotenv_path: Path | None = None) -> str:
    val = (os.environ.get(env_name) or "").strip()
    if val:
        return val
    path = dotenv_path or (Path.home() / ".hermes/.env")
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == env_name:
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                return v.strip()
    except OSError:
        return ""
    return ""


def probe_llm_gate(pressure_path: Path | None = None, *, max_swap_gib: float = 8.0) -> dict[str, Any]:
    """Non-blocking Studio memguard / swap check so local MLX never swap-storms 36 GB UMA."""
    path = pressure_path or Path(os.environ.get("VOLTRON_TURBO_PRESSURE_JSON") or DEFAULT_PRESSURE_JSON)
    info: dict[str, Any] = {
        "admit": True,
        "tier": "UNKNOWN",
        "swap_used_gib": None,
        "reason": "no pressure telemetry file found",
    }
    if not path.exists():
        return info
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"admit": True, "tier": "UNKNOWN", "swap_used_gib": None, "reason": f"unreadable: {exc}"}

    tier = str(data.get("tier") or (data.get("state") or {}).get("tier") or "UNKNOWN").upper()
    tel = data.get("telemetry") or {}
    swap = tel.get("swap_used_gib")
    if swap is None:
        swap = data.get("swap_used_gib")
    admit = tier not in ("EMERGENCY", "HOLD", "REFUSE")
    if isinstance(swap, (int, float)) and float(swap) >= max_swap_gib:
        admit = False
    reason = "; ".join(data.get("reasons") or []) or (f"tier={tier}, swap={swap} GiB")
    return {
        "admit": admit,
        "tier": tier,
        "swap_used_gib": float(swap) if isinstance(swap, (int, float)) else None,
        "reason": reason,
    }


def _http_get_json(url: str, *, timeout_s: float = 1.5, headers: Mapping[str, str] | None = None) -> tuple[bool, Any, str]:
    req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return True, json.loads(resp.read().decode("utf-8")), ""
    except Exception as exc:
        return False, None, f"{type(exc).__name__}: {exc}"


def _probe_openai_endpoint(base_url: str, *, api_key: str = "", timeout_s: float = 1.5) -> tuple[bool, list[str], str]:
    v1 = _normalize_v1(base_url)
    hdrs = {"Accept": "application/json"}
    if api_key:
        hdrs["Authorization"] = f"Bearer {api_key}"
    ok, data, err = _http_get_json(v1 + "/models", timeout_s=timeout_s, headers=hdrs)
    if not ok:
        return False, [], err
    models: list[str] = []
    if isinstance(data, dict):
        for item in data.get("data") or []:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]))
        if not models:
            for item in data.get("models") or []:
                if isinstance(item, dict) and item.get("name"):
                    models.append(str(item["name"]))
    return True, models, ""


def find_local_voltron_model(explicit: str | None = None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        return p if (p / "config.json").exists() else None
    env_p = os.environ.get("VOLTRON_TURBO_MODEL_PATH") or os.environ.get("FUNCTIONAL_SR_SHIELD_MODEL_PATH")
    if env_p:
        p = Path(env_p).expanduser()
        if (p / "config.json").exists():
            return p
    for cand in DEFAULT_MODEL_CANDIDATES:
        if (cand / "config.json").exists():
            return cand
    return None


def _mlx_runtime_available() -> tuple[bool, str]:
    lfm3_repo = Path(os.environ.get("LFM3_MLX_REPO") or DEFAULT_LFM3_MLX_REPO)
    if not (lfm3_repo / "lfm3_mlx/model.py").exists():
        return False, f"lfm3-mlx repo not found at {lfm3_repo}"
    try:
        import mlx.core  # noqa: F401
        return True, sys.executable
    except Exception:
        pass
    venv_py = Path(os.environ.get("VOLTRON_MLX_PYTHON") or DEFAULT_MLX_VENV_PY)
    if venv_py.exists():
        return True, str(venv_py)
    return False, "mlx not installed in current python and voltron-mlx venv missing"


def probe_backends(
    *,
    endpoint: str | None = None,
    model_path: str | None = None,
    local_http_url: str | None = None,
    allow_t0_groq: bool = False,
    pressure_path: Path | None = None,
) -> dict[str, Any]:
    """Zero-load inventory of all direct Voltron Turbo backends (no weights loaded)."""
    cluster_url = _normalize_v1(endpoint or os.environ.get("VOLTRON_TURBO_ENDPOINT") or "")
    cluster_key = os.environ.get("VOLTRON_TURBO_API_KEY") or ""
    cluster_info: dict[str, Any] = {"configured": bool(cluster_url), "endpoint": cluster_url or None, "ok": False}
    if cluster_url:
        ok, models, err = _probe_openai_endpoint(cluster_url, api_key=cluster_key, timeout_s=2.0)
        cluster_info.update(ok=ok, models=models, error=err or None)

    snap = find_local_voltron_model(model_path)
    mlx_ok, mlx_py = _mlx_runtime_available()
    gate = probe_llm_gate(pressure_path)
    mlx_info = {
        "model_path": str(snap) if snap else None,
        "runtime_ok": mlx_ok,
        "python": mlx_py if mlx_ok else None,
        "memguard": gate,
        "ready": bool(snap and mlx_ok and gate["admit"]),
    }

    local_url = _normalize_v1(local_http_url or os.environ.get("VOLTRON_LOCAL_HTTP_URL") or DEFAULT_LOCAL_HTTP_URL)
    l_ok, l_models, l_err = _probe_openai_endpoint(local_url, timeout_s=1.0)
    local_http_info = {
        "endpoint": local_url,
        "ok": l_ok,
        "models": l_models,
        "error": l_err or None,
    }

    groq_key_present = bool(_read_dotenv_key("GROQ_API_KEY"))
    groq_info = {
        "opt_in": bool(allow_t0_groq),
        "key_present": groq_key_present,
        "endpoint": DEFAULT_GROQ_URL,
        "privacy_max_tier": "T0",
    }

    return {
        "semantic_router_used": False,
        "vllm_sr_bypassed": True,
        "cluster": cluster_info,
        "mlx": mlx_info,
        "local_http": local_http_info,
        "groq_direct": groq_info,
    }


def resolve_backend(
    *,
    preferred: str = "auto",
    endpoint: str | None = None,
    model: str | None = None,
    model_path: str | None = None,
    local_http_url: str | None = None,
    allow_t0_groq: bool = False,
    ignore_memguard: bool = False,
    privacy_tier: str = "T1",
    pressure_path: Path | None = None,
) -> BackendSpec:
    """Resolve the fastest permitted direct backend (never routes through vllm-sr)."""
    pref = (preferred or "auto").strip().lower()
    if pref not in ("auto", "cluster", "mlx", "local_http", "groq_direct"):
        raise ValueError(f"unsupported backend {pref!r}; expected auto|cluster|mlx|local_http|groq_direct")

    cluster_url = _normalize_v1(endpoint or os.environ.get("VOLTRON_TURBO_ENDPOINT") or "")
    cluster_key = os.environ.get("VOLTRON_TURBO_API_KEY") or ""

    if pref in ("auto", "cluster") and cluster_url:
        ok, models, err = _probe_openai_endpoint(cluster_url, api_key=cluster_key, timeout_s=2.0)
        if ok or pref == "cluster":
            chosen_model = model or os.environ.get("VOLTRON_TURBO_MODEL") or (models[0] if models else "voltron-1.3-mini")
            return BackendSpec(
                kind="cluster",
                endpoint=cluster_url,
                model=chosen_model,
                max_batch=64,
                privacy_max_tier="T3",
                supports_prefix_cache=True,
                reason="direct warm GPU/TPU cluster endpoint" if ok else f"explicit cluster endpoint (probe: {err})",
                extra={"api_key_env": "VOLTRON_TURBO_API_KEY"},
            )

    if pref in ("auto", "mlx"):
        snap = find_local_voltron_model(model_path)
        mlx_ok, mlx_py = _mlx_runtime_available()
        gate = probe_llm_gate(pressure_path)
        if snap and mlx_ok and (gate["admit"] or ignore_memguard):
            return BackendSpec(
                kind="mlx",
                endpoint=f"mlx://{snap}",
                model=model or snap.name,
                max_batch=32 if gate["tier"] in ("ADMIT", "UNKNOWN") else 16,
                privacy_max_tier="T3",
                supports_prefix_cache=True,
                reason="direct local Apple Silicon lfm3-mlx Q4 batched Metal 4 decoder",
                extra={"model_path": str(snap), "python": mlx_py, "memguard": gate},
            )
        if pref == "mlx":
            why = (
                "no local voltron-1.3-mini checkpoint found"
                if not snap
                else (mlx_py if not mlx_ok else f"Studio memguard blocked MLX batch ({gate['reason']}); pass --ignore-memguard or use --backend local_http/cluster")
            )
            raise RuntimeError(f"mlx backend unavailable: {why}")

    if pref in ("auto", "local_http"):
        l_url = _normalize_v1(local_http_url or os.environ.get("VOLTRON_LOCAL_HTTP_URL") or DEFAULT_LOCAL_HTTP_URL)
        ok, models, err = _probe_openai_endpoint(l_url, timeout_s=1.0)
        if ok or pref == "local_http":
            chosen_model = model or (models[0] if models else "qwen3.5-4b-local")
            return BackendSpec(
                kind="local_http",
                endpoint=l_url,
                model=chosen_model,
                max_batch=8,
                privacy_max_tier="T3",
                supports_prefix_cache=True,
                reason="direct local Studio llama-server (:11530, zero extra VRAM)" if ok else f"explicit local_http ({err})",
            )

    if pref == "groq_direct" or (pref == "auto" and allow_t0_groq):
        if privacy_tier != "T0":
            raise PermissionError(f"groq_direct refuses privacy tier {privacy_tier} (T0 public only)")
        if not _read_dotenv_key("GROQ_API_KEY"):
            raise RuntimeError("groq_direct unavailable: GROQ_API_KEY not found in env or ~/.hermes/.env")
        return BackendSpec(
            kind="groq_direct",
            endpoint=DEFAULT_GROQ_URL,
            model=model or DEFAULT_GROQ_MODEL,
            max_batch=8,
            privacy_max_tier="T0",
            supports_prefix_cache=False,
            reason="direct HTTPS Groq T0 fallback (zero vllm-sr / zero MBP hop)",
            extra={"api_key_env": "GROQ_API_KEY"},
        )

    raise RuntimeError(
        "No direct Voltron Turbo backend available. Set --endpoint / VOLTRON_TURBO_ENDPOINT "
        "for a warm GPU/TPU cluster, free Studio swap for local lfm3-mlx, ensure :11530 "
        "llama-server is up, or pass --allow-t0-groq for public T0 queries."
    )


def strip_think_block(text: str) -> tuple[str, bool]:
    """Return (final_answer_text, closed_cleanly). Detects unclosed <think> leaks."""
    if not text:
        return "", False
    if "</think>" in text:
        after = text.split("</think>", 1)[1].strip()
        return after, bool(after)
    if "<think>" in text:
        return "", False
    return text.strip(), True


class DirectBackend:
    """Base protocol for direct batched swarm execution."""

    def __init__(self, spec: BackendSpec) -> None:
        self.spec = spec

    def generate_batch(
        self,
        requests: Sequence[GenerationRequest],
        *,
        deadline_mono: float,
    ) -> list[GenerationResult]:
        raise NotImplementedError


class DirectClusterBackend(DirectBackend):
    """Direct async/threaded fanout to an OpenAI-compatible GPU/TPU cluster, local llama-server, or direct Groq.

    Never touches vllm-sr or mbp :30899. Supports state-preserving `</think>\\n` calm-close
    continuation when a lane hits max_tokens mid-thought and budget remains.
    """

    def __init__(
        self,
        spec: BackendSpec,
        *,
        api_key: str | None = None,
        max_workers: int | None = None,
    ) -> None:
        super().__init__(spec)
        key_env = str(spec.extra.get("api_key_env") or "")
        self.api_key = api_key if api_key is not None else (_read_dotenv_key(key_env) if key_env else "")
        self.max_workers = max_workers or (4 if spec.kind == "local_http" else min(32, max(8, spec.max_batch)))

    def _post_chat(self, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "z0int-voltron-turbo/1.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            self.spec.endpoint.rstrip("/") + "/chat/completions",
            data=body,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=max(1.0, timeout_s)) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _run_one(self, g: GenerationRequest, deadline_mono: float) -> GenerationResult:
        rem = deadline_mono - time.monotonic()
        if rem <= 0.5:
            return GenerationResult(
                lane_id=g.lane_id,
                angle=g.angle,
                text="",
                raw_text="",
                tokens_out=0,
                wall_ms=0.0,
                finish_reason="error",
                error="deadline_exceeded_before_start",
            )

        t0 = time.perf_counter()
        messages = [
            {"role": "system", "content": g.system_prompt},
            {"role": "user", "content": g.user_prompt},
        ]
        payload: dict[str, Any] = {
            "model": self.spec.model,
            "messages": messages,
            "max_tokens": int(g.max_tokens),
            "temperature": float(g.temperature),
            "top_p": float(g.top_p),
        }
        if g.seed:
            payload["seed"] = int(g.seed)
        if g.stop:
            payload["stop"] = list(g.stop)

        # Avoid wasting interactive turbo budget on unbounded thinking loops on local/cluster models.
        if self.spec.kind in ("cluster", "local_http") and not g.enable_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        elif self.spec.kind == "groq_direct" and "gpt-oss" in self.spec.model.lower():
            payload["reasoning_effort"] = "low"

        try:
            data = self._post_chat(payload, timeout_s=min(rem, 45.0))
        except Exception as exc:
            return GenerationResult(
                lane_id=g.lane_id,
                angle=g.angle,
                text="",
                raw_text="",
                tokens_out=0,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
                finish_reason="error",
                error=f"{type(exc).__name__}: {exc}"[:200],
            )

        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        raw_content = str(msg.get("content") or "")
        reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
        if reasoning and "<think>" not in raw_content:
            raw_full = f"<think>\n{reasoning}\n</think>\n{raw_content}" if raw_content else f"<think>\n{reasoning}"
        else:
            raw_full = raw_content
        finish = str(choice.get("finish_reason") or "stop")
        usage = data.get("usage") or {}
        tokens_out = int(usage.get("completion_tokens") or max(1, len(raw_full) // 4))

        final_text, closed = strip_think_block(raw_full)
        calm_closed = False

        # State-preserving calm-close continuation when truncated inside <think> and budget remains.
        rem_after = deadline_mono - time.monotonic()
        if g.calm_close and not closed and rem_after > 2.5 and self.spec.kind in ("cluster", "local_http"):
            close_budget = min(256, max(96, g.max_tokens // 3))
            partial_thought = reasoning or raw_content
            cont_msgs = [
                {"role": "system", "content": g.system_prompt},
                {"role": "user", "content": g.user_prompt},
                {
                    "role": "assistant",
                    "content": f"<think>\n{partial_thought[-2000:]}\n</think>\n",
                },
                {
                    "role": "user",
                    "content": "Output ONLY the concise final answer now (no thinking tags).",
                },
            ]
            cont_payload = {
                "model": self.spec.model,
                "messages": cont_msgs,
                "max_tokens": close_budget,
                "temperature": 0.2,
                "top_p": 0.9,
            }
            if self.spec.kind in ("cluster", "local_http"):
                cont_payload["chat_template_kwargs"] = {"enable_thinking": False}
            try:
                data2 = self._post_chat(cont_payload, timeout_s=min(rem_after - 0.5, 15.0))
                c2 = (data2.get("choices") or [{}])[0]
                t2 = str((c2.get("message") or {}).get("content") or "").strip()
                t2_clean, ok2 = strip_think_block(t2)
                if ok2 and t2_clean:
                    final_text = t2_clean
                    raw_full = raw_full + "\n</think>\n" + t2_clean
                    tokens_out += int((data2.get("usage") or {}).get("completion_tokens") or max(1, len(t2_clean) // 4))
                    finish = "calm_closed"
                    calm_closed = True
            except Exception:
                pass

        return GenerationResult(
            lane_id=g.lane_id,
            angle=g.angle,
            text=final_text,
            raw_text=raw_full,
            tokens_out=tokens_out,
            wall_ms=(time.perf_counter() - t0) * 1000.0,
            finish_reason=finish,
            calm_closed=calm_closed,
        )

    def generate_batch(
        self,
        requests: Sequence[GenerationRequest],
        *,
        deadline_mono: float,
    ) -> list[GenerationResult]:
        if not requests:
            return []
        workers = min(len(requests), self.max_workers)
        results: dict[int, GenerationResult] = {}
        with cf.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(self._run_one, req, deadline_mono): i for i, req in enumerate(requests)}
            for fut in cf.as_completed(futs):
                idx = futs[fut]
                try:
                    results[idx] = fut.result()
                except Exception as exc:
                    req = requests[idx]
                    results[idx] = GenerationResult(
                        lane_id=req.lane_id,
                        angle=req.angle,
                        text="",
                        raw_text="",
                        tokens_out=0,
                        wall_ms=0.0,
                        finish_reason="error",
                        error=f"{type(exc).__name__}: {exc}"[:200],
                    )
        return [results[i] for i in range(len(requests))]


class DirectMlxBackend(DirectBackend):
    """Direct Apple Silicon `lfm3-mlx` batched Metal 4 Voltron-1.3-mini backend (Q4 g64).

    Groups equal-prefix cohorts or runs lockstep B-lane prefill + compiled decode with:
      - Per-lane seeded top-p sampling (TEMP=0.6, TOP_P=0.95)
      - State-preserving `</think>\\n` (token 124902) forced closure at `think_budget`
      - Staging-cache release after Q4 load + full teardown after batch (per #404)
      - Optional unmerged FP16 LoRA path guard (never silently ignored)
    """

    def __init__(
        self,
        spec: BackendSpec,
        *,
        lora_path: str | None = None,
        bits: int = 4,
        gs: int = 64,
        max_t: int = 4096,
    ) -> None:
        super().__init__(spec)
        self.model_path = Path(spec.extra["model_path"])
        self.python_bin = str(spec.extra.get("python") or sys.executable)
        self.lora_path = lora_path
        self.bits = int(bits)
        self.gs = int(gs)
        self.max_t = int(max_t)
        if self.lora_path:
            lp = Path(self.lora_path).expanduser()
            if not lp.exists():
                raise FileNotFoundError(f"unmerged FP16 LoRA adapter not found: {lp}")

    def _run_in_process(self, requests: Sequence[GenerationRequest], deadline_mono: float) -> list[GenerationResult]:
        lfm3_repo = Path(os.environ.get("LFM3_MLX_REPO") or DEFAULT_LFM3_MLX_REPO)
        if str(lfm3_repo) not in sys.path:
            sys.path.insert(0, str(lfm3_repo))
        import mlx.core as mx
        from tokenizers import Tokenizer
        from lfm3_mlx.model import Dec13, build, fused_gate, fused_qkprep, fused_sconv, rope

        tok_file = self.model_path / "tokenizer.json"
        if not tok_file.exists():
            raise FileNotFoundError(f"tokenizer.json missing in {self.model_path}")
        tok = Tokenizer.from_file(str(tok_file))
        tok.no_truncation()
        tok.no_padding()

        if self.lora_path:
            raise NotImplementedError(
                "Unmerged FP16 LoRA overlay on Q4 lfm3-mlx is staged via --lora; "
                "use a vLLM/cluster endpoint with --enable-lora until Dec13 LoRA hooks land."
            )

        t_load = time.perf_counter()
        model, _ = build(str(self.model_path), maxT=self.max_t, bits=self.bits, gs=self.gs, q3_w2=False)
        mx.eval(model.parameters())
        # Release BF16 staging cache immediately after in-place Q4 conversion (#404).
        gc.collect()
        if hasattr(mx, "clear_cache"):
            mx.clear_cache()

        # Encode all prompts cleanly via chat template format (Voltron/LFM3 ChatML markers).
        encoded: list[list[int]] = []
        for req in requests:
            prompt = (
                f"<|startoftext|><|im_start|>system\n{req.system_prompt}<|im_end|>\n"
                f"<|im_start|>user\n{req.user_prompt}<|im_end|>\n"
                f"<|im_start|>assistant\n"
            )
            if not req.enable_thinking:
                prompt += "<think>\n</think>\n"
            ids = tok.encode(prompt, add_special_tokens=False).ids
            encoded.append(ids)

        # Pad batch to common length using pad=0 only for identical-length cohorts, else group by length.
        # Group prompts with identical token length so lockstep Dec13 runs at peak B=8..64 Metal throughput!
        groups: dict[int, list[int]] = {}
        for idx, ids in enumerate(encoded):
            groups.setdefault(len(ids), []).append(idx)

        nl_ids = tok.encode("\n", add_special_tokens=False).ids
        nl_id = int(nl_ids[0]) if nl_ids else 198
        outputs: dict[int, GenerationResult] = {}

        class _BatchedSampler(Dec13):
            def __init__(self, m, B: int):
                super().__init__(m, B=B, fuse=("sconv", "attn"))
                self._step_logits_c = mx.compile(self._step_logits)

            def _step_logits(self, tok_vec, off, kv, cs):
                m, B = self.m, self.B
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
                        q, k = fused_qkprep(qp, kp, a.q_norm.weight, a.k_norm.weight, cos, sin, self._eps, a.H, a.KV, B)
                        v = vp.reshape(B, 1, a.KV, a.hd).transpose(0, 2, 1, 3)
                        kb, vb = kv[ai]
                        kb, vb = mx.slice_update(kb, k, pos, [2]), mx.slice_update(vb, v, pos, [2])
                        kv2.append((kb, vb))
                        ai += 1
                        if a.win:
                            st = mx.minimum(mx.maximum(off + 1 - a.win, 0), self.maxT - a.win)
                            ks = mx.slice(kb, st.reshape(1), [2], (B, a.KV, a.win, a.hd))
                            vs = mx.slice(vb, st.reshape(1), [2], (B, a.KV, a.win, a.hd))
                            kj = (st + mx.arange(a.win, dtype=mx.int32))[None, :]
                            mask = (kj <= off) & (off - kj < a.win)
                        else:
                            ks, vs = kb, vb
                            mask = mx.arange(self.maxT, dtype=mx.int32)[None, :] <= off
                        o = mx.fast.scaled_dot_product_attention(q, ks, vs, scale=a.scale, mask=mask)
                        o = a.o_proj(fused_gate(o, a.gate_proj(hn), B * a.H * a.hd).reshape(B, 1, a.H * a.hd))
                    x = l.post_operator_norm(o) + x
                    x = x + l.post_ffn_norm(l.feed_forward(l.ffn_norm(x)))
                lg = m.lm_head(m.embedding_norm(x))[:, -1, :]
                return lg, kv2, cs2

            def start_logits(self, rows):
                c = self.m.new_cache(self.B)
                lg = self.m(mx.array(rows, dtype=mx.int32), c)[:, -1, :]
                self.off = c["off"]
                self.kv = [c["layers"][i] for i in self.attn_ids]
                self.cs = [c["layers"][i] for i in self.conv_ids]
                return lg

            def step_logits(self, tok_vec):
                lg, self.kv, self.cs = self._step_logits_c(tok_vec, mx.array(self.off, dtype=mx.int32), self.kv, self.cs)
                self.off += 1
                return lg

        def _sample_row(lg_row, temp: float, top_p: float, key):
            if temp <= 0.0:
                return int(mx.argmax(lg_row, axis=-1).item())
            probs = mx.softmax(lg_row.astype(mx.float32) / temp, axis=-1)
            idx = mx.argsort(probs, axis=-1)
            sp = mx.take_along_axis(probs, idx, axis=-1)
            cum = mx.cumsum(sp, axis=-1)
            keep = (cum > (1.0 - top_p)) | (mx.arange(probs.shape[-1]) == (probs.shape[-1] - 1))
            filt = mx.where(keep, sp, 0.0)
            pick = mx.random.categorical(mx.log(mx.maximum(filt, 1e-30)), key=key)
            return int(idx[pick].item())

        try:
            for plen, idxs in groups.items():
                B = len(idxs)
                max_new = min(max(requests[i].max_tokens for i in idxs), max(16, self.max_t - plen - 4))
                t0 = time.perf_counter()
                dec = _BatchedSampler(model, B=B)
                lg = dec.start_logits([encoded[i] for i in idxs])
                mx.eval(lg, dec.kv, dec.cs)

                lane_tokens: list[list[int]] = [[] for _ in range(B)]
                done = [False] * B
                in_think = [requests[i].enable_thinking for i in idxs]
                calm_forced = [False] * B
                force_nl = [False] * B
                keys = [mx.random.key(int(requests[i].seed or (i + 1))) for i in idxs]

                next_ids: list[int] = []
                for b, r_idx in enumerate(idxs):
                    keys[b], subk = mx.random.split(keys[b])
                    tid = _sample_row(lg[b], requests[r_idx].temperature, requests[r_idx].top_p, subk)
                    next_ids.append(tid)

                for step in range(max_new):
                    if time.monotonic() >= deadline_mono - 0.5:
                        break
                    step_in: list[int] = []
                    for b, r_idx in enumerate(idxs):
                        req = requests[r_idx]
                        tid = next_ids[b]
                        if done[b]:
                            step_in.append(EOS_ID)
                            continue
                        if force_nl[b]:
                            tid = nl_id
                            force_nl[b] = False
                        elif req.calm_close and in_think[b] and step >= req.think_budget:
                            # State-preserving </think>\n closure directly inside active KV/conv state!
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
                    lg = dec.step_logits(mx.array(step_in, dtype=mx.int32))
                    mx.eval(lg)
                    next_ids = []
                    for b, r_idx in enumerate(idxs):
                        if done[b]:
                            next_ids.append(EOS_ID)
                        else:
                            keys[b], subk = mx.random.split(keys[b])
                            next_ids.append(_sample_row(lg[b], requests[r_idx].temperature, requests[r_idx].top_p, subk))

                wall_ms = (time.perf_counter() - t0) * 1000.0
                for b, r_idx in enumerate(idxs):
                    req = requests[r_idx]
                    raw_text = tok.decode(lane_tokens[b], skip_special_tokens=False)
                    clean_text, closed = strip_think_block(raw_text)
                    fin = "stop" if done[b] else ("calm_closed" if calm_forced[b] and closed else "length")
                    outputs[r_idx] = GenerationResult(
                        lane_id=req.lane_id,
                        angle=req.angle,
                        text=clean_text,
                        raw_text=raw_text,
                        tokens_out=len(lane_tokens[b]),
                        wall_ms=wall_ms,
                        finish_reason=fin,
                        calm_closed=calm_forced[b],
                    )
        finally:
            del model
            gc.collect()
            if hasattr(mx, "clear_cache"):
                mx.clear_cache()

        _ = t_load
        return [outputs[i] for i in range(len(requests))]

    def generate_batch(
        self,
        requests: Sequence[GenerationRequest],
        *,
        deadline_mono: float,
    ) -> list[GenerationResult]:
        if not requests:
            return []
        try:
            import mlx.core  # noqa: F401
            return self._run_in_process(requests, deadline_mono)
        except ImportError:
            # Delegate cleanly to the dedicated voltron-mlx venv python if invoked from system python.
            rem = max(5.0, deadline_mono - time.monotonic())
            payload = {
                "spec": {
                    "kind": self.spec.kind,
                    "endpoint": self.spec.endpoint,
                    "model": self.spec.model,
                    "max_batch": self.spec.max_batch,
                    "privacy_max_tier": self.spec.privacy_max_tier,
                    "extra": self.spec.extra,
                },
                "lora_path": self.lora_path,
                "bits": self.bits,
                "gs": self.gs,
                "max_t": self.max_t,
                "budget_s": rem,
                "requests": [
                    {
                        "lane_id": r.lane_id,
                        "angle": r.angle,
                        "system_prompt": r.system_prompt,
                        "user_prompt": r.user_prompt,
                        "max_tokens": r.max_tokens,
                        "think_budget": r.think_budget,
                        "temperature": r.temperature,
                        "top_p": r.top_p,
                        "seed": r.seed,
                        "enable_thinking": r.enable_thinking,
                        "calm_close": r.calm_close,
                        "stop": list(r.stop),
                    }
                    for r in requests
                ],
            }
            src_root = str(Path(__file__).resolve().parents[2])
            env = {**os.environ, "PYTHONPATH": src_root + os.pathsep + os.environ.get("PYTHONPATH", "")}
            proc = subprocess.run(
                [self.python_bin, "-m", "z0int.turbo.backends"],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=rem + 15.0,
                env=env,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"voltron-mlx worker failed ({proc.returncode}): {proc.stderr.strip()[:300]}")
            rows = json.loads(proc.stdout)
            return [GenerationResult(**r) for r in rows]


def _worker_main() -> int:
    data = json.loads(sys.stdin.read())
    sp = data["spec"]
    spec = BackendSpec(
        kind=sp["kind"],
        endpoint=sp["endpoint"],
        model=sp["model"],
        max_batch=int(sp["max_batch"]),
        privacy_max_tier=sp["privacy_max_tier"],
        extra=sp.get("extra") or {},
    )
    be = DirectMlxBackend(
        spec,
        lora_path=data.get("lora_path"),
        bits=int(data.get("bits", 4)),
        gs=int(data.get("gs", 64)),
        max_t=int(data.get("max_t", 4096)),
    )
    reqs = [
        GenerationRequest(
            lane_id=r["lane_id"],
            angle=r["angle"],
            system_prompt=r["system_prompt"],
            user_prompt=r["user_prompt"],
            max_tokens=int(r["max_tokens"]),
            think_budget=int(r["think_budget"]),
            temperature=float(r["temperature"]),
            top_p=float(r["top_p"]),
            seed=int(r["seed"]),
            enable_thinking=bool(r["enable_thinking"]),
            calm_close=bool(r["calm_close"]),
            stop=tuple(r.get("stop") or ()),
        )
        for r in data["requests"]
    ]
    res = be._run_in_process(reqs, time.monotonic() + float(data.get("budget_s", 55.0)))
    print(json.dumps([r.__dict__ for r in res], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_worker_main())
