from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import time

import pytest

from z0int import context_predictor as cp


def _git(repo: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    return path


def _commit_files(
    repo: Path,
    files: dict[str, str | None],
    subject: str,
    *,
    timestamp: int,
) -> str:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            if target.exists():
                target.unlink()
            _git(repo, "rm", "-f", rel)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            _git(repo, "add", rel)
    ts_str = f"{timestamp} +0000"
    _git(
        repo,
        "commit",
        "-m",
        subject,
        env_extra={"GIT_AUTHOR_DATE": ts_str, "GIT_COMMITTER_DATE": ts_str},
    )
    return _git(repo, "rev-parse", "HEAD").strip()


def test_chronological_zero_leakage_split(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    base_ts = 1_700_000_000

    # First 7 commits: auth module only
    for i in range(7):
        _commit_files(
            repo,
            {
                "src/auth_service.py": f"v = {i}\n",
                "tests/test_auth_service.py": f"assert {i} == {i}\n",
            },
            f"feat(auth): harden token verifier iteration {i}",
            timestamp=base_ts + i * 60,
        )

    # Last 3 commits (future sealed test): billing module only
    for i in range(3):
        _commit_files(
            repo,
            {
                "src/billing_ledger.py": f"b = {i}\n",
                "tests/test_billing_ledger.py": f"assert {i} == {i}\n",
            },
            f"feat(billing): reconcile invoice ledger {i}",
            timestamp=base_ts + (10 + i) * 60,
        )

    commits = cp.extract_git_commits(repo)
    assert len(commits) == 10
    assert [c.timestamp for c in commits] == sorted(c.timestamp for c in commits)

    # Fit on first 70% strictly and verify zero leakage of future files/tokens
    split_idx = int(len(commits) * 0.7)
    train_model = cp.ContextPredictorModel().fit(commits[:split_idx])
    assert "src/billing_ledger.py" not in train_model.file_weights
    assert "tests/test_billing_ledger.py" not in train_model.file_weights
    assert "billing" not in train_model.token_index
    assert "invoice" not in train_model.token_index

    report = cp.evaluate_chronological(commits, train_ratio=0.7, k_values=(5, 10))
    assert report.total_commits == 10
    assert report.train_commits == 7
    assert report.test_commits == 3
    assert report.indexed_files == 2
    assert report.query_only.evaluated_commits == 3
    assert report.seed_plus_query.evaluated_commits == 3


def test_coedit_and_keyword_prediction_beat_frequency_baseline(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    ts = 1_700_100_000

    # Noisy decoy files edited very frequently so the frequency baseline always predicts them.
    for i in range(12):
        _commit_files(
            repo,
            {
                "CHANGELOG.md": f"entry {i}\n",
                "README.md": f"doc {i}\n",
                "NOTES.md": f"note {i}\n",
                "STATUS.md": f"status {i}\n",
                "META.md": f"meta {i}\n",
            },
            f"chore: update release notes {i}",
            timestamp=ts,
        )
        ts += 60

    # Three distinct co-edited subsystems across train + test.
    subsystems = [
        (
            "src/payments/stripe_gateway.py",
            "src/payments/webhook_router.py",
            "tests/test_stripe_gateway.py",
            "stripe payment webhook retry",
        ),
        (
            "src/search/inverted_index.py",
            "src/search/bm25_ranker.py",
            "tests/test_bm25_ranker.py",
            "bm25 search ranking tokenizer",
        ),
        (
            "src/telemetry/span_exporter.py",
            "src/telemetry/batch_queue.py",
            "tests/test_span_exporter.py",
            "telemetry span batch exporter",
        ),
    ]

    # Repeat 6 cycles chronologically -> first 70% train, last 30% test.
    for cycle in range(6):
        for f1, f2, f3, subj in subsystems:
            _commit_files(
                repo,
                {
                    f1: f"cycle = {cycle}\n",
                    f2: f"cycle = {cycle}\n",
                    f3: f"assert {cycle} >= 0\n",
                },
                f"feat: {subj} pass {cycle}",
                timestamp=ts,
            )
            ts += 60

    commits = cp.extract_git_commits(repo)
    report = cp.evaluate_chronological(commits, train_ratio=0.7, k_values=(5, 10))

    assert report.query_only.recall_at_k[5] > report.query_only.baseline_recall_at_k[5]
    assert report.query_only.lift_recall_at_5 > 0.5
    assert report.query_only.lift_mrr > 0.5

    assert report.seed_plus_query.recall_at_k[5] > report.seed_plus_query.baseline_recall_at_k[5]
    assert report.seed_plus_query.lift_recall_at_5 > 0.5
    assert report.seed_plus_query.lift_mrr > 0.5


def test_keyword_query_ranks_exact_module_first() -> None:
    commits = [
        cp.CommitRecord("a1", 100, "feat(scheduler): add cron jitter window", ("src/scheduler/cron_runner.py",)),
        cp.CommitRecord("a2", 200, "feat(cache): evict stale redis keys", ("src/cache/redis_pool.py",)),
        cp.CommitRecord("a3", 300, "feat(oauth): refresh jwt signing keys", ("src/auth/jwt_signer.py",)),
    ]
    model = cp.ContextPredictorModel().fit(commits)
    preds = model.predict(query="refresh jwt oauth signing keys", k=3)
    assert preds
    assert preds[0].path == "src/auth/jwt_signer.py"
    assert any(r.startswith("bm25:") for r in preds[0].reasons)


def test_test_source_affinity_pairing() -> None:
    # Files never co-edited in the same commit, but share canonical stems.
    commits = [
        cp.CommitRecord("c1", 100, "add python module", ("src/pkg/alpha_engine.py",)),
        cp.CommitRecord("c2", 110, "add python test", ("tests/test_alpha_engine.py",)),
        cp.CommitRecord("c3", 120, "add go module", ("cmd/server/router.go",)),
        cp.CommitRecord("c4", 130, "add go test", ("cmd/server/router_test.go",)),
        cp.CommitRecord("c5", 140, "add ts component", ("web/components/panel.ts",)),
        cp.CommitRecord("c6", 150, "add ts test", ("web/components/panel.test.ts",)),
    ]
    model = cp.ContextPredictorModel().fit(commits)

    py_preds = model.predict(recent_files=["src/pkg/alpha_engine.py"], k=3)
    assert py_preds[0].path == "tests/test_alpha_engine.py"
    assert "test_pair" in py_preds[0].reasons

    go_preds = model.predict(recent_files=["cmd/server/router.go"], k=3)
    assert go_preds[0].path == "cmd/server/router_test.go"
    assert "test_pair" in go_preds[0].reasons

    ts_preds = model.predict(recent_files=["web/components/panel.test.ts"], k=3)
    assert ts_preds[0].path == "web/components/panel.ts"
    assert "test_pair" in ts_preds[0].reasons


def test_deleted_file_filtering(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    ts = 1_700_200_000
    _commit_files(
        repo,
        {
            "src/legacy_parser.py": "x = 1\n",
            "src/modern_parser.py": "x = 2\n",
        },
        "feat(parser): add legacy and modern parser",
        timestamp=ts,
    )
    _commit_files(
        repo,
        {"src/legacy_parser.py": None},
        "chore(parser): delete legacy parser",
        timestamp=ts + 60,
    )

    commits = cp.extract_git_commits(repo)
    model = cp.ContextPredictorModel().fit(commits)
    existing = cp.list_existing_files(repo)

    assert "src/legacy_parser.py" not in existing
    assert "src/modern_parser.py" in existing

    preds = model.predict(query="parser legacy modern", k=5, existing_files=existing)
    predicted_paths = [p.path for p in preds]
    assert "src/legacy_parser.py" not in predicted_paths
    assert "src/modern_parser.py" in predicted_paths


def test_mega_commit_filtering(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    ts = 1_700_300_000

    # Normal commit (2 files) -> kept
    _commit_files(
        repo,
        {"src/core.py": "a = 1\n", "tests/test_core.py": "assert True\n"},
        "feat(core): initial engine",
        timestamp=ts,
    )
    # Mega-commit (50 files) -> skipped by default max_files_per_commit=40
    mega_files = {f"bulk/file_{i:02d}.py": f"v = {i}\n" for i in range(50)}
    _commit_files(repo, mega_files, "chore: bulk format 50 files", timestamp=ts + 60)

    commits = cp.extract_git_commits(repo, max_files_per_commit=40)
    assert len(commits) == 1
    assert commits[0].files == ("src/core.py", "tests/test_core.py")


def test_latency_under_budget_on_1000_files() -> None:
    commits: list[cp.CommitRecord] = []
    for i in range(500):
        mod = i % 200
        f_src = f"src/pkg_{mod // 20}/module_{mod:03d}.py"
        f_tst = f"tests/pkg_{mod // 20}/test_module_{mod:03d}.py"
        f_aux = f"src/pkg_{mod // 20}/helper_{(mod + 1) % 200:03d}.py"
        commits.append(
            cp.CommitRecord(
                commit_hash=f"deadbeef{i:04d}",
                timestamp=1_700_000_000 + i * 10,
                subject=f"feat(pkg_{mod // 20}): optimize module_{mod:03d} pipeline worker",
                files=(f_src, f_tst, f_aux),
            )
        )

    model = cp.ContextPredictorModel().fit(commits)
    assert len(model.file_weights) >= 400

    latencies_ms: list[float] = []
    for i in range(50):
        t0 = time.perf_counter()
        preds = model.predict(
            query=f"optimize module_{i:03d} pipeline worker",
            recent_files=[f"src/pkg_{i // 20}/module_{i:03d}.py"],
            k=8,
        )
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert preds

    latencies_ms.sort()
    median_ms = latencies_ms[len(latencies_ms) // 2]
    max_ms = latencies_ms[-1]
    assert median_ms < 15.0, f"median latency {median_ms:.2f}ms exceeded 15ms target"
    assert max_ms < 50.0, f"max latency {max_ms:.2f}ms exceeded 50ms budget"


def test_save_load_roundtrip_0600_and_privacy(tmp_path: Path) -> None:
    secret_token = "sk-proj-supersecretapikey1234567890"
    raw_hex_secret = "abcdef0123456789abcdef0123456789"
    commits = [
        cp.CommitRecord(
            commit_hash="1111111",
            timestamp=1000,
            subject=f"feat(vault): rotate credentials {secret_token} {raw_hex_secret}",
            files=("src/vault/rotator.py", "tests/test_rotator.py"),
        ),
        cp.CommitRecord(
            commit_hash="2222222",
            timestamp=2000,
            subject="fix(vault): retry expired leases",
            files=("src/vault/rotator.py", "src/vault/lease_store.py"),
        ),
    ]
    model = cp.ContextPredictorModel().fit(commits)
    index_path = tmp_path / "nested" / "ctx_index.json"
    model.save(index_path)

    mode = stat.S_IMODE(index_path.stat().st_mode)
    assert mode == 0o600

    raw_json = index_path.read_text(encoding="utf-8")
    # Privacy invariants: zero secrets, zero raw hex hashes, zero raw commit subjects
    assert secret_token not in raw_json
    assert "supersecretapikey" not in raw_json
    assert raw_hex_secret not in raw_json
    assert "rotate credentials" not in raw_json

    loaded = cp.ContextPredictorModel.load(index_path)
    p1 = model.predict(query="vault lease rotator", recent_files=["src/vault/rotator.py"], k=5)
    p2 = loaded.predict(query="vault lease rotator", recent_files=["src/vault/rotator.py"], k=5)
    assert p1 == p2


def test_empty_repo_and_non_git_graceful_handling(tmp_path: Path) -> None:
    non_git = tmp_path / "not_a_repo"
    non_git.mkdir()
    with pytest.raises(cp.ContextPredictorError):
        cp.extract_git_commits(non_git)

    # CLI returns non-zero exit code gracefully (no unhandled traceback)
    assert cp.main(["eval", "--repo", str(non_git)]) == 2

    # Valid git repo with zero commits
    empty_repo = _init_repo(tmp_path / "empty_repo")
    commits = cp.extract_git_commits(empty_repo)
    assert commits == []
    report = cp.evaluate_chronological(commits)
    assert report.total_commits == 0
    assert report.query_only.evaluated_commits == 0
    assert report.seed_plus_query.evaluated_commits == 0


def test_cli_train_predict_eval_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _init_repo(tmp_path / "cli_repo")
    ts = 1_700_400_000
    for i in range(6):
        _commit_files(
            repo,
            {
                "src/router/dispatch.py": f"v = {i}\n",
                "tests/test_dispatch.py": f"assert {i} == {i}\n",
            },
            f"feat(router): improve dispatch latency {i}",
            timestamp=ts + i * 60,
        )

    index_path = tmp_path / "index.json"
    eval_path = tmp_path / "eval.json"

    assert cp.main(["train", "--repo", str(repo), "--out", str(index_path)]) == 0
    train_out = json.loads(capsys.readouterr().out)
    assert train_out["trained_commits"] == 6
    assert stat.S_IMODE(index_path.stat().st_mode) == 0o600

    assert (
        cp.main(
            [
                "predict",
                "--index",
                str(index_path),
                "--repo",
                str(repo),
                "--query",
                "router dispatch latency",
                "--recent",
                "src/router/dispatch.py",
                "-k",
                "4",
                "--json",
            ]
        )
        == 0
    )
    pred_out = json.loads(capsys.readouterr().out)
    assert pred_out["predictions"][0]["path"] == "tests/test_dispatch.py"

    assert cp.main(["eval", "--repo", str(repo), "--out", str(eval_path), "--json"]) == 0
    eval_out = json.loads(capsys.readouterr().out)
    assert eval_out["total_commits"] == 6
    assert eval_path.exists()
    assert stat.S_IMODE(eval_path.stat().st_mode) == 0o600
