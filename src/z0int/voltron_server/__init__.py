"""Persistent local Voltron-1.3-mini Arm C Q4 MLX server + verified fast lanes + MCP bridge.

Serves pre-quantized Arm C On-Policy + 24-Step STE Q4 g64 weights on Apple Silicon Metal 4
at 127.0.0.1:11531 (~1.46 GiB resident UMA, ~280 tok/s B=1, ~1.8k-3.3k tok/s B=8..16) with:
  - Shared-prefix single-prefill lockstep batch racing (B=1..16)
  - State-preserving `</think>\\n` calm-close inside active Metal KV/ShortConv state
  - Mechanical-verifier-only Engram L1-A SQLite caching (consensus cache strictly OFF)
  - Studio memguard admission + automatic idle UMA unload
"""
from __future__ import annotations

from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 11531
DEFAULT_MODEL_ID = "voltron-1.3-armc-q4"
MODEL_ALIASES = ("voltron-1.3-armc-q4", "voltron-1.3-mini", "voltron-local")

DEFAULT_MODEL_DIR = Path.home() / ".local/share/z0int/models/voltron-1.3-mini-armc-q4-mlx"
DEFAULT_LFM3_MLX_REPO = Path.home() / "workspace/repos/lfm3-mlx"
DEFAULT_ENGRAM_REPO = Path.home() / "workspace/repos/engram"
DEFAULT_STATE_DIR = Path.home() / ".local/state/voltron-local"
DEFAULT_CACHE_DB = DEFAULT_STATE_DIR / "engram_l1a.sqlite"
DEFAULT_PRESSURE_JSON = Path.home() / ".local/state/llm-gate/pressure.json"

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "DEFAULT_MODEL_ID",
    "MODEL_ALIASES",
    "DEFAULT_MODEL_DIR",
    "DEFAULT_LFM3_MLX_REPO",
    "DEFAULT_ENGRAM_REPO",
    "DEFAULT_STATE_DIR",
    "DEFAULT_CACHE_DB",
    "DEFAULT_PRESSURE_JSON",
]
