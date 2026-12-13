#!/usr/bin/env python3
"""Fail-closed runtime training firewall for Restricted Competition Data (Exit 4 on violation).

Enforces:
  1. Hugging Face gated license for `google/physical-engineerings-last-exam` (PLE):
     STRICTLY EVALUATION-ONLY — zero model training, SFT, DPO, GRPO, RLVR, LoRA, or fine-tuning.
  2. Three-Party R&D Agreement §6.1–§6.2 Data Firewall (Zero Commercial Contamination):
     Restricted Competition Data may never enter training corpora, trace extractors, or weights.

Usage inside any training script (call BEFORE loading datasets or trainers):
    from restricted_training_guard import assert_training_clean
    assert_training_clean(
        paths=[args.traces_dir, args.work_dir],
        gcs_uris=[args.gcs_run_dir],
        jsonl_files=[args.traces_dir / "sft.jsonl", args.traces_dir / "dpo.jsonl", args.traces_dir / "rlvr.jsonl"],
    )

CLI:
    python3 gcp-sprint/stage1/restricted_training_guard.py --check-paths <p...> --check-jsonl <f...>
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

EXIT_VIOLATION = 4
SENTINEL_FILENAME = ".NO_TRAINING_SENTINEL"
CANARY_FILE_ENV_VAR = "TRAINING_GUARD_CANARY_FILE"

# Path / URI / dataset identifiers that are NEVER allowed as training inputs.
RESTRICTED_URI_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ple_hf_dataset",
        re.compile(r"physical[-_]engineerings[-_]last[-_]exam", re.IGNORECASE),
    ),
    ("ple_eval_bucket", re.compile(r"ple[-_]eval[-_]only", re.IGNORECASE)),
    (
        "restricted_comp_data",
        re.compile(r"restricted[-_]competition[-_]data", re.IGNORECASE),
    ),
    ("kaggle_restricted", re.compile(r"kaggle[-_]restricted", re.IGNORECASE)),
    (
        "ple_harness_dir",
        re.compile(r"(?:^|[/\\])ple[-_]harness(?:[/\\]|$)", re.IGNORECASE),
    ),
    (
        "ple_eval_config",
        re.compile(r"(?:^|[/\\])ple[-_]eval(?:[/\\]|$)", re.IGNORECASE),
    ),
    (
        "vqcc_restricted_files",
        re.compile(r"(?:FeMoCo76o113e\.fcidump|kickmix\.so)", re.IGNORECASE),
    ),
)

# Environment variables that must NEVER be present in a training process.
FORBIDDEN_TRAINING_ENV_PREFIXES: tuple[str, ...] = ("PLE_",)
FORBIDDEN_TRAINING_ENV_EXACT: frozenset[str] = frozenset(
    {
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
        "KAGGLE_API_TOKEN",
        "KAGGLE_KEY",
    }
)

# Content / canary fingerprints catching direct OR indirect (transcript) leakage into JSONL training sets.
# Keep these specific to gated PLE task deliverables and restricted sentinels so normal code never false-positives.
RESTRICTED_CONTENT_CANARIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "no_training_sentinel",
        re.compile(r"RESTRICTED EVALUATION-ONLY DATA", re.IGNORECASE),
    ),
    (
        "ple_dataset_id",
        re.compile(r"google/physical-engineerings-last-exam", re.IGNORECASE),
    ),
    ("ple_eval_bucket_ref", re.compile(r"gs://[^\s\"']*ple-eval-only", re.IGNORECASE)),
    (
        "restricted_gcs_ref",
        re.compile(r"gs://[^\s\"']*restricted-competition-data", re.IGNORECASE),
    ),
)


# Task-document entity canaries are NOT stored in this repo (the repo may become public).
# Supply them out-of-repo: TRAINING_GUARD_CANARY_FILE=<path>, one `label<TAB>regex` per line.
def _load_external_canaries(
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[tuple[str, re.Pattern[str]], ...], list[str]]:
    """Load out-of-repo `label<TAB>regex` canaries, failing closed on any config/parse error."""
    env_map = os.environ if env is None else env
    raw_path = env_map.get(CANARY_FILE_ENV_VAR)
    if not raw_path:
        return (), []

    p = Path(raw_path)
    try:
        if not p.exists():
            return (), [
                f"env:{CANARY_FILE_ENV_VAR}: canary file does not exist: {raw_path!r}"
            ]
        if not p.is_file():
            return (), [
                f"env:{CANARY_FILE_ENV_VAR}: canary path is not a file: {raw_path!r}"
            ]
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return (), [
            f"env:{CANARY_FILE_ENV_VAR}: unreadable canary file {raw_path!r} (fail-closed): {exc}"
        ]

    out: list[tuple[str, re.Pattern[str]]] = []
    violations: list[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if "\t" not in raw_line:
            violations.append(
                f"env:{CANARY_FILE_ENV_VAR}:{p.name}:{lineno}: malformed canary line (expected 'label<TAB>regex')"
            )
            continue
        label, pat = raw_line.split("\t", 1)
        label = label.strip()
        pat = pat.strip()
        if not label:
            violations.append(
                f"env:{CANARY_FILE_ENV_VAR}:{p.name}:{lineno}: empty canary label"
            )
            continue
        if not pat:
            violations.append(
                f"env:{CANARY_FILE_ENV_VAR}:{p.name}:{lineno}: empty canary regex pattern for '{label}'"
            )
            continue
        try:
            rx = re.compile(pat, re.IGNORECASE)
        except re.error as exc:
            violations.append(
                f"env:{CANARY_FILE_ENV_VAR}:{p.name}:{lineno}: invalid canary regex for '{label}': {exc}"
            )
            continue
        out.append((label, rx))
    return tuple(out), violations


class RestrictedTrainingViolation(RuntimeError):
    """Raised when restricted evaluation-only data is detected in a training context."""

    def __init__(self, violations: list[str]) -> None:
        self.violations = list(violations)
        summary = "; ".join(self.violations[:10])
        super().__init__(
            f"PLE/Restricted Data Training Firewall blocked execution ({len(self.violations)} violation(s)): {summary}"
        )


def _check_string_identifiers(value: str, context: str, violations: list[str]) -> None:
    for label, rx in RESTRICTED_URI_PATTERNS:
        if rx.search(value):
            violations.append(
                f"{context}: matched restricted identifier '{label}' in {value!r}"
            )


def _has_sentinel_in_ancestors_or_dir(path: Path) -> Path | None:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        resolved = path.expanduser()
    # Check inside directory itself (non-recursive + 1 level) and all ancestor dirs.
    check_dirs: list[Path] = []
    if resolved.is_dir():
        check_dirs.append(resolved)
    for parent in resolved.parents:
        check_dirs.append(parent)
        if parent == Path.home() or parent == Path("/"):
            break
    for d in check_dirs:
        cand = d / SENTINEL_FILENAME
        if cand.exists():
            return cand
    return None


def scan_text_for_canaries(
    text: str,
    source_label: str = "<text>",
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Scan arbitrary text/record for PLE or restricted-data canary fingerprints."""
    extra_canaries, hits = _load_external_canaries(env=env)
    for label, rx in RESTRICTED_CONTENT_CANARIES + extra_canaries:
        m = rx.search(text)
        if m:
            hits.append(
                f"{source_label}: matched restricted content canary '{label}' ({m.group(0)!r})"
            )
    return hits


def scan_jsonl_file(
    path: Path | str,
    env: Mapping[str, str] | None = None,
    *,
    _extra_canaries: tuple[tuple[str, re.Pattern[str]], ...] | None = None,
) -> list[str]:
    """Scan a JSONL or text training dataset file line-by-line for restricted content."""
    p = Path(path)
    violations: list[str] = []
    _check_string_identifiers(str(p), "jsonl_path", violations)
    sentinel = _has_sentinel_in_ancestors_or_dir(p)
    if sentinel is not None:
        violations.append(f"jsonl_path: {SENTINEL_FILENAME} present at {sentinel}")
    if _extra_canaries is None:
        extra_canaries, canary_violations = _load_external_canaries(env=env)
        violations.extend(canary_violations)
    else:
        extra_canaries = _extra_canaries
    if not p.exists():
        return violations + ["missing training input"]
    canaries = RESTRICTED_CONTENT_CANARIES + extra_canaries
    try:
        with p.open("r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                for label, rx in canaries:
                    m = rx.search(line)
                    if m:
                        violations.append(
                            f"{p.name}:{lineno}: restricted content canary '{label}' ({m.group(0)!r})"
                        )
                        if len(violations) >= 25:
                            return violations
    except (OSError, UnicodeError) as exc:
        violations.append(f"{p}: unreadable training file (fail-closed): {exc}")
    return violations


def check_training_environment(
    env: Mapping[str, str] | None = None,
    allow_hf_base_weights_token: bool = False,
) -> list[str]:
    """Ensure restricted PLE/Kaggle env tokens are not exposed inside a training process."""
    env_map = os.environ if env is None else env
    violations: list[str] = []
    for key, val in env_map.items():
        if not val:
            continue
        if key == CANARY_FILE_ENV_VAR:
            continue
        if key in FORBIDDEN_TRAINING_ENV_EXACT:
            if allow_hf_base_weights_token and key in {
                "HF_TOKEN",
                "HUGGING_FACE_HUB_TOKEN",
            }:
                continue
            violations.append(
                f"env:{key}: restricted credential/token present in training process"
            )
        elif any(key.startswith(pref) for pref in FORBIDDEN_TRAINING_ENV_PREFIXES):
            violations.append(
                f"env:{key}: PLE-scoped environment variable present in training process"
            )
        else:
            for label, rx in RESTRICTED_URI_PATTERNS:
                if rx.search(val):
                    violations.append(
                        f"env:{key}: value references restricted identifier '{label}'"
                    )
    return violations


def assert_training_clean(
    *,
    paths: Iterable[Path | str] = (),
    gcs_uris: Iterable[str] = (),
    dataset_ids: Iterable[str] = (),
    jsonl_files: Iterable[Path | str] = (),
    env: Mapping[str, str] | None = None,
    allow_hf_base_weights_token: bool = False,
    exit_on_violation: bool = False,
) -> dict[str, object]:
    """Fail-closed training firewall. Raises RestrictedTrainingViolation (or exits 4) on any hit."""
    violations: list[str] = []
    extra_canaries, canary_violations = _load_external_canaries(env=env)
    violations.extend(canary_violations)

    for raw in paths:
        p = Path(raw)
        _check_string_identifiers(str(p), "path", violations)
        sentinel = _has_sentinel_in_ancestors_or_dir(p)
        if sentinel is not None:
            violations.append(f"path:{p}: blocked by {SENTINEL_FILENAME} at {sentinel}")
        if p.exists() and p.is_dir():
            for child in sorted(p.rglob("*.jsonl")):
                violations.extend(
                    scan_jsonl_file(child, env=env, _extra_canaries=extra_canaries)
                )

    for uri in gcs_uris:
        _check_string_identifiers(str(uri), "gcs_uri", violations)

    for ds in dataset_ids:
        _check_string_identifiers(str(ds), "dataset_id", violations)

    for jf in jsonl_files:
        violations.extend(scan_jsonl_file(jf, env=env, _extra_canaries=extra_canaries))
    violations.extend(
        check_training_environment(
            env=env, allow_hf_base_weights_token=allow_hf_base_weights_token
        )
    )

    if violations:
        if exit_on_violation:
            print(
                f"[TRAINING FIREWALL BLOCKED — EXIT {EXIT_VIOLATION}] "
                f"{len(violations)} restricted-data violation(s):",
                file=sys.stderr,
            )
            for v in violations[:20]:
                print(f"  - {v}", file=sys.stderr)
            sys.exit(EXIT_VIOLATION)
        raise RestrictedTrainingViolation(violations)

    return {
        "ok": True,
        "checked_paths": len(list(paths))
        if not isinstance(paths, (list, tuple))
        else len(paths),
        "violations": [],
    }


def verify_packet(path, sha, datasets=(), uris=()):
    import hashlib
    import json

    path = Path(path)
    assert_training_clean(paths=[path, *datasets], gcs_uris=uris, jsonl_files=datasets)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError("preregistration digest mismatch")
    packet = json.loads(raw)

    def items():
        yield packet
        yield from uris
        for dataset in datasets:
            with Path(dataset).open(encoding="utf-8") as stream:
                for line in stream:
                    yield json.loads(line)

    for item in items():
        text = json.dumps(item, ensure_ascii=False)
        if re.search(
            r'(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY|(?:ghp_|hf_|sk-|AIza)[\w-]{16,}|(?:api_key|password|access_token)["\s]*[:=]\s*\S+)',
            text,
        ):
            raise ValueError("possible secret in packet")
        if any(
            pattern.search(text)
            for _, pattern in RESTRICTED_URI_PATTERNS + RESTRICTED_CONTENT_CANARIES
        ):
            raise RestrictedTrainingViolation(["restricted identifier"])
    return packet


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Fail-closed training firewall for PLE / restricted competition data."
    )
    ap.add_argument(
        "--check-paths", nargs="*", default=[], help="Local paths/directories to verify"
    )
    ap.add_argument("--check-gcs", nargs="*", default=[], help="GCS URIs to verify")
    ap.add_argument(
        "--check-datasets", nargs="*", default=[], help="Dataset IDs to verify"
    )
    ap.add_argument(
        "--check-jsonl",
        nargs="*",
        default=[],
        help="JSONL training files to scan for canaries",
    )
    ap.add_argument("--allow-hf-base-weights-token", action="store_true")
    args = ap.parse_args(argv)

    try:
        assert_training_clean(
            paths=args.check_paths,
            gcs_uris=args.check_gcs,
            dataset_ids=args.check_datasets,
            jsonl_files=args.check_jsonl,
            allow_hf_base_weights_token=args.allow_hf_base_weights_token,
            exit_on_violation=False,
        )
    except RestrictedTrainingViolation as exc:
        print(f"BLOCKED (exit {EXIT_VIOLATION}): {exc}", file=sys.stderr)
        return EXIT_VIOLATION
    print("TRAINING_FIREWALL_OK: 0 restricted-data violations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
