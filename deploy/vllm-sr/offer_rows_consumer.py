"""Consumer for kerdoios.offer_rows.v1 exports (kvnloo/kerdoios#79, z0intelligence#290).

Reads ~/.local/state/routing/offers.json (or an explicit path / SR_OFFERS_JSON).
For usable rows with wired_into == "sr:free", returns per-bucket rpm/rpd/tpm/tpd
limits and measured remaining values. Exports older than 26 hours are treated as
absent. When a fresh export is present and a model has no matching row, callers
keep their hard-coded limits.json defaults and log "offers: no row".
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Callable, Mapping

OFFERS_SCHEMA = "kerdoios.offer_rows.v1"
OFFERS_MAX_AGE_S = 26 * 3600.0
DEFAULT_OFFERS_PATH = Path.home() / ".local" / "state" / "routing" / "offers.json"

LIMIT_DIMS = ("rpm", "rpd", "tpm", "tpd")
_WIN_MAP = {
    "rpm": ("req", 60),
    "rpd": ("req", 86400),
    "tpm": ("tok", 60),
    "tpd": ("tok", 86400),
}

LOG = logging.getLogger("sr.offers")


def _parse_iso_ts(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val == val else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _num_or_none(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(float(raw))
        return val if val >= 0 else None
    except (TypeError, ValueError):
        return None


def default_offers_path() -> Path:
    override = os.environ.get("FUNCTIONAL_SR_OFFERS_JSON") or os.environ.get("SR_OFFERS_JSON")
    if override:
        return Path(override).expanduser()
    return DEFAULT_OFFERS_PATH


def load_sr_free_offers(
    path: Path | str | None = None,
    *,
    now: float | None = None,
    max_age_s: float = OFFERS_MAX_AGE_S,
) -> dict[str, dict[str, Any]] | None:
    """Return usable sr:free offer rows keyed by router/bucket id, or None if absent/stale."""
    target = Path(path).expanduser() if path is not None else default_offers_path()
    try:
        doc = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(doc, Mapping) or doc.get("schema") != OFFERS_SCHEMA:
        return None
    gen_ts = _parse_iso_ts(doc.get("generated_at"))
    clock = time.time() if now is None else float(now)
    if gen_ts is None or (clock - gen_ts) > max_age_s:
        return None

    rows = doc.get("rows")
    if not isinstance(rows, list):
        return None

    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("usable") is not True or row.get("wired_into") != "sr:free":
            continue
        entry: dict[str, Any] = {
            "id": str(row.get("id") or ""),
            "provider": str(row.get("provider") or ""),
            "resource": str(row.get("resource") or ""),
            "remaining": {},
            "remaining_source": {},
        }
        for lim in row.get("limits") or []:
            if not isinstance(lim, Mapping):
                continue
            name = str(lim.get("name") or "").lower()
            if name not in LIMIT_DIMS:
                continue
            cap = _num_or_none(lim.get("limit"))
            if cap is not None:
                entry[name] = cap
            rem = _num_or_none(lim.get("remaining"))
            src = str(lim.get("remaining_source") or "unknown")
            if rem is not None and src != "unknown":
                entry["remaining"][name] = rem
                entry["remaining_source"][name] = src

        keys: list[str] = []
        if entry["id"]:
            keys.append(entry["id"])
        if entry["provider"] and entry["resource"]:
            tail = entry["resource"].split("/")[-1]
            derived = f"{entry['provider']}-{tail}"
            if derived not in keys:
                keys.append(derived)
        for key in keys:
            indexed[key] = entry
    return indexed


def merge_limit_rows(
    base_rows: Mapping[str, Mapping[str, Any]],
    *,
    offers_path: Path | str | None = None,
    now: float | None = None,
    log: Callable[[str], Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Overlay fresh sr:free offer rows onto limits.json rows; log 'offers: no row' for misses."""
    merged: dict[str, dict[str, Any]] = {k: dict(v) for k, v in base_rows.items() if isinstance(v, Mapping)}
    offers = load_sr_free_offers(offers_path, now=now)
    if offers is None:
        return merged

    emit = log if log is not None else LOG.info
    for key, row in list(merged.items()):
        offer = offers.get(key)
        if offer is None:
            emit(f"offers: no row for {key}")
            continue
        updated = dict(row)
        for dim in LIMIT_DIMS:
            if dim in offer and offer[dim] is not None:
                updated[dim] = offer[dim]
        if offer.get("remaining"):
            updated["offer_remaining"] = dict(offer["remaining"])
            updated["offer_remaining_source"] = dict(offer["remaining_source"])
        merged[key] = updated

    for key, offer in offers.items():
        if key not in merged:
            row = {dim: offer[dim] for dim in LIMIT_DIMS if dim in offer and offer[dim] is not None}
            if offer.get("remaining"):
                row["offer_remaining"] = dict(offer["remaining"])
                row["offer_remaining_source"] = dict(offer["remaining_source"])
            if row:
                merged[key] = row
    return merged


def apply_offer_window_limits(
    bucket_name: str,
    base_win: Mapping[str, Mapping[int, int]],
    *,
    offers_path: Path | str | None = None,
    now: float | None = None,
    log: Callable[[str], Any] | None = None,
) -> dict[str, dict[int, int]]:
    """Overlay fresh sr:free offer rows onto free_pool's {'req'|'tok': {window_s: cap}} dict."""
    out: dict[str, dict[int, int]] = {k: dict(v) for k, v in base_win.items()}
    offers = load_sr_free_offers(offers_path, now=now)
    if offers is None:
        return out
    emit = log if log is not None else LOG.info
    offer = offers.get(bucket_name)
    if offer is None:
        emit(f"offers: no row for {bucket_name}")
        return out
    for dim, (kind, win_s) in _WIN_MAP.items():
        if dim in offer and offer[dim] is not None:
            out.setdefault(kind, {})[win_s] = int(offer[dim])
    return out
