"""Context Predictor & Speculative File Pre-Stager (VD-23).

Predicts the most relevant repository files for a task query and/or seed file(s)
in <15ms using only Python stdlib so harnesses (turn-packet preflight, T3,
Hermes) can speculatively pre-stage exact relevant files instead of wasting
turns grep-wandering.

Design invariants:
- **Zero third-party dependencies**: pure Python stdlib only.
- **Privacy by construction**: the trained index stores ONLY relative repo file
  paths, symbolic lowercase keyword tokens, and numeric co-edit / frequency
  weights. Zero raw file contents, zero raw user prompts, zero commit bodies,
  and zero secrets are stored. Index files are written atomically with ``0600``
  permissions.
- **Strict chronological zero-leakage evaluation**: ``evaluate_chronological``
  splits commit history strictly by time (first ``train_ratio`` train, last
  ``1 - train_ratio`` sealed test) and compares against a Most-Frequent-Files
  baseline on both query-only and seed-file + query tasks.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any, Collection, Iterable, Sequence

SCHEMA_VERSION = "z0int.context_predictor.v1"
EVAL_SCHEMA_VERSION = "z0int.context_predictor_eval.v1"

DEFAULT_MAX_COMMITS = 2000
DEFAULT_MAX_FILES_PER_COMMIT = 40
DEFAULT_HALF_LIFE_COMMITS = 200.0
DEFAULT_BM25_K1 = 1.2
DEFAULT_BM25_B = 0.75
DEFAULT_MAX_COEDIT_NEIGHBORS = 32
DEFAULT_MAX_FILES_PER_TOKEN = 96

# Common English & git-commit boilerplate tokens that add noise without signal.
_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "into",
        "is",
        "it",
        "its",
        "no",
        "not",
        "of",
        "on",
        "or",
        "so",
        "that",
        "the",
        "their",
        "this",
        "to",
        "up",
        "use",
        "using",
        "via",
        "when",
        "with",
        # Git/commit boilerplate
        "add",
        "added",
        "adding",
        "bump",
        "change",
        "changed",
        "changes",
        "chore",
        "clean",
        "cleanup",
        "commit",
        "doc",
        "docs",
        "feat",
        "file",
        "files",
        "fix",
        "fixed",
        "fixes",
        "improve",
        "make",
        "merge",
        "minor",
        "move",
        "new",
        "only",
        "pr",
        "pull",
        "refactor",
        "remove",
        "removed",
        "rename",
        "request",
        "revert",
        "set",
        "style",
        "support",
        "update",
        "updated",
        "wip",
        # Overly generic path segments / extensions
        "src",
        "lib",
        "py",
        "js",
        "ts",
        "tsx",
        "jsx",
        "go",
        "rs",
        "md",
        "json",
        "yaml",
        "yml",
        "toml",
        "txt",
        "sh",
        "init",
        "index",
        "main",
    }
)

_CAMEL_RE_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_RE_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+")
_HEX_LIKE_RE = re.compile(r"^[0-9a-f]{12,}$")
_SECRET_WORD_RE = re.compile(
    r"(?i)(?:^|[\s\"'(=:,])(?:sk-[a-z0-9_-]{8,}|sk_[a-z0-9_-]{8,}|gh[pous]_[a-z0-9_]{8,}|"
    r"github_pat_[a-z0-9_]{8,}|xox[baprs]-[a-z0-9-]{8,}|akia[0-9a-z]{12,}|eyj[a-z0-9_-]{12,}\.[a-z0-9_.-]+)"
)
_SECRET_PREFIXES = ("sk_", "sk-", "ghp_", "gho_", "ghu_", "ghs_", "github_pat_", "xox", "akia")

_TEST_EXTS = frozenset({".py", ".go", ".ts", ".tsx", ".js", ".jsx", ".rs", ".cc", ".cpp", ".c"})


class ContextPredictorError(ValueError):
    """Raised when git extraction, model loading, or CLI inputs are invalid."""


@dataclass(frozen=True)
class CommitRecord:
    """Minimal, privacy-safe representation of a single git commit."""

    commit_hash: str
    timestamp: int
    subject: str
    files: tuple[str, ...]

    @property
    def subject_tokens(self) -> tuple[str, ...]:
        return tuple(tokenize(self.subject))


@dataclass(frozen=True)
class Prediction:
    """Single predicted file with score and human-readable attribution reasons."""

    path: str
    score: float
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "score": round(self.score, 6),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class TaskMetrics:
    """Evaluation metrics for one prediction task against a frequency baseline."""

    evaluated_commits: int
    recall_at_k: dict[int, float]
    hit_rate_at_k: dict[int, float]
    mrr: float
    median_latency_ms: float
    p95_latency_ms: float
    baseline_recall_at_k: dict[int, float]
    baseline_hit_rate_at_k: dict[int, float]
    baseline_mrr: float
    lift_recall_at_5: float
    lift_recall_at_10: float
    lift_mrr: float
    relative_lift_recall_at_5: float | None
    relative_lift_mrr: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluated_commits": self.evaluated_commits,
            "recall_at_k": {str(k): round(v, 6) for k, v in self.recall_at_k.items()},
            "hit_rate_at_k": {str(k): round(v, 6) for k, v in self.hit_rate_at_k.items()},
            "mrr": round(self.mrr, 6),
            "median_latency_ms": round(self.median_latency_ms, 4),
            "p95_latency_ms": round(self.p95_latency_ms, 4),
            "baseline": {
                "recall_at_k": {str(k): round(v, 6) for k, v in self.baseline_recall_at_k.items()},
                "hit_rate_at_k": {str(k): round(v, 6) for k, v in self.baseline_hit_rate_at_k.items()},
                "mrr": round(self.baseline_mrr, 6),
            },
            "lift_recall_at_5": round(self.lift_recall_at_5, 6),
            "lift_recall_at_10": round(self.lift_recall_at_10, 6),
            "lift_mrr": round(self.lift_mrr, 6),
            "relative_lift_recall_at_5": (
                round(self.relative_lift_recall_at_5, 4)
                if self.relative_lift_recall_at_5 is not None
                else None
            ),
            "relative_lift_mrr": (
                round(self.relative_lift_mrr, 4)
                if self.relative_lift_mrr is not None
                else None
            ),
        }


@dataclass(frozen=True)
class EvaluationReport:
    """Strict chronological holdout evaluation report."""

    schema: str
    total_commits: int
    train_commits: int
    test_commits: int
    train_ratio: float
    indexed_files: int
    query_only: TaskMetrics
    seed_plus_query: TaskMetrics

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "total_commits": self.total_commits,
            "train_commits": self.train_commits,
            "test_commits": self.test_commits,
            "train_ratio": self.train_ratio,
            "indexed_files": self.indexed_files,
            "query_only": self.query_only.to_dict(),
            "seed_plus_query": self.seed_plus_query.to_dict(),
        }


def tokenize(text: str) -> list[str]:
    """Extract normalized symbolic tokens from a query, subject, or file path.

    Drops stopwords, pure numbers, short 1-char tokens, long hex hashes, and
    secret-like tokens (pre-split and post-split) so the index stays compact
    and privacy-safe.
    """
    if not text:
        return []
    scrubbed = _SECRET_WORD_RE.sub(" ", text)
    expanded = _CAMEL_RE_2.sub(r"\1 \2", _CAMEL_RE_1.sub(r"\1 \2", scrubbed))
    raw_parts = _TOKEN_SPLIT_RE.split(expanded)
    tokens: list[str] = []
    for part in raw_parts:
        tok = part.lower()
        if len(tok) < 2 or len(tok) > 40:
            continue
        if tok.isdigit():
            continue
        if tok in _STOPWORDS:
            continue
        if _HEX_LIKE_RE.match(tok):
            continue
        if tok.startswith(_SECRET_PREFIXES):
            continue
        # Drop long mixed alphanumeric secret-like strings (e.g. random keys).
        if len(tok) >= 20 and sum(ch.isdigit() for ch in tok) >= 4:
            continue
        tokens.append(tok)
    return tokens


def _normalize_rel_path(raw: str) -> str | None:
    """Normalize a git-reported file path to a clean relative POSIX path."""
    p = raw.strip().strip('"')
    if not p:
        return None
    p = p.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p or p.startswith("/") or ".." in p.split("/"):
        return None
    return p


def _canonical_stem_and_is_test(rel_path: str) -> tuple[str, bool, str]:
    """Return ``(canonical_stem, is_test, ext)`` for test/source affinity pairing."""
    name = rel_path.rsplit("/", 1)[-1]
    lower = name.lower()

    # Handle double-extension JS/TS test names like foo.test.ts / foo.spec.tsx
    for marker in (".test.", ".spec."):
        if marker in lower:
            idx = lower.index(marker)
            stem = lower[:idx]
            ext = "." + lower.rsplit(".", 1)[-1]
            return stem, True, ext

    if "." in lower:
        stem, ext_body = lower.rsplit(".", 1)
        ext = "." + ext_body
    else:
        stem, ext = lower, ""

    is_test = False
    if stem.startswith("test_") and len(stem) > 5:
        stem = stem[5:]
        is_test = True
    elif stem.endswith("_test") and len(stem) > 5:
        stem = stem[:-5]
        is_test = True
    elif stem.endswith("_spec") and len(stem) > 5:
        stem = stem[:-5]
        is_test = True
    elif "/tests/" in f"/{rel_path.lower()}" or rel_path.lower().startswith("tests/"):
        is_test = True

    return stem, is_test, ext


def _path_tokens(rel_path: str) -> list[str]:
    """Extract symbolic tokens from a file path, including stem bigrams."""
    base_tokens = tokenize(rel_path)
    # Also include filename stem (without extension) as a compound token if underscored
    name = rel_path.rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0].lower() if "." in name else name.lower()
    if "_" in stem and 3 <= len(stem) <= 40 and not _HEX_LIKE_RE.match(stem):
        if stem not in _STOPWORDS:
            base_tokens.append(stem)
    return base_tokens


def _write_json_0600(path: Path, payload: dict[str, Any], *, compact: bool = True) -> None:
    """Atomically write JSON with strict ``0600`` file permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        json.dumps(payload, separators=(",", ":"), sort_keys=True)
        if compact
        else json.dumps(payload, indent=2, sort_keys=True) + "\n"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".ctxpred-", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _verify_git_repo(repo_path: Path) -> None:
    if not repo_path.exists() or not repo_path.is_dir():
        raise ContextPredictorError(f"Repository path does not exist or is not a directory: {repo_path}")
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or proc.stdout.strip().lower() != "true":
        raise ContextPredictorError(f"Not a git repository: {repo_path}")


def list_existing_files(repo_path: str | Path) -> set[str]:
    """Return the set of currently existing tracked relative paths in ``repo_path``."""
    root = Path(repo_path)
    _verify_git_repo(root)
    proc = subprocess.run(
        ["git", "-C", str(root), "-c", "core.quotepath=false", "ls-files", "-z"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ContextPredictorError(f"git ls-files failed for {root}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    existing: set[str] = set()
    for entry in proc.stdout.decode("utf-8", "replace").split("\x00"):
        norm = _normalize_rel_path(entry)
        if norm and (root / norm).exists():
            existing.add(norm)
    return existing


def extract_git_commits(
    repo_path: str | Path,
    *,
    max_commits: int = DEFAULT_MAX_COMMITS,
    max_files_per_commit: int = DEFAULT_MAX_FILES_PER_COMMIT,
) -> list[CommitRecord]:
    """Extract chronological non-merge commit records from a git repository.

    Runs read-only ``git -C <repo> log --reverse --no-merges --name-only``.
    Skips mega-commits touching more than ``max_files_per_commit`` files so
    bulk renames/reformats do not pollute co-edit weights.
    """
    root = Path(repo_path)
    _verify_git_repo(root)
    if max_commits <= 0:
        return []

    sentinel = "\x1e"
    sep = "\x1f"
    cmd = [
        "git",
        "-C",
        str(root),
        "-c",
        "core.quotepath=false",
        "log",
        "--no-merges",
        f"-n{int(max_commits)}",
        "--reverse",
        "--name-only",
        f"--format={sentinel}%H{sep}%ct{sep}%s",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", check=False)
    if proc.returncode != 0:
        stderr = proc.stderr.strip().lower()
        # Brand-new git repo with no commits yet -> return empty list gracefully.
        if "does not have any commits yet" in stderr or "your current branch" in stderr:
            return []
        raise ContextPredictorError(f"git log failed for {root}: {proc.stderr.strip()}")

    commits: list[CommitRecord] = []
    for chunk in proc.stdout.split(sentinel):
        chunk = chunk.strip()
        if not chunk:
            continue
        lines = chunk.splitlines()
        header = lines[0]
        parts = header.split(sep, 2)
        if len(parts) < 3:
            continue
        commit_hash, ts_raw, subject = parts[0].strip(), parts[1].strip(), parts[2].strip()
        try:
            ts = int(ts_raw)
        except ValueError:
            ts = 0

        seen: set[str] = set()
        files: list[str] = []
        for raw_line in lines[1:]:
            norm = _normalize_rel_path(raw_line)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            files.append(norm)

        if not files:
            continue
        if max_files_per_commit > 0 and len(files) > max_files_per_commit:
            continue

        commits.append(
            CommitRecord(
                commit_hash=commit_hash,
                timestamp=ts,
                subject=subject,
                files=tuple(files),
            )
        )

    return commits


@dataclass
class ContextPredictorModel:
    """Fast dual-signal + recency-prior file predictor (<15ms per query).

    Signals:
    1. Time-decayed co-edit transition graph ``P(file_b | file_a)`` + automatic
       test/source affinity pairing (``foo.py <-> test_foo.py``, ``foo.go <-> foo_test.go``).
    2. Symbolic keyword-to-file BM25 inverted index (from commit subjects &
       file path segments).
    3. Recency prior tie-breaker.
    """

    trained_commits: int = 0
    half_life_commits: float = DEFAULT_HALF_LIFE_COMMITS
    bm25_k1: float = DEFAULT_BM25_K1
    bm25_b: float = DEFAULT_BM25_B
    file_weights: dict[str, float] = field(default_factory=dict)
    file_doc_len: dict[str, float] = field(default_factory=dict)
    coedit: dict[str, dict[str, float]] = field(default_factory=dict)
    token_index: dict[str, dict[str, float]] = field(default_factory=dict)

    # Derived runtime lookup caches (rebuilt on fit() and load())
    _idf: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _avgdl: float = field(default=1.0, init=False, repr=False)
    _max_file_weight: float = field(default=1.0, init=False, repr=False)
    _top_recent_files: list[str] = field(default_factory=list, init=False, repr=False)
    _stem_index: dict[str, list[str]] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self._rebuild_caches()

    def _rebuild_caches(self) -> None:
        n_files = len(self.file_weights)
        if n_files == 0:
            self._idf = {}
            self._avgdl = 1.0
            self._max_file_weight = 1.0
            self._top_recent_files = []
            self._stem_index = {}
            return

        total_dl = sum(self.file_doc_len.values())
        self._avgdl = max(total_dl / n_files, 1.0)
        self._max_file_weight = max(self.file_weights.values(), default=1.0)
        if self._max_file_weight <= 0.0:
            self._max_file_weight = 1.0

        self._idf = {
            tok: math.log(1.0 + (n_files - len(postings) + 0.5) / (len(postings) + 0.5))
            for tok, postings in self.token_index.items()
            if postings
        }

        self._top_recent_files = sorted(
            self.file_weights.keys(),
            key=lambda p: (-self.file_weights[p], p),
        )

        stem_map: dict[str, list[str]] = defaultdict(list)
        for path in self.file_weights:
            stem, _is_test, _ext = _canonical_stem_and_is_test(path)
            if len(stem) >= 2:
                stem_map[stem].append(path)
        self._stem_index = dict(stem_map)

    def fit(
        self,
        commits: Sequence[CommitRecord],
        *,
        max_coedit_neighbors: int = DEFAULT_MAX_COEDIT_NEIGHBORS,
        max_files_per_token: int = DEFAULT_MAX_FILES_PER_TOKEN,
    ) -> "ContextPredictorModel":
        """Train the predictor strictly on the provided chronological commits."""
        file_weights: dict[str, float] = defaultdict(float)
        coedit_raw: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        token_raw: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        file_doc_len: dict[str, float] = defaultdict(float)

        n = len(commits)
        half_life = max(float(self.half_life_commits), 1.0)
        seen_path_tokens: set[str] = set()

        for idx, commit in enumerate(commits):
            age = (n - 1) - idx
            decay_w = 0.5 ** (age / half_life)
            files = commit.files
            if not files:
                continue

            # Focused commits carry sharper co-edit & keyword signals than wide commits.
            commit_focus = 1.0 / math.sqrt(len(files))
            subj_tokens = tokenize(commit.subject)
            subj_counts = Counter(subj_tokens)

            for path in files:
                file_weights[path] += decay_w

                # Index file path segments once per file with strong symbolic weight.
                if path not in seen_path_tokens:
                    seen_path_tokens.add(path)
                    p_counts = Counter(_path_tokens(path))
                    for tok, cnt in p_counts.items():
                        w = 2.5 * float(cnt)
                        token_raw[tok][path] += w
                        file_doc_len[path] += w

                # Accumulate time-decayed commit subject keyword associations.
                if subj_counts:
                    for tok, cnt in subj_counts.items():
                        w = decay_w * commit_focus * float(cnt)
                        token_raw[tok][path] += w
                        file_doc_len[path] += w

            # Update symmetric co-edit transition graph.
            if len(files) >= 2:
                pair_w = decay_w / math.sqrt(len(files) - 1)
                for i, fa in enumerate(files):
                    nbrs_a = coedit_raw[fa]
                    for j in range(i + 1, len(files)):
                        fb = files[j]
                        nbrs_a[fb] += pair_w
                        coedit_raw[fb][fa] += pair_w

        # Prune co-edit adjacency lists and token postings for compact JSON & <15ms queries.
        pruned_coedit: dict[str, dict[str, float]] = {}
        for fa, nbrs in coedit_raw.items():
            top_nbrs = sorted(nbrs.items(), key=lambda kv: (-kv[1], kv[0]))[:max_coedit_neighbors]
            if top_nbrs:
                pruned_coedit[fa] = {fb: round(w, 6) for fb, w in top_nbrs}

        pruned_tokens: dict[str, dict[str, float]] = {}
        for tok, postings in token_raw.items():
            top_postings = sorted(postings.items(), key=lambda kv: (-kv[1], kv[0]))[:max_files_per_token]
            if top_postings:
                pruned_tokens[tok] = {p: round(w, 6) for p, w in top_postings}

        self.trained_commits = n
        self.file_weights = {p: round(w, 6) for p, w in file_weights.items()}
        self.file_doc_len = {p: round(w, 6) for p, w in file_doc_len.items()}
        self.coedit = pruned_coedit
        self.token_index = pruned_tokens
        self._rebuild_caches()
        return self

    def _test_affinity_matches(
        self,
        seed_path: str,
        existing_files: Collection[str] | None = None,
    ) -> dict[str, float]:
        """Find test/source counterpart files for ``seed_path`` in O(1)."""
        stem, is_test, ext = _canonical_stem_and_is_test(seed_path)
        if len(stem) < 2:
            return {}

        matches: dict[str, float] = {}
        candidates = self._stem_index.get(stem, ())
        for cand in candidates:
            if cand == seed_path:
                continue
            cand_stem, cand_is_test, cand_ext = _canonical_stem_and_is_test(cand)
            if cand_stem != stem:
                continue
            if cand_is_test != is_test:
                # Exact test <-> source counterpart.
                score = 1.0 if (ext == cand_ext or not ext or not cand_ext) else 0.7
                matches[cand] = max(matches.get(cand, 0.0), score)

        # Also probe live existing_files for newly added test/source counterparts
        # even if they were not yet seen during training.
        if existing_files and ext in _TEST_EXTS:
            parent_dir = seed_path.rsplit("/", 1)[0] if "/" in seed_path else ""
            probe_paths: list[str] = []
            if not is_test:
                if ext == ".py":
                    probe_paths.extend(
                        [
                            f"tests/test_{stem}.py",
                            f"tests/{stem}_test.py",
                            f"{parent_dir}/test_{stem}.py" if parent_dir else f"test_{stem}.py",
                        ]
                    )
                elif ext == ".go":
                    probe_paths.append(f"{parent_dir}/{stem}_test.go" if parent_dir else f"{stem}_test.go")
                elif ext in (".ts", ".tsx", ".js", ".jsx"):
                    probe_paths.extend(
                        [
                            f"{parent_dir}/{stem}.test{ext}" if parent_dir else f"{stem}.test{ext}",
                            f"{parent_dir}/{stem}.spec{ext}" if parent_dir else f"{stem}.spec{ext}",
                        ]
                    )
            else:
                if ext == ".py":
                    probe_paths.append(f"{parent_dir}/{stem}.py" if parent_dir else f"{stem}.py")
                elif ext == ".go":
                    probe_paths.append(f"{parent_dir}/{stem}.go" if parent_dir else f"{stem}.go")
            for probe in probe_paths:
                if probe != seed_path and probe in existing_files:
                    matches[probe] = max(matches.get(probe, 0.0), 1.0)

        return matches

    def predict(
        self,
        query: str = "",
        recent_files: Sequence[str] = (),
        k: int = 8,
        existing_files: Collection[str] | None = None,
        *,
        exclude_recent: bool = True,
    ) -> list[Prediction]:
        """Predict the top-``k`` most relevant files in <15ms.

        Args:
            query: Natural language task description or commit subject.
            recent_files: Already-known / open / recently edited seed file paths.
            k: Number of predictions to return.
            existing_files: Optional set of currently existing relative repo paths;
                any candidate not in this set is filtered out before ranking.
            exclude_recent: If True, do not return files already in ``recent_files``.
        """
        if k <= 0:
            return []

        norm_recent: list[str] = []
        recent_set: set[str] = set()
        for raw_p in recent_files:
            norm = _normalize_rel_path(raw_p)
            if norm and norm not in recent_set:
                norm_recent.append(norm)
                recent_set.add(norm)

        existing_set: set[str] | None
        if existing_files is None:
            existing_set = None
        elif isinstance(existing_files, set):
            existing_set = existing_files
        else:
            existing_set = set(existing_files)

        def _allowed(path: str) -> bool:
            if exclude_recent and path in recent_set:
                return False
            if existing_set is not None and path not in existing_set:
                return False
            return True

        # Signal 1a: Co-edit transition scores P(cand | seed)
        coedit_scores: dict[str, float] = defaultdict(float)
        coedit_source: dict[str, str] = {}
        # Signal 1b: Automatic test/source affinity scores
        affinity_scores: dict[str, float] = defaultdict(float)

        for rank_idx, seed in enumerate(norm_recent):
            # More recent seed files receive slightly higher weight.
            seed_weight = 1.0 / (1.0 + 0.15 * rank_idx)
            denom = self.file_weights.get(seed, 0.0) + 1.0
            nbrs = self.coedit.get(seed)
            if nbrs:
                for cand, raw_w in nbrs.items():
                    if not _allowed(cand):
                        continue
                    cond_p = (raw_w / denom) * seed_weight
                    if cond_p > coedit_scores[cand]:
                        coedit_source[cand] = seed
                    coedit_scores[cand] += cond_p

            for cand, aff_w in self._test_affinity_matches(seed, existing_set).items():
                if _allowed(cand):
                    affinity_scores[cand] = max(affinity_scores[cand], aff_w * seed_weight)

        # Signal 2: Symbolic keyword BM25 scores
        query_tokens = tokenize(query)
        bm25_scores: dict[str, float] = defaultdict(float)
        bm25_matched_tokens: dict[str, list[str]] = defaultdict(list)

        if query_tokens:
            k1 = self.bm25_k1
            b = self.bm25_b
            avgdl = self._avgdl
            # Deduplicate query tokens while preserving order
            unique_q = list(dict.fromkeys(query_tokens))
            for tok in unique_q:
                postings = self.token_index.get(tok)
                if not postings:
                    continue
                idf = self._idf.get(tok, 0.0)
                if idf <= 0.0:
                    continue
                for cand, tf in postings.items():
                    if not _allowed(cand):
                        continue
                    dl = self.file_doc_len.get(cand, avgdl)
                    norm_tf = (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * (dl / avgdl)))
                    bm25_scores[cand] += idf * norm_tf
                    if len(bm25_matched_tokens[cand]) < 4:
                        bm25_matched_tokens[cand].append(tok)

        # Build bounded candidate pool (never scans entire repo).
        candidates: set[str] = set()
        candidates.update(coedit_scores.keys())
        candidates.update(affinity_scores.keys())
        candidates.update(bm25_scores.keys())

        # Add top recent files as fallback / recency tie-breaker pool.
        recent_cap = max(k * 4, 32)
        added_recent = 0
        for path in self._top_recent_files:
            if _allowed(path):
                candidates.add(path)
                added_recent += 1
                if added_recent >= recent_cap:
                    break

        if not candidates:
            return []

        max_coedit = max(coedit_scores.values(), default=0.0)
        max_bm25 = max(bm25_scores.values(), default=0.0)
        log_max_w = math.log1p(self._max_file_weight) or 1.0

        has_coedit = max_coedit > 0.0 or bool(affinity_scores)
        has_bm25 = max_bm25 > 0.0

        if has_coedit and has_bm25:
            w_coedit, w_aff, w_bm25, w_rec = 0.40, 0.20, 0.35, 0.05
        elif has_coedit:
            w_coedit, w_aff, w_bm25, w_rec = 0.65, 0.25, 0.0, 0.10
        elif has_bm25:
            w_coedit, w_aff, w_bm25, w_rec = 0.0, 0.0, 0.85, 0.15
        else:
            w_coedit, w_aff, w_bm25, w_rec = 0.0, 0.0, 0.0, 1.0

        scored: list[Prediction] = []
        for cand in candidates:
            c_norm = (coedit_scores[cand] / max_coedit) if (max_coedit > 0.0 and cand in coedit_scores) else 0.0
            a_norm = affinity_scores.get(cand, 0.0)
            b_norm = (bm25_scores[cand] / max_bm25) if (max_bm25 > 0.0 and cand in bm25_scores) else 0.0
            r_norm = math.log1p(self.file_weights.get(cand, 0.0)) / log_max_w

            total = w_coedit * c_norm + w_aff * a_norm + w_bm25 * b_norm + w_rec * r_norm
            if total <= 0.0:
                continue

            reasons: list[str] = []
            if c_norm > 0.0 and cand in coedit_source:
                reasons.append(f"coedit:{coedit_source[cand]}")
            if a_norm > 0.0:
                reasons.append("test_pair")
            if b_norm > 0.0 and bm25_matched_tokens.get(cand):
                reasons.append("bm25:" + ",".join(bm25_matched_tokens[cand]))
            if not reasons:
                reasons.append("recency")

            scored.append(Prediction(path=cand, score=total, reasons=tuple(reasons)))

        scored.sort(key=lambda pred: (-pred.score, pred.path))
        return scored[:k]

    def to_dict(self) -> dict[str, Any]:
        """Serialize model to a privacy-safe JSON-compatible dictionary."""
        return {
            "schema": SCHEMA_VERSION,
            "trained_commits": self.trained_commits,
            "half_life_commits": self.half_life_commits,
            "bm25_k1": self.bm25_k1,
            "bm25_b": self.bm25_b,
            "file_weights": self.file_weights,
            "file_doc_len": self.file_doc_len,
            "coedit": self.coedit,
            "token_index": self.token_index,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ContextPredictorModel":
        if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
            raise ContextPredictorError(
                f"Unsupported or corrupt context predictor index schema: {data.get('schema') if isinstance(data, dict) else type(data).__name__}"
            )
        return cls(
            trained_commits=int(data.get("trained_commits", 0)),
            half_life_commits=float(data.get("half_life_commits", DEFAULT_HALF_LIFE_COMMITS)),
            bm25_k1=float(data.get("bm25_k1", DEFAULT_BM25_K1)),
            bm25_b=float(data.get("bm25_b", DEFAULT_BM25_B)),
            file_weights={str(k): float(v) for k, v in (data.get("file_weights") or {}).items()},
            file_doc_len={str(k): float(v) for k, v in (data.get("file_doc_len") or {}).items()},
            coedit={
                str(fa): {str(fb): float(w) for fb, w in nbrs.items()}
                for fa, nbrs in (data.get("coedit") or {}).items()
            },
            token_index={
                str(tok): {str(p): float(w) for p, w in postings.items()}
                for tok, postings in (data.get("token_index") or {}).items()
            },
        )

    def save(self, path: str | Path) -> Path:
        """Save compact JSON index atomically with ``0600`` permissions."""
        out = Path(path)
        _write_json_0600(out, self.to_dict(), compact=True)
        return out

    @classmethod
    def load(cls, path: str | Path) -> "ContextPredictorModel":
        src = Path(path)
        if not src.exists():
            raise ContextPredictorError(f"Index file not found: {src}")
        try:
            data = json.loads(src.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ContextPredictorError(f"Failed to read index {src}: {exc}") from exc
        return cls.from_dict(data)


def _score_predictions(
    predicted_paths: Sequence[str],
    targets: set[str],
    k_values: Sequence[int],
) -> tuple[dict[int, float], dict[int, float], float]:
    """Compute Recall@k, HitRate@k, and Reciprocal Rank for one commit."""
    recalls: dict[int, float] = {}
    hits: dict[int, float] = {}
    denom = float(len(targets))
    for k in k_values:
        top_k = predicted_paths[:k]
        found = sum(1 for p in top_k if p in targets)
        recalls[k] = (found / denom) if denom > 0 else 0.0
        hits[k] = 1.0 if found > 0 else 0.0

    rr = 0.0
    for rank, path in enumerate(predicted_paths, start=1):
        if path in targets:
            rr = 1.0 / float(rank)
            break
    return recalls, hits, rr


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(math.ceil(pct * len(ordered))) - 1))
    return ordered[idx]


def evaluate_chronological(
    commits: Sequence[CommitRecord],
    *,
    train_ratio: float = 0.7,
    k_values: Sequence[int] = (5, 10),
    existing_files: Collection[str] | None = None,
    half_life_commits: float = DEFAULT_HALF_LIFE_COMMITS,
) -> EvaluationReport:
    """Strictly chronological zero-leakage holdout evaluation vs frequency baseline.

    Splits ``commits`` into ``first train_ratio`` (train) and ``last 1 - train_ratio``
    (sealed test) without shuffling so ZERO future information leaks into training.
    """
    if not (0.0 < train_ratio < 1.0):
        raise ContextPredictorError(f"train_ratio must be in (0, 1), got {train_ratio}")
    k_tuple = tuple(sorted({int(k) for k in k_values if int(k) > 0}))
    if not k_tuple:
        raise ContextPredictorError("k_values must contain at least one positive integer")
    max_k = max(k_tuple)

    total = len(commits)
    split_idx = int(total * train_ratio)
    train_commits = list(commits[:split_idx])
    test_commits = list(commits[split_idx:])

    model = ContextPredictorModel(half_life_commits=half_life_commits).fit(train_commits)

    # Most-Frequent-Files Baseline trained ONLY on train_commits.
    freq_counts: Counter[str] = Counter()
    for c in train_commits:
        for f in c.files:
            freq_counts[f] += 1
    existing_set = set(existing_files) if existing_files is not None else None
    baseline_ranked = [
        p
        for p, _cnt in sorted(freq_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if existing_set is None or p in existing_set
    ]

    def _run_task(*, use_seed: bool) -> TaskMetrics:
        m_recall_sums = {k: 0.0 for k in k_tuple}
        m_hit_sums = {k: 0.0 for k in k_tuple}
        m_rr_sum = 0.0

        b_recall_sums = {k: 0.0 for k in k_tuple}
        b_hit_sums = {k: 0.0 for k in k_tuple}
        b_rr_sum = 0.0

        latencies_ms: list[float] = []
        evaluated = 0

        for commit in test_commits:
            files = (
                [f for f in commit.files if f in existing_set]
                if existing_set is not None
                else list(commit.files)
            )
            if use_seed:
                if len(files) < 2:
                    continue
                seed = files[0]
                targets = set(files[1:])
                recent = (seed,)
                base_preds = [p for p in baseline_ranked if p != seed][:max_k]
            else:
                if not files:
                    continue
                targets = set(files)
                recent = ()
                base_preds = baseline_ranked[:max_k]

            t0 = time.perf_counter()
            preds = model.predict(
                query=commit.subject,
                recent_files=recent,
                k=max_k,
                existing_files=existing_set,
            )
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            pred_paths = [p.path for p in preds]
            m_rec, m_hit, m_rr = _score_predictions(pred_paths, targets, k_tuple)
            b_rec, b_hit, b_rr = _score_predictions(base_preds, targets, k_tuple)

            for k in k_tuple:
                m_recall_sums[k] += m_rec[k]
                m_hit_sums[k] += m_hit[k]
                b_recall_sums[k] += b_rec[k]
                b_hit_sums[k] += b_hit[k]
            m_rr_sum += m_rr
            b_rr_sum += b_rr
            evaluated += 1

        denom = float(evaluated) if evaluated > 0 else 1.0
        m_recall = {k: m_recall_sums[k] / denom for k in k_tuple}
        m_hit = {k: m_hit_sums[k] / denom for k in k_tuple}
        m_mrr = m_rr_sum / denom

        b_recall = {k: b_recall_sums[k] / denom for k in k_tuple}
        b_hit = {k: b_hit_sums[k] / denom for k in k_tuple}
        b_mrr = b_rr_sum / denom

        r5 = m_recall.get(5, 0.0)
        b_r5 = b_recall.get(5, 0.0)
        r10 = m_recall.get(10, 0.0)
        b_r10 = b_recall.get(10, 0.0)

        return TaskMetrics(
            evaluated_commits=evaluated,
            recall_at_k=m_recall,
            hit_rate_at_k=m_hit,
            mrr=m_mrr,
            median_latency_ms=statistics.median(latencies_ms) if latencies_ms else 0.0,
            p95_latency_ms=_percentile(latencies_ms, 0.95),
            baseline_recall_at_k=b_recall,
            baseline_hit_rate_at_k=b_hit,
            baseline_mrr=b_mrr,
            lift_recall_at_5=r5 - b_r5,
            lift_recall_at_10=r10 - b_r10,
            lift_mrr=m_mrr - b_mrr,
            relative_lift_recall_at_5=(r5 / b_r5) if b_r5 > 0.0 else None,
            relative_lift_mrr=(m_mrr / b_mrr) if b_mrr > 0.0 else None,
        )

    return EvaluationReport(
        schema=EVAL_SCHEMA_VERSION,
        total_commits=total,
        train_commits=len(train_commits),
        test_commits=len(test_commits),
        train_ratio=train_ratio,
        indexed_files=len(model.file_weights),
        query_only=_run_task(use_seed=False),
        seed_plus_query=_run_task(use_seed=True),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m z0int.context_predictor",
        description="Context Predictor & Speculative File Pre-Stager (VD-23).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_train = sub.add_parser("train", help="Train a context predictor index from git history.")
    p_train.add_argument("--repo", required=True, help="Path to git repository.")
    p_train.add_argument("--out", required=True, help="Output JSON index path (written with 0600 perms).")
    p_train.add_argument("--max-commits", type=int, default=DEFAULT_MAX_COMMITS)
    p_train.add_argument("--max-files-per-commit", type=int, default=DEFAULT_MAX_FILES_PER_COMMIT)
    p_train.add_argument("--half-life", type=float, default=DEFAULT_HALF_LIFE_COMMITS)

    p_pred = sub.add_parser("predict", help="Predict relevant files from a trained index.")
    p_pred.add_argument("--index", required=True, help="Path to trained JSON index.")
    p_pred.add_argument("--repo", default=None, help="Optional repo path to filter out deleted files.")
    p_pred.add_argument("--query", default="", help="Task query or commit subject.")
    p_pred.add_argument("--recent", nargs="*", default=(), help="Seed / recently edited relative file paths.")
    p_pred.add_argument("-k", type=int, default=8, help="Number of files to predict.")
    p_pred.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_eval = sub.add_parser("eval", help="Run strict chronological zero-leakage holdout evaluation.")
    p_eval.add_argument("--repo", required=True, help="Path to git repository.")
    p_eval.add_argument("--max-commits", type=int, default=1000)
    p_eval.add_argument("--max-files-per-commit", type=int, default=DEFAULT_MAX_FILES_PER_COMMIT)
    p_eval.add_argument("--train-ratio", type=float, default=0.7)
    p_eval.add_argument("--half-life", type=float, default=DEFAULT_HALF_LIFE_COMMITS)
    p_eval.add_argument("--out", default=None, help="Optional path to save eval JSON (0600 perms).")
    p_eval.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "train":
            t0 = time.perf_counter()
            commits = extract_git_commits(
                args.repo,
                max_commits=args.max_commits,
                max_files_per_commit=args.max_files_per_commit,
            )
            model = ContextPredictorModel(half_life_commits=args.half_life).fit(commits)
            out_path = model.save(args.out)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            summary = {
                "schema": SCHEMA_VERSION,
                "out": str(out_path),
                "trained_commits": model.trained_commits,
                "indexed_files": len(model.file_weights),
                "indexed_tokens": len(model.token_index),
                "elapsed_ms": round(elapsed_ms, 2),
            }
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "predict":
            model = ContextPredictorModel.load(args.index)
            existing = list_existing_files(args.repo) if args.repo else None
            t0 = time.perf_counter()
            preds = model.predict(
                query=args.query,
                recent_files=args.recent,
                k=args.k,
                existing_files=existing,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "latency_ms": round(elapsed_ms, 4),
                            "predictions": [p.to_dict() for p in preds],
                        },
                        indent=2,
                    )
                )
            else:
                for idx, pred in enumerate(preds, start=1):
                    print(f"{idx:2d}. {pred.path}  (score={pred.score:.4f}; {', '.join(pred.reasons)})")
                print(f"({len(preds)} predictions in {elapsed_ms:.2f}ms)")
            return 0

        if args.command == "eval":
            commits = extract_git_commits(
                args.repo,
                max_commits=args.max_commits,
                max_files_per_commit=args.max_files_per_commit,
            )
            # Strict zero-leakage evaluation: do not pass HEAD's existing_files
            # into historical holdout evaluation, since that would leak future
            # file creations/deletions.
            report = evaluate_chronological(
                commits,
                train_ratio=args.train_ratio,
                k_values=(5, 10),
                existing_files=None,
                half_life_commits=args.half_life,
            )
            payload = report.to_dict()
            if args.out:
                _write_json_0600(Path(args.out), payload, compact=False)
            if args.as_json:
                print(json.dumps(payload, indent=2))
            else:
                q = report.query_only
                s = report.seed_plus_query
                print(
                    f"commits={report.total_commits} (train={report.train_commits}, test={report.test_commits}, "
                    f"indexed_files={report.indexed_files})"
                )
                print(
                    f"query_only (n={q.evaluated_commits}): "
                    f"R@5={q.recall_at_k[5]:.4f} (base {q.baseline_recall_at_k[5]:.4f}, lift {q.lift_recall_at_5:+.4f}), "
                    f"R@10={q.recall_at_k[10]:.4f}, MRR={q.mrr:.4f} (base {q.baseline_mrr:.4f}, lift {q.lift_mrr:+.4f}), "
                    f"median={q.median_latency_ms:.3f}ms"
                )
                print(
                    f"seed+query (n={s.evaluated_commits}): "
                    f"R@5={s.recall_at_k[5]:.4f} (base {s.baseline_recall_at_k[5]:.4f}, lift {s.lift_recall_at_5:+.4f}), "
                    f"R@10={s.recall_at_k[10]:.4f}, MRR={s.mrr:.4f} (base {s.baseline_mrr:.4f}, lift {s.lift_mrr:+.4f}), "
                    f"median={s.median_latency_ms:.3f}ms"
                )
            return 0
    except ContextPredictorError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
