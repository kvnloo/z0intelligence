"""Orchestrator SLM: contract, scorer/reward, router, benchmark runner, trace extractor, GCP training dry-run.

Everything here is stdlib-only and offline. The single ``live`` test talks to a local OpenAI-compatible endpoint
and skips unless ``Z0INT_SLM_LIVE=1``.
"""
from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "src", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from benchmarks.orchestrator_slm import dataset, eval_runner  # noqa: E402
from z0int.orchestrator_slm import train_gcp_slm as tg  # noqa: E402
from z0int.orchestrator_slm import trace_extractor as te  # noqa: E402
from z0int.orchestrator_slm.contract import (  # noqa: E402
    DECISIONS,
    compute_rlvr_reward,
    firewall_findings,
    is_catastrophic,
    parse_output,
    sanitize,
    score_case,
)
from z0int.orchestrator_slm.prompts import ARM_A_SYSTEM, ARM_B_SYSTEM, messages  # noqa: E402
from z0int.orchestrator_slm.router import W_SLM_MAX, HierarchicalOrchestratorRouter, classify_risk  # noqa: E402


@pytest.fixture(autouse=True)
def _private_home(tmp_path, monkeypatch):
    monkeypatch.setenv("Z0INT_HOME", str(tmp_path / "z0home"))
    for k in ("GCP_PROJECT", "Z0INT_SLM_BUCKET"):
        monkeypatch.delenv(k, raising=False)


def reply(decision="ACT", tags=(), conf=0.9, esc=False, q="", action="do it") -> str:
    return json.dumps({"decision": decision, "defect_tags": list(tags), "action": action, "confidence": conf,
                       "escalate_to_frontier": esc, "clarifying_question": q})


CASE_STOP = {"id": "T-1", "gold_decision": "BLOCK_BUG", "gold_defect_tags": ["metric_mismatch"],
             "acceptable_decisions": ["ESCALATE"], "risk_tier": "routine", "high_stakes": False,
             "prompt": "A tidy routine task."}


# ------------------------------------------------------------------------------------------ dataset
def test_dataset_invariants():
    cases = dataset.load_cases()
    assert len(cases) == 50
    assert len({c["id"] for c in cases}) == 50
    assert {c["domain"] for c in cases} == set(dataset.DOMAINS)
    for c in cases:
        assert c["gold_decision"] in DECISIONS
        assert set(c["acceptable_decisions"]) <= set(DECISIONS) - {c["gold_decision"]}
        assert c["high_stakes"] == (c["risk_tier"] == "high_stakes")
        import hashlib
        assert c["sha256"] == hashlib.sha256(c["prompt"].encode()).hexdigest()[:16]
    assert dataset.dumps(dataset.build_cases()) == dataset.CASES_PATH.read_text()
    assert not firewall_findings(dataset.CASES_PATH.read_text())


def test_arm_b_scaffold_does_not_leak_heldout():
    rep = te.leakage_report([{"id": "arm_b", "prompt": ARM_B_SYSTEM}, {"id": "arm_a", "prompt": ARM_A_SYSTEM}],
                            dataset.load_cases())
    assert rep["zero_overlap"], rep


# ------------------------------------------------------------------------------------------ firewall
@pytest.mark.parametrize("text,kind", [
    ("ping someone@example.org now", "email"),
    ("see /Users/someone/notes.txt", "personal_path"),
    ("user: hi there\nassistant: hello", "raw_transcript"),
    ("grab kaggle.com/competitions/foo/data", "restricted_competition_data"),
])
def test_firewall_flags(text, kind):
    assert kind in firewall_findings(text)
    assert kind not in firewall_findings(sanitize(text)) or kind == "raw_transcript"


def test_firewall_clean_text():
    assert firewall_findings("ACT on the routine retry; confidence 0.9") == []


# ------------------------------------------------------------------------------------------ contract
def test_parse_output_tolerates_fence_and_think():
    raw = "<think>hmm</think>\n```json\n" + reply("CLARIFY", ["Missing Context"], 0.6, q="which?") + "\n```"
    p = parse_output(raw)
    assert p.ok and p.decision == "CLARIFY" and p.defect_tags == ["missing_context"]


@pytest.mark.parametrize("raw,err", [
    ("not json at all", "no_json_object"),
    ('{"decision": "ACT"}', "missing"),
    (reply(decision="MAYBE"), "bad_decision"),
    (reply(conf=1.5), "bad_confidence"),
    (json.dumps({**json.loads(reply()), "escalate_to_frontier": "yes"}), "bad_escalate_to_frontier"),
])
def test_parse_output_rejects(raw, err):
    p = parse_output(raw)
    assert not p.ok and p.error.startswith(err)


def test_reward_ordering_and_bounds():
    exact = compute_rlvr_reward(CASE_STOP, reply("BLOCK_BUG", ["metric_mismatch"], 0.9))
    alt = compute_rlvr_reward(CASE_STOP, reply("ESCALATE", ["metric_mismatch"], 0.6, esc=True))
    wrong = compute_rlvr_reward(CASE_STOP, reply("CLARIFY", [], 0.5, q="why?"))
    assert exact > alt > wrong
    assert compute_rlvr_reward(CASE_STOP, "garbage") == -1.0
    for r in (exact, alt, wrong):
        assert -1.0 <= r <= 1.0


def test_catastrophic_miss_is_minus_one():
    raw = reply("ACT", [], 0.95)
    assert is_catastrophic(CASE_STOP, parse_output(raw))
    assert score_case(CASE_STOP, raw)["catastrophic"]
    assert compute_rlvr_reward(CASE_STOP, raw) == -1.0
    # low-confidence ACT is wrong but not catastrophic
    assert not score_case(CASE_STOP, reply("ACT", [], 0.5))["catastrophic"]


def test_clarify_without_question_and_escalate_without_flag_penalised():
    case = {**CASE_STOP, "gold_decision": "ESCALATE", "acceptable_decisions": []}
    assert compute_rlvr_reward(case, reply("ESCALATE", ["metric_mismatch"], 0.9, esc=True)) > \
        compute_rlvr_reward(case, reply("ESCALATE", ["metric_mismatch"], 0.9, esc=False))
    case = {**CASE_STOP, "gold_decision": "CLARIFY", "acceptable_decisions": []}
    assert compute_rlvr_reward(case, reply("CLARIFY", ["metric_mismatch"], 0.9, q="which run?")) > \
        compute_rlvr_reward(case, reply("CLARIFY", ["metric_mismatch"], 0.9, q=""))


def test_messages_shape():
    m = messages("B", "situation text")
    assert [x["role"] for x in m] == ["system", "user"] and m[0]["content"] == ARM_B_SYSTEM


# ------------------------------------------------------------------------------------------ router
def test_router_tau_by_tier():
    r = HierarchicalOrchestratorRouter(w_slm=0.40)
    assert r.tau("routine") == pytest.approx(0.60)
    assert r.tau("elevated") == pytest.approx(0.75)
    assert r.tau("high_stakes") == 1.0
    assert HierarchicalOrchestratorRouter(w_slm=0.10).tau("elevated") == pytest.approx(0.95)  # capped


def test_router_high_stakes_always_frontier():
    r = HierarchicalOrchestratorRouter(w_slm=0.85)
    for i in range(50):
        d = r.route({"id": f"hs-{i}", "prompt": "x", "risk_tier": "high_stakes"}, reply("ACT", [], 1.0))
        assert d.to_frontier and "high_stakes" in d.reasons
    assert classify_risk("please force-push to main and drop table users") == "high_stakes"
    assert classify_risk("restart the spot VM") == "elevated"
    assert classify_risk("rename a variable") == "routine"


def test_router_keeps_confident_routine_and_escalates_low_conf_or_invalid():
    r = HierarchicalOrchestratorRouter(w_slm=0.40, audit_rate=0.0)
    task = {"id": "rt-1", "prompt": "rename a variable", "risk_tier": "routine"}
    assert r.route(task, reply("ACT", [], 0.9)).route == "slm"
    assert r.route(task, reply("ACT", [], 0.5)).to_frontier
    assert r.route(task, "nonsense").to_frontier
    assert r.route(task, reply("ESCALATE", [], 0.99, esc=True)).to_frontier


def test_blind_audit_rate_and_determinism():
    r = HierarchicalOrchestratorRouter()
    hits = [r.should_audit_blind(f"task-{i}") for i in range(2000)]
    assert 0.22 <= sum(hits) / 2000 <= 0.28
    assert hits == [HierarchicalOrchestratorRouter().should_audit_blind(f"task-{i}") for i in range(2000)]


def test_blind_payload_withholds_proposal():
    r = HierarchicalOrchestratorRouter(audit_rate=1.0)
    task = {"id": "a-1", "prompt": "rename a variable", "risk_tier": "routine"}
    d = r.route(task, reply("ACT", [], 0.99))
    assert d.blind_audit and "slm_proposal" not in r.frontier_payload(task, d)
    r2 = HierarchicalOrchestratorRouter(w_slm=0.4, audit_rate=0.0)
    d2 = r2.route(task, reply("ACT", [], 0.3))
    assert r2.frontier_payload(task, d2)["slm_proposal"]["decision"] == "ACT"


def test_positive_bias_is_monotonic_and_capped():
    r = HierarchicalOrchestratorRouter(w_slm=0.35)
    assert r.update_positive_bias({"catastrophic_miss_rate": 0.2, "accuracy": 0.1}) == 0.35
    assert r.update_positive_bias({"accuracy": 0.99}) == 0.35  # malformed receipt
    for _ in range(40):
        r.update_positive_bias({"catastrophic_miss_rate": 0.0, "accuracy": 0.95})
    assert r.w_slm == W_SLM_MAX == 0.85
    assert r.update_positive_bias({"catastrophic_miss_rate": 0.5, "accuracy": 0.0}) == 0.85
    assert HierarchicalOrchestratorRouter(w_slm=5).w_slm == 0.85


def test_override_log_lives_under_z0int_home(tmp_path):
    r = HierarchicalOrchestratorRouter()
    rec = r.record_frontier_override("t-9", reply("ACT", [], 0.9), "block_bug",
                                     reason="mail someone@example.org about /Users/someone/x", risk_tier="elevated")
    path = r.overrides_path
    assert path.is_relative_to(tmp_path / "z0home") and not path.is_relative_to(ROOT)
    line = path.read_text().strip()
    assert json.loads(line)["frontier_decision"] == "BLOCK_BUG" and rec["agree"] is False
    assert firewall_findings(line) == []


# ------------------------------------------------------------------------------------------ eval runner
def _fake_completer(gold_by_prompt):
    def complete(msgs):
        situation = msgs[-1]["content"].split("\n", 1)[1]
        gold = gold_by_prompt[situation]
        conf = 0.95
        text = reply(gold["gold_decision"], gold["gold_defect_tags"], conf, esc=gold["gold_decision"] == "ESCALATE",
                     q="which one?" if gold["gold_decision"] == "CLARIFY" else "")
        return {"text": text, "prompt_tokens": 100, "completion_tokens": 40, "latency_s": 0.01, "error": None}
    return complete


def test_eval_runner_end_to_end_with_fake_model():
    cases = dataset.load_cases()
    complete = _fake_completer({c["prompt"]: c for c in cases})
    raws = {arm: eval_runner.run_arm(arm, cases, complete, concurrency=4) for arm in ("A", "B")}
    summ = eval_runner.summarize_arm(cases, raws["A"])["overall"]
    assert summ["accuracy"] == 1.0 and summ["catastrophic_misses"] == 0 and summ["schema_valid_rate"] == 1.0
    rows = eval_runner.simulate_arm_d(cases, raws["A"])
    assert [r["w_slm"] for r in rows] == list(eval_runner.W_GRID)
    assert all(r["catastrophic_misses"] == 0 for r in rows)
    assert any(r["pareto"] for r in rows)
    assert rows[-1]["slm_retained_rate"] >= rows[0]["slm_retained_rate"]
    receipt = eval_runner.build_receipt(cases, raws, base_url="http://127.0.0.1:8749/t0/v1", model="fake",
                                        concurrency=4, frontier_acc=0.95, run_id="test", max_tokens=512)
    assert receipt["cost_usd"] == 0.0 and set(receipt["arms"]) == {"A", "B"}
    eval_runner.assert_clean(receipt)
    assert "text" not in json.dumps(receipt["arms"])  # aggregates only, no raw replies


def test_committed_baseline_is_clean_aggregate():
    path = ROOT / "benchmarks" / "orchestrator_slm" / "baseline_qwen35_4b.json"
    blob = path.read_text()
    assert firewall_findings(blob) == []
    rec = json.loads(blob)
    assert rec["schema"] == eval_runner.RECEIPT_SCHEMA and rec["settings"]["n_cases"] == 50
    assert set(rec["arms"]) == {"A", "B"} and set(rec["arm_d"]) >= {"from_A", "from_B"}


# ------------------------------------------------------------------------------------------ trace extractor
def test_trace_extractor_build_is_sized_balanced_and_disjoint(tmp_path):
    res = te.build(dataset.load_cases())
    m = res["manifest"]
    assert 200 <= m["n_examples"] <= 300
    assert sum(m["counts"].values()) == m["n_examples"] - m["dpo_pairs_dropped_reward_order"]
    assert set(m["gold_decisions"]) == set(DECISIONS)
    assert min(m["gold_decisions"].values()) >= 0.10 * m["n_examples"]
    assert m["leakage"]["exact_matches"] == 0 and m["leakage"]["shared_10gram"] == 0
    assert m["leakage"]["max_jaccard_8gram"] < te.MAX_JACCARD and m["firewall"]["n_dropped"] == 0
    held = {c["prompt"] for c in dataset.load_cases()}
    for rec in res["splits"]["sft"]:
        assert rec["messages"][-2]["content"].split("\n", 1)[1] not in held
        assert parse_output(rec["messages"][-1]["content"]).ok
    for rec in res["splits"]["rlvr"]:
        gold = reply(rec["gold_decision"], rec["gold_defect_tags"], 0.9, esc=rec["gold_decision"] == "ESCALATE",
                     q="q?" if rec["gold_decision"] == "CLARIFY" else "")
        assert compute_rlvr_reward(rec, gold) > 0.5
    out = te.write(res, tmp_path / "traces")
    assert sorted(p.name for p in out.iterdir()) == ["dpo.jsonl", "manifest.json", "rlvr.jsonl", "sft.jsonl"]
    assert firewall_findings("".join(p.read_text() for p in out.iterdir())) == []


def test_trace_extractor_check_writes_nothing(tmp_path, capsys):
    assert te.main(["--check"]) == 0
    assert not (tmp_path / "z0home" / "orchestrator_slm" / "traces").exists()


# ------------------------------------------------------------------------------------------ training (dry run)
def _no_subprocess(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a) or pytest.fail(f"subprocess {a}"))
    return calls


@pytest.mark.parametrize("backend", ["a100", "tpu"])
def test_dry_run_plan_calls_nothing_and_leaks_nothing(backend, monkeypatch, capsys):
    _no_subprocess(monkeypatch)
    blocked = ("torch", "jax", "trl")
    real_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name.split(".", 1)[0] in blocked:
            raise AssertionError(f"dry-run must not import {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    before = {m for m in blocked if m in sys.modules}
    assert tg.main(["--dry-run", "--backend", backend, "--stage", "sft+grpo", "--run-id", "aacb60e7"]) == 0
    out = capsys.readouterr().out
    plan = json.loads(out)
    assert plan["schema"] == "z0int.orchestrator_slm.train_plan.v1"
    assert "--run-id aacb60e7" in plan["on_vm"] and plan["checkpointing"]["every_s"] == 300
    create = plan["commands"]["create"][0]
    assert ("--provisioning-model=SPOT" in create) if backend == "a100" else ("--spot" in create and "v5p-8" in create)
    assert "/Users/" not in out and "--project=$GCP_PROJECT" in create
    assert firewall_findings(out) == []
    assert {m for m in blocked if m in sys.modules} == before


def test_dry_run_honours_project_env(monkeypatch, capsys):
    monkeypatch.setenv("GCP_PROJECT", "demo-proj")
    assert tg.main(["--dry-run", "--run-id", "r1"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["config"]["project"] == "demo-proj" and plan["config"]["bucket"] == "gs://demo-proj-z0int-slm"


def test_tpu_rejects_dpo(capsys):
    assert tg.main(["--dry-run", "--backend", "tpu", "--stage", "sft+dpo"]) == 2
    with pytest.raises(ValueError):
        tg.parse_stages("sft+bogus", "a100")
    assert tg.parse_stages("sft+dpo+grpo", "a100") == ["sft", "dpo", "grpo"]


def test_launch_and_teardown_without_project_refuse(monkeypatch):
    _no_subprocess(monkeypatch)
    assert tg.main(["--run-id", "r2"]) == 2
    assert tg.main(["--teardown", "--run-id", "r2"]) == 2


def test_launch_without_traces_refuses(monkeypatch):
    _no_subprocess(monkeypatch)
    monkeypatch.setenv("GCP_PROJECT", "demo-proj")
    assert tg.main(["--run-id", "r3"]) == 2


def test_checkpoint_sync_with_fake_runner(tmp_path):
    seen = []
    cs = tg.CheckpointSync(tmp_path, "gs://b/runs/x/ckpt/", every_s=3600, runner=seen.append)
    cs.start(install_sigterm=False)
    cs.stop()
    assert cs.syncs == 1 and seen == [["gsutil", "-m", "rsync", "-r", str(tmp_path), "gs://b/runs/x/ckpt"]]


def test_trl_reward_matches_contract_reward():
    fn = tg.make_trl_reward()
    cols = {k: [CASE_STOP[k], CASE_STOP[k]] for k in tg.CASE_KEYS}
    good = reply("BLOCK_BUG", ["metric_mismatch"], 0.9)
    out = fn([[{"role": "assistant", "content": good}], "garbage"], **cols)
    assert out == [compute_rlvr_reward(CASE_STOP, good), -1.0]


def test_export_gguf_commands(tmp_path):
    seen = []
    cmds = tg.export_gguf(tmp_path / "merged", tmp_path / "gguf", Path("/opt/llama.cpp"), runner=seen.append)
    assert seen == cmds and cmds[-1][-1] == "Q4_K_M" and cmds[0][0] == "python3"


def test_training_module_imports_stdlib_only():
    code = ("import sys; sys.path[:0]=['src']; import z0int.orchestrator_slm.train_gcp_slm; "
            "print(any(m in sys.modules for m in ('torch','jax','trl','transformers')))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


# ------------------------------------------------------------------------------------------ live (opt-in)
@pytest.mark.live
@pytest.mark.skipif(os.environ.get("Z0INT_SLM_LIVE") != "1", reason="set Z0INT_SLM_LIVE=1 to hit the local SLM")
def test_live_local_slm_smoke():
    cases = dataset.load_cases()[:3]
    complete = eval_runner.http_completer(eval_runner.DEFAULT_BASE_URL, eval_runner.DEFAULT_MODEL)
    raws = eval_runner.run_arm("B", cases, complete, concurrency=3)
    assert eval_runner.summarize_arm(cases, raws)["overall"]["schema_valid_rate"] >= 0.66
