"""Read-only, fail-closed loaders for the optional sibling packages (Octave-X, Engram).

Resolution order for each package: an installed module first, then an optional checkout named by
SYNERGY_OCTAVE_PATH / OCTAVE_REPO and SYNERGY_ENGRAM_PATH / ENGRAM_REPO. Nothing here writes to
those trees; they are only appended to sys.path. If the module cannot be imported the loader raises
DependencyUnavailable.
"""
from __future__ import annotations

import importlib
import os
import sys
from types import ModuleType


class DependencyUnavailable(ImportError):
    pass


def _root(*envs: str) -> str:
    for env in envs:
        val = os.environ.get(env, "")
        if val:
            return val
    return ""


def _load(envs: tuple[str, ...], module: str) -> ModuleType:
    root = _root(*envs)
    try:
        return importlib.import_module(module)
    except Exception:  # noqa: BLE001 - fall through to the optional checkout
        pass
    if root and os.path.isdir(root):
        if root not in sys.path:
            sys.path.append(root)  # append, never shadow our own modules
        try:
            return importlib.import_module(module)
        except Exception as e:  # noqa: BLE001 - any import failure means unavailable
            raise DependencyUnavailable(f"{module} unavailable from {root!r}: {e}") from None
    raise DependencyUnavailable(f"{module} is not installed and no checkout path is set ({'/'.join(envs)})")


def octave() -> ModuleType:
    return _load(("SYNERGY_OCTAVE_PATH", "OCTAVE_REPO"), "octave")


def engram_cache() -> ModuleType:
    return _load(("SYNERGY_ENGRAM_PATH", "ENGRAM_REPO"), "engram.cache_store")


def availability() -> dict[str, str]:
    out = {}
    for name, fn in (("octave", octave), ("engram", engram_cache)):
        try:
            mod = fn()
            out[name] = f"ok ({os.path.basename(os.path.dirname(mod.__file__ or '')) or name})"
        except DependencyUnavailable as e:
            out[name] = f"unavailable: {e}"
    return out
