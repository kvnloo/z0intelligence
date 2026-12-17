"""Per-route disable/rollback switch for SLM offload routes (config-level, no restart, survives restart).

One file per route: <routes_dir>/<route_id>.toml (default ~/.local/state/functional-sr/routes). A route's switch edits only its
own file. The registry re-reads the directory on every snapshot rebuild (SNAP_TTL, 3 s), so a disable takes effect without a
restart and, being a file, is identical after one. Absent file = enabled (no behaviour change). A file that is present but
unreadable, or whose `enabled` is not a TOML boolean, counts as DISABLED (fail closed).

Disabling marks every matching endpoint `blocked`; tokenomics then refuses it (429 no_headroom, why="route disabled ...") and
never falls through to another route for a pinned lane. Every change snapshots the prior file to .history/<route>/<ns>.toml and
appends one line to route_events.jsonl, so rollback is a file copy and state is auditable.

Known limit: this governs endpoints functional_sr itself dispatches. It cannot stop the mbp vllm-sr router's own cascades
(vllm-sr/free, auto, ...) from choosing a model inside the router.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import time
import tomllib
from pathlib import Path

# route_id -> endpoint-id glob patterns (case-insensitive). Routes with no endpoint yet are listed on purpose: disabling one
# pre-blocks any endpoint that later appears under that name.
CATALOG: dict[str, tuple[str, ...]] = {
    "voltron-local": ("local/*", "vllm-sr/local"),
    "inkling-small-public": ("vllm-sr/b/nim-inkling-2-small", "vllm-sr/m/inkling-2-small", "boat/*inkling-2-small*"),
    "inkling-mini-4a": ("*inkling-mini*", "*inkling-2-mini*"),
    "zaya": ("*zaya*",),
}
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _check_id(route_id: str) -> str:
    if not _ID_RE.match(route_id or ""):
        raise ValueError(f"bad route id {route_id!r}")
    return route_id


def default_dir() -> Path:
    return Path.home() / ".local/state/functional-sr/routes"


def _q(s: str) -> str:
    return json.dumps(str(s))  # JSON string escapes are valid TOML basic-string escapes


def render(*, enabled: bool, reason: str, actor: str, ts: str, match: tuple[str, ...]) -> str:
    return (f"enabled = {'true' if enabled else 'false'}\nreason = {_q(reason)}\nactor = {_q(actor)}\nts = {_q(ts)}\n"
            f"match = [{', '.join(_q(m) for m in match)}]\n")


def read_route(routes_dir: Path, route_id: str) -> dict:
    """-> {id, enabled, match, reason, actor, ts, source: 'default'|'file'|'invalid-file'}."""
    p = Path(routes_dir) / f"{_check_id(route_id)}.toml"
    base = {"id": route_id, "enabled": True, "match": list(CATALOG.get(route_id, ())), "reason": "", "actor": "", "ts": "",
            "source": "default"}
    if not p.exists():
        return base
    try:
        d = tomllib.loads(p.read_text())
        if not isinstance(d.get("enabled"), bool):
            raise ValueError("enabled must be a boolean")
        match = d.get("match")
        if match is not None and not (isinstance(match, list) and all(isinstance(m, str) for m in match)):
            raise ValueError("match must be a list of strings")
        return {**base, "enabled": d["enabled"], "match": list(match) if match else base["match"],
                "reason": str(d.get("reason", "")), "actor": str(d.get("actor", "")), "ts": str(d.get("ts", "")), "source": "file"}
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        return {**base, "enabled": False, "reason": f"invalid route file ({e}); failing closed", "source": "invalid-file"}


def list_routes(routes_dir: Path | None) -> list[dict]:
    if routes_dir is None:
        return [read_route(default_dir(), r) for r in CATALOG]
    ids = list(CATALOG)
    d = Path(routes_dir)
    if d.is_dir():
        ids += sorted(p.stem for p in d.glob("*.toml") if p.stem not in CATALOG and _ID_RE.match(p.stem))
    return [read_route(d, r) for r in ids]


def apply(endpoints: dict, routes_dir: Path | None, notes: list[str] | None = None) -> list[str]:
    """Block endpoints of disabled routes in place. Returns the disabled route ids."""
    if routes_dir is None:
        return []
    off = []
    for r in list_routes(routes_dir):
        if r["enabled"]:
            continue
        off.append(r["id"])
        why = f"route disabled: {r['id']}" + (f" ({r['reason']})" if r["reason"] else "")
        hit = 0
        for e in endpoints.values():
            eid = e.id.lower()
            if any(fnmatch.fnmatchcase(eid, pat.lower()) for pat in r["match"]):
                e.blocked, hit = why, hit + 1
        if notes is not None:
            notes.append(f"route {r['id']} disabled by switch ({hit} endpoint(s) blocked)")
    return off


def _event(routes_dir: Path, route_id: str, frm: str, to: str, actor: str, reason: str, ref: str = ""):
    with (routes_dir / "route_events.jsonl").open("a") as f:
        f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "route_id": route_id, "from_state": frm, "to_state": to,
                            "actor": actor, "reason": reason, "evidence_ref": ref}) + "\n")


def _state(r: dict) -> str:
    return "enabled" if r["enabled"] else "disabled"


def _snapshot(routes_dir: Path, route_id: str) -> Path | None:
    p = routes_dir / f"{route_id}.toml"
    h = routes_dir / ".history" / route_id
    h.mkdir(parents=True, exist_ok=True)
    s = h / f"{time.time_ns()}.toml"
    if p.exists():
        shutil.copy2(p, s)
    else:  # first change: snapshot the implicit default (enabled) so even the first disable can be rolled back
        s.write_text(render(enabled=True, reason="default (no file)", actor="default", ts="",
                            match=tuple(CATALOG.get(route_id, ()))))
    return s


def _write(routes_dir: Path, route_id: str, text: str):
    tmp = routes_dir / f".{route_id}.toml.tmp"
    tmp.write_text(text)
    os.replace(tmp, routes_dir / f"{route_id}.toml")  # atomic: a reader never sees a half-written switch


def set_enabled(routes_dir: Path, route_id: str, enabled: bool, *, actor: str, reason: str) -> dict:
    routes_dir = Path(routes_dir)
    _check_id(route_id)
    routes_dir.mkdir(parents=True, exist_ok=True)
    cur = read_route(routes_dir, route_id)
    _snapshot(routes_dir, route_id)
    _write(routes_dir, route_id, render(enabled=enabled, reason=reason, actor=actor, ts=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                        match=tuple(cur["match"])))
    new = read_route(routes_dir, route_id)
    _event(routes_dir, route_id, _state(cur), _state(new), actor, reason)
    return new


def rollback(routes_dir: Path, route_id: str, *, actor: str, reason: str = "rollback") -> dict:
    """Restore the newest snapshot of this route's file (the state before the last change)."""
    routes_dir = Path(routes_dir)
    _check_id(route_id)
    snaps = sorted((routes_dir / ".history" / route_id).glob("*.toml"), key=lambda p: int(p.stem)) if (routes_dir / ".history" / route_id).is_dir() else []
    if not snaps:
        raise LookupError(f"no history for route {route_id}")
    cur = read_route(routes_dir, route_id)
    prev = snaps[-1]
    _write(routes_dir, route_id, prev.read_text())
    prev.unlink()  # consumed; a second rollback steps one change further back
    new = read_route(routes_dir, route_id)
    _event(routes_dir, route_id, _state(cur), _state(new), actor, reason, ref=str(prev.name))
    return new
