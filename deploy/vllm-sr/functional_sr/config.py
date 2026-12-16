"""Runtime configuration. Everything is overridable by env (FUNCTIONAL_SR_*) or by constructing Config directly (tests)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
SR_DIR = HERE.parent  # deploy/vllm-sr

DEFAULT_SR = "http://100.78.215.21:30899/v1"      # mbp live
DEFAULT_SR_SHADOW = "http://100.78.215.21:30898/v1"
DEFAULT_BOAT = "http://127.0.0.1:8109/v1"          # Boat shim (srfree)
DEFAULT_LOCAL = "http://127.0.0.1:11530/v1"        # Studio llama-server (never leaves the host)
DEFAULT_LOCAL_MODEL = "qwen3.5-4b-local"
DEFAULT_VOLTRON_LOCAL = "http://127.0.0.1:11531/v1"  # Studio local Voltron-1.3 Arm C Q4 MLX server

_ROUTING_CANDIDATES = (
    Path.home() / "workspace/repos/home/policy/routing.json",
    Path("/workspace/repos/home/policy/routing.json"),
)


def _norm(url: str) -> str:
    url = url.rstrip("/")
    for suffix in ("/chat/completions", "/v1"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    return url + "/v1"


def _seats_from_env(env) -> list[dict]:
    """Paid seats are dispatched to a configured bridge endpoint (DirectSDK / Hermes seat / ChatGPT); never through vllm-sr."""
    raw = env.get("FUNCTIONAL_SR_SEATS", "").strip()
    if raw:
        text = Path(raw).read_text() if not raw.startswith(("[", "{")) else raw
        data = json.loads(text)
        return data if isinstance(data, list) else data.get("seats", [])
    seats = []
    bridge = env.get("FUNCTIONAL_SR_SEAT_BRIDGE_URL", "")  # e.g. the Hermes directsdk plugin's OpenAI-compatible bridge
    for lane in ("claude", "claude2", "claude3", "claude4"):
        seats.append({"id": f"paid/{lane}", "kind": "direct_sdk", "lane": lane,
                      "model": env.get("FUNCTIONAL_SR_SEAT_MODEL", "claude-sonnet-5-5"),
                      "base_url": bridge, "headers": {"X-Seat-Lane": lane}})
    seats.append({"id": "paid/chatgpt", "kind": "chatgpt", "lane": "codex",
                  "model": env.get("FUNCTIONAL_SR_CHATGPT_MODEL", "gpt-6.2-sol"),
                  "base_url": env.get("FUNCTIONAL_SR_CHATGPT_URL", "")})
    return seats


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8749
    sr_url: str = DEFAULT_SR
    sr_shadow_url: str = DEFAULT_SR_SHADOW
    boat_url: str = DEFAULT_BOAT
    local_url: str = DEFAULT_LOCAL
    local_models: tuple = (DEFAULT_LOCAL_MODEL,)
    voltron_local_url: str = ""
    voltron_local_models: tuple = ()
    discover_local: bool = False
    live_json: Path = field(default_factory=lambda: Path.home() / ".local/state/routing/live.json")
    routing_json: Path | None = None
    boat_best: Path = field(default_factory=lambda: Path.home() / ".local/state/boat-lane/srfree/best.json")
    pool_json: Path = field(default_factory=lambda: SR_DIR / "pool.json")
    limits_json: Path = field(default_factory=lambda: SR_DIR / "limits.json")
    sr_config_yaml: Path = field(default_factory=lambda: SR_DIR / "config.yaml")
    offers_json: Path | None = None
    pace_json: Path = field(default_factory=lambda: Path.home() / ".z0int/state/posture/free-pace.json")
    outcomes_jsonl: Path | None = None
    saturation_json: Path | None = None
    shield_shadow_jsonl: Path | None = None
    shield_trace_dir: Path | None = None
    shield_model_path: Path | None = None
    shield_shadow_only: bool = True
    shield_deadline_ms: float = 80.0
    shield_conf_thresh: float = 0.95
    shield_temp: float = 2.22592
    shield_idle_unload_s: float = 300.0  # 0 disables idle unload of the Voltron MLX model
    saturate_free: bool = False
    direct_free: bool = False
    env_file: Path | None = None
    seats: list = field(default_factory=list)
    lam: float = 1.0                  # O14 lambda (unmeasured, agreed 2026-10-24)
    live_stale_min: float = 90.0      # live.json older than this is "stale": paid pace unknown, treated as caution
    probe_timeout: float = 2.0
    request_timeout: float = 120.0
    max_body: int = 8 * 1024 * 1024
    expected_out_tokens: int = 256
    fallback_attempts: int = 8

    @classmethod
    def from_env(cls, env=None) -> "Config":
        env = os.environ if env is None else env
        c = cls()
        c.host = env.get("FUNCTIONAL_SR_HOST", c.host)
        c.port = int(env.get("FUNCTIONAL_SR_PORT", c.port))
        base = env.get("VLLM_SR_URL") or env.get("ROUTER_BASE") or env.get("FUNCTIONAL_SR_SR_URL")
        c.sr_url = _norm(base) if base else c.sr_url
        c.sr_shadow_url = _norm(env.get("FUNCTIONAL_SR_SR_SHADOW_URL", c.sr_shadow_url))
        c.boat_url = _norm(env.get("FUNCTIONAL_SR_BOAT_URL", c.boat_url))
        c.local_url = _norm(env.get("FUNCTIONAL_SR_LOCAL_URL", c.local_url))
        explicit_local = env.get("FUNCTIONAL_SR_LOCAL_MODELS", "").strip()
        if explicit_local:
            c.local_models = tuple(m.strip() for m in explicit_local.split(",") if m.strip())
        v_url_env = env.get("FUNCTIONAL_SR_VOLTRON_URL")
        if v_url_env is None:
            c.voltron_local_url = DEFAULT_VOLTRON_LOCAL
        elif v_url_env.strip():
            c.voltron_local_url = _norm(v_url_env)
        else:
            c.voltron_local_url = ""
        explicit_voltron = env.get("FUNCTIONAL_SR_VOLTRON_MODELS", "").strip()
        if explicit_voltron:
            c.voltron_local_models = tuple(m.strip() for m in explicit_voltron.split(",") if m.strip())
        discover_env = env.get("FUNCTIONAL_SR_DISCOVER_LOCAL")
        if discover_env is not None and discover_env.strip() != "":
            c.discover_local = discover_env.strip().lower() not in ("0", "false", "no", "off")
        else:
            # Prefer live /v1/models discovery on :11530 unless FUNCTIONAL_SR_LOCAL_MODELS was explicitly pinned.
            c.discover_local = not bool(explicit_local)
        out_env = env.get("FUNCTIONAL_SR_OUTCOMES_JSONL")
        if out_env is None:
            c.outcomes_jsonl = Path.home() / ".local/state/functional-sr/outcomes.jsonl"
        elif out_env.strip():
            c.outcomes_jsonl = Path(out_env).expanduser()
        else:
            c.outcomes_jsonl = None
        sat_env = env.get("FUNCTIONAL_SR_SATURATION_JSON")
        if sat_env is None:
            c.saturation_json = Path.home() / ".local/state/functional-sr/saturation.json"
        elif sat_env.strip():
            c.saturation_json = Path(sat_env).expanduser()
        else:
            c.saturation_json = None
        sh_env = env.get("FUNCTIONAL_SR_SHIELD_JSONL")
        if sh_env is None:
            c.shield_shadow_jsonl = Path.home() / ".local/state/functional-sr/shield_shadow.jsonl"
        elif sh_env.strip():
            c.shield_shadow_jsonl = Path(sh_env).expanduser()
        else:
            c.shield_shadow_jsonl = None
        if env.get("FUNCTIONAL_SR_SHIELD_TRACE_DIR", "").strip():
            c.shield_trace_dir = Path(env["FUNCTIONAL_SR_SHIELD_TRACE_DIR"]).expanduser()
        if env.get("FUNCTIONAL_SR_SHIELD_MODEL_PATH", "").strip():
            c.shield_model_path = Path(env["FUNCTIONAL_SR_SHIELD_MODEL_PATH"]).expanduser()
        sh_only = env.get("FUNCTIONAL_SR_SHIELD_SHADOW_ONLY")
        if sh_only is not None and sh_only.strip() != "":
            c.shield_shadow_only = sh_only.strip().lower() not in ("0", "false", "no", "off")
        if env.get("FUNCTIONAL_SR_SHIELD_DEADLINE_MS"):
            c.shield_deadline_ms = float(env["FUNCTIONAL_SR_SHIELD_DEADLINE_MS"])
        if env.get("FUNCTIONAL_SR_SHIELD_CONF_THRESH"):
            c.shield_conf_thresh = float(env["FUNCTIONAL_SR_SHIELD_CONF_THRESH"])
        if env.get("FUNCTIONAL_SR_SHIELD_TEMP"):
            c.shield_temp = float(env["FUNCTIONAL_SR_SHIELD_TEMP"])
        if env.get("FUNCTIONAL_SR_SHIELD_IDLE_UNLOAD_S", "").strip():
            c.shield_idle_unload_s = max(0.0, float(env["FUNCTIONAL_SR_SHIELD_IDLE_UNLOAD_S"]))
        sat_on = env.get("FUNCTIONAL_SR_SATURATE_FREE")
        if sat_on is None or sat_on.strip() == "":
            c.saturate_free = True
        else:
            c.saturate_free = sat_on.strip().lower() not in ("0", "false", "no", "off")
        direct_on = env.get("FUNCTIONAL_SR_DIRECT_FREE")
        if direct_on is None or direct_on.strip() == "":
            c.direct_free = True
        else:
            c.direct_free = direct_on.strip().lower() not in ("0", "false", "no", "off")
        ef = env.get("FUNCTIONAL_SR_ENV_FILE")
        if ef is None:
            default_env = Path.home() / ".hermes/.env"
            c.env_file = default_env if default_env.exists() else None
        elif ef.strip():
            c.env_file = Path(ef).expanduser()
        else:
            c.env_file = None
        if env.get("FUNCTIONAL_SR_FALLBACK_ATTEMPTS"):
            c.fallback_attempts = max(1, int(env["FUNCTIONAL_SR_FALLBACK_ATTEMPTS"]))
        for attr, key in (("live_json", "FUNCTIONAL_SR_LIVE_JSON"), ("boat_best", "FUNCTIONAL_SR_BOAT_BEST"),
                          ("pool_json", "FUNCTIONAL_SR_POOL_JSON"), ("limits_json", "FUNCTIONAL_SR_LIMITS_JSON"),
                          ("sr_config_yaml", "FUNCTIONAL_SR_CONFIG_YAML"),
                          ("offers_json", "FUNCTIONAL_SR_OFFERS_JSON"), ("pace_json", "FUNCTIONAL_SR_PACE_JSON")):
            if env.get(key):
                setattr(c, attr, Path(env[key]).expanduser())
        if c.offers_json is None:
            default_offers = Path.home() / ".local/state/routing/offers.json"
            if default_offers.exists():
                c.offers_json = default_offers
        rj = env.get("FUNCTIONAL_SR_ROUTING_JSON")
        c.routing_json = Path(rj).expanduser() if rj else next((p for p in _ROUTING_CANDIDATES if p.exists()), None)
        c.lam = float(env.get("FUNCTIONAL_SR_LAMBDA", c.lam))
        c.request_timeout = float(env.get("FUNCTIONAL_SR_TIMEOUT", c.request_timeout))
        c.seats = _seats_from_env(env)
        return c
