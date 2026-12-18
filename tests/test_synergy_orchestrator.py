"""Tests for z0int.synergy_orchestrator. Runs under both `python3 -m unittest discover -s tests` and pytest.

No test makes a network call or spends money: models are ScriptedClient fakes, the only live
client is checked for refusal, and the spend card is rendered, never sent.
"""
from __future__ import annotations

import contextlib
import io
import json
import math
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from z0int.synergy_orchestrator import _deps, cli  # noqa: E402
from z0int.synergy_orchestrator.inventory import (  # noqa: E402
    DomainExclusion, InventoryError, L1ACacheGuard, ModelInventory,
)
from z0int.synergy_orchestrator.oracles import verify  # noqa: E402
from z0int.synergy_orchestrator.patterns import (  # noqa: E402
    BottomUpP1Cascade, FrontierSolo, HttpOpenAIClient, PlanError, RepoFixture, RepoLocalizeAndRace,
    RunContext, ScriptedClient, SpendRefused, SynergyRouter, Tier0Spec2Exec, TopDownFrontierOffload,
    MassiveContextVerify, build_fault_packet, parse_plan, resolve_endpoint,
)
from z0int.synergy_orchestrator.schema import (  # noqa: E402
    LedgerError, OrchestrationStep, SchemaError, SynergyLedger, SynergyRun, SynergyTask, build_run,
    load_runs_jsonl, sha256_text,
)
from z0int.synergy_orchestrator.spend_card import (  # noqa: E402
    NativeCommandBuilder, SpendApprovalCard, SpendCardError, parse_callback,
)

# Optional real hardbench receipts (not committed); point these env vars at grades files to run the
# receipt-bound test. Offline synthetic fixtures below cover the same ingest logic in CI.
GRADES0 = Path(os.environ.get("Z0INT_HARDBENCH_GRADES0") or "/nonexistent/grades0.json")
GRADES1 = Path(os.environ.get("Z0INT_HARDBENCH_GRADES1") or "/nonexistent/grades1.json")
HARDBENCH_TPU_USD = 0.3348  # measured cost of that run (spend.jsonl, voltron-hb-tpu01)

try:
    _deps.octave()
    HAVE_OCTAVE = True
except _deps.DependencyUnavailable:
    HAVE_OCTAVE = False


def task(tid="t1", domain="math_competition", oracle="exact", ref="42", prompt="What is 6*7?",
         difficulty="medium", bench="synthetic"):
    return SynergyTask(tid, bench, domain, difficulty, oracle, prompt, reference=ref)


def ctx(script, guard=None):
    client = ScriptedClient(script)
    return RunContext(ModelInventory(), client, guard), client


def step(i, role, model, tier, usd, in_tok=0, out_tok=0, ok=None, direction="solo"):
    return OrchestrationStep(i, role, model, tier, direction, in_tok, out_tok, 1.0, usd, ok, sha256_text(f"{i}{model}"))


def capture(argv):
    buf, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, buf.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------------------------
# schema + ledger
# ---------------------------------------------------------------------------------------------

class SchemaLedgerTests(unittest.TestCase):
    def _run(self, rid="r1", pid="FrontierSolo[solver=claude-opus-5-5]"):
        t = task()
        return build_run(run_id=rid, policy_id=pid, task=t, final_answer="42", verified_pass=True,
                         steps=[step(0, "solo", "claude-opus-5-5", 3, 0.01, 100, 50)])

    def test_run_totals_derived_and_validated(self):
        r = self._run()
        self.assertEqual(r.frontier_tokens, 150)
        self.assertEqual(r.slm_tokens, 0)
        self.assertEqual(r.cell, ("math_competition", "medium", "exact"))
        bad = r.to_dict()
        bad["total_usd"] = 99.0
        with self.assertRaises(SchemaError):
            SynergyRun.from_dict(bad)
        with self.assertRaises(SchemaError):
            OrchestrationStep(0, "dance", "m", 1, "solo", 0, 0, 0.0, 0.0, None, "x")
        with self.assertRaises(SchemaError):
            SynergyTask("t", "b", "d", "impossible", "exact", "p")

    def test_frozen(self):
        r = self._run()
        with self.assertRaises(Exception):
            r.total_usd = 0.0  # type: ignore[misc]

    def test_ledger_append_only_and_jsonl_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            led = SynergyLedger(os.path.join(td, "l.sqlite"))
            r = self._run()
            led.append(r)
            with self.assertRaises(LedgerError):
                led.append(r)  # duplicate id
            with self.assertRaises(sqlite3.DatabaseError):
                led._c().execute("UPDATE runs SET total_usd=0")
            with self.assertRaises(sqlite3.DatabaseError):
                led._c().execute("DELETE FROM steps")
            mode = led._c().execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
            self.assertEqual(led.count(), 1)
            self.assertEqual(led.stats()["policies"]["FrontierSolo[solver=claude-opus-5-5]"]["verified"], 1)
            out = os.path.join(td, "runs.jsonl")
            self.assertEqual(led.export_jsonl(out), 1)
            back = load_runs_jsonl(out)
            self.assertEqual(back[0], r)
            row = json.loads(Path(out).read_text().splitlines()[0])
            self.assertIsInstance(row["steps"], list)  # flat run + nested list: Parquet-compatible
            led.close()


# ---------------------------------------------------------------------------------------------
# inventory, exclusions, specialists
# ---------------------------------------------------------------------------------------------

class InventoryTests(unittest.TestCase):
    def test_required_models_present(self):
        inv = ModelInventory()
        for m in ("voltron-1.3-armc-q4", "qwen3.5-4b-local", "zaya1.5-8b-diffusion", "qwen3.8-27b",
                  "gpt-6.3-astra", "claude-opus-5-5", "gemini-4-neon", "exact-solver"):
            self.assertIn(m, inv)
        self.assertIn(":11531", inv.get("voltron-1.3-armc-q4").backend_url)
        self.assertIn(":11530", inv.get("qwen3.5-4b-local").backend_url)
        self.assertTrue(inv.get("gpt-6.3-astra").pricing_is_estimate)

    def test_voltron_refused_solo_phd_physics(self):
        inv = ModelInventory()
        with self.assertRaises(DomainExclusion):
            inv.check_route("voltron-1.3-armc-q4", "phd_physics", solo=True)
        inv.check_route("voltron-1.3-armc-q4", "phd_physics", solo=False)  # offload under a planner is ok
        inv.check_route("voltron-1.3-armc-q4", "math_competition", solo=True)
        with self.assertRaises(DomainExclusion):
            BottomUpP1Cascade(proposer="voltron-1.3-armc-q4", escalate="claude-opus-5-5").preflight(
                task(domain="phd_physics"), inv)

    def test_specialist_hot_plug(self):
        with tempfile.TemporaryDirectory() as td:
            cat = Path(td) / "c.json"
            good = {"model_id": "hf-chem-3b", "tier": 2, "backend_url": "hf://org/chem-3b",
                    "strong_domains": ["phd_chemistry"]}
            cat.write_text(json.dumps({"specialists": [good]}))
            inv = ModelInventory.load(cat)
            self.assertEqual([p.model_id for p in inv.specialists_for("phd_chemistry")], ["hf-chem-3b"])
            # hot reload replaces in place
            good2 = dict(good, tok_s=99.0)
            cat.write_text(json.dumps({"specialists": [good2]}))
            inv.load_specialists(cat)
            self.assertEqual(inv.get("hf-chem-3b").tok_s, 99.0)
            for bad in ({**good, "model_id": "x", "tier": 3},
                        {**good, "model_id": "y", "backend_url": "https://api.example.com"},
                        {**good, "model_id": "claude-opus-5-5"}):
                cat.write_text(json.dumps({"specialists": [dict(good, model_id="z-ok"), bad]}))
                with self.assertRaises(InventoryError):
                    inv.load_specialists(cat)
                self.assertNotIn("z-ok", inv)  # all-or-nothing
            self.assertEqual(ModelInventory.load().get("voltron-1.3-armc-q4").tier, 1)  # shipped catalog loads


# ---------------------------------------------------------------------------------------------
# L1-A guard (zero-consensus)
# ---------------------------------------------------------------------------------------------

class L1AGuardTests(unittest.TestCase):
    def _guards(self, td):
        out = [L1ACacheGuard(use_engram=False)]
        g = L1ACacheGuard(os.path.join(td, "cache.db"))
        if g.backend == "engram":
            out.append(g)
        return out

    def test_refuses_everything_but_mechanical_pass(self):
        with tempfile.TemporaryDirectory() as td:
            for g in self._guards(td):
                t = task()
                cases = [
                    (dict(verified_ok=True, evidence="consensus"), "zero-consensus"),
                    (dict(verified_ok=None, evidence="consensus"), "zero-consensus"),
                    (dict(verified_ok=False, evidence="mechanical"), "did not pass"),
                    (dict(verified_ok=True, evidence="mechanical", temperature=0.7), "non-deterministic"),
                ]
                for kw, why in cases:
                    d = g.admit(t, "voltron-1.3-armc-q4", "42", **kw)
                    self.assertFalse(d.admitted)
                    self.assertIn(why, d.reason)
                judge = task(oracle="llm_judge", ref=None)
                self.assertFalse(g.admit(judge, "m", "x", verified_ok=True, evidence="mechanical").admitted)
                self.assertIsNone(g.lookup(t, "voltron-1.3-armc-q4"))
                self.assertTrue(g.admit(t, "voltron-1.3-armc-q4", "42", verified_ok=True,
                                        evidence="mechanical").admitted)
                self.assertEqual(g.lookup(t, "voltron-1.3-armc-q4"), "42")
                self.assertEqual(len(g.refusals), 5)
                g.close()

    def test_engram_backend_used_when_available(self):
        try:
            _deps.engram_cache()
        except _deps.DependencyUnavailable:
            self.skipTest("engram not importable")
        with tempfile.TemporaryDirectory() as td:
            with L1ACacheGuard(os.path.join(td, "c.db")) as g:
                self.assertEqual(g.backend, "engram")

    def test_unanimous_wrong_vote_is_not_cached(self):
        guard = L1ACacheGuard(use_engram=False)
        c, client = ctx({"voltron-1.3-armc-q4": "ANSWER: 41", "claude-opus-5-5": "ANSWER: 40"}, guard)
        res = BottomUpP1Cascade(proposer="voltron-1.3-armc-q4", escalate="claude-opus-5-5").run(task(), c)
        self.assertTrue(res.diagnostics["vote_failed_oracle"])  # 8/8 consensus, but the oracle says no
        self.assertTrue(res.diagnostics["escalated"])
        self.assertFalse(res.run.verified_pass)
        self.assertIsNone(guard.lookup(task(), "claude-opus-5-5"))
        self.assertIn("did not pass", res.diagnostics["cache"])

    def test_consensus_on_non_mechanical_task_is_not_cached(self):
        guard = L1ACacheGuard(use_engram=False)
        t = task(oracle="llm_judge", ref=None)
        c, client = ctx({"voltron-1.3-armc-q4": "ANSWER: blue", "claude-opus-5-5": "ANSWER: x"}, guard)
        res = BottomUpP1Cascade(proposer="voltron-1.3-armc-q4", escalate="claude-opus-5-5").run(t, c)
        self.assertEqual(res.run.final_answer, "blue")
        self.assertFalse(res.diagnostics["escalated"])
        self.assertFalse(res.run.verified_pass)
        self.assertIn("not mechanical", res.diagnostics["cache"])
        self.assertIsNone(guard.lookup(t, "voltron-1.3-armc-q4"))


# ---------------------------------------------------------------------------------------------
# the four patterns
# ---------------------------------------------------------------------------------------------

class Tier0Spec2ExecTests(unittest.TestCase):
    def test_spec_to_exact_solver(self):
        guard = L1ACacheGuard(use_engram=False)
        t = task(oracle="numeric", ref="5050", prompt="Sum the integers 1..100.")
        c, client = ctx({"voltron-1.3-armc-q4": "```python\nprint(sum(range(101)))\n```"}, guard)
        res = Tier0Spec2Exec(spec="voltron-1.3-armc-q4").run(t, c)
        self.assertEqual(res.run.final_answer, "5050")
        self.assertTrue(res.run.verified_pass)
        self.assertEqual([s.tier for s in res.run.steps], [1, 0])
        self.assertEqual(res.run.frontier_tokens, 0)
        self.assertEqual(res.run.total_usd, 0.0)
        self.assertEqual(guard.lookup(t, "exact-solver"), "5050")

    def test_crashing_spec_fails_closed(self):
        c, _ = ctx({"voltron-1.3-armc-q4": "```python\nraise SystemExit(1)\n```"})
        res = Tier0Spec2Exec(spec="voltron-1.3-armc-q4").run(task(oracle="numeric", ref="1"), c)
        self.assertFalse(res.run.verified_pass)
        self.assertIn("exec_error", res.diagnostics)


class BottomUpCascadeTests(unittest.TestCase):
    def test_accepts_clear_verified_vote_without_frontier(self):
        guard = L1ACacheGuard(use_engram=False)
        votes = ["ANSWER: 42"] * 7 + ["no idea"]
        c, client = ctx({"voltron-1.3-armc-q4": votes, "claude-opus-5-5": "ANSWER: 42"}, guard)
        res = BottomUpP1Cascade(proposer="voltron-1.3-armc-q4", escalate="claude-opus-5-5").run(task(), c)
        d = res.diagnostics
        self.assertEqual((d["B"], d["closed_frac"], d["vote_margin"], d["escalated"]), (8, 7 / 8, 7 / 8, False))
        self.assertTrue(res.run.verified_pass)
        self.assertEqual(client.calls_to("claude-opus-5-5"), 0)
        self.assertEqual(client.calls[0][3], 8)
        self.assertEqual(guard.lookup(task(), "voltron-1.3-armc-q4"), "42")  # mechanical oracle, not the vote

    def test_split_vote_escalates_to_tier3(self):
        votes = ["ANSWER: 41", "ANSWER: 42"] * 4
        c, client = ctx({"voltron-1.3-armc-q4": votes, "claude-opus-5-5": "ANSWER: 42"})
        res = BottomUpP1Cascade(proposer="voltron-1.3-armc-q4", escalate="claude-opus-5-5").run(task(), c)
        self.assertTrue(res.diagnostics["escalated"])
        self.assertEqual(res.diagnostics["vote_margin"], 0.0)
        self.assertEqual(res.run.steps[-1].role, "residual")
        self.assertEqual(res.run.steps[-1].tier, 3)
        self.assertTrue(res.run.verified_pass)
        self.assertGreater(res.run.frontier_tokens, 0)

    def test_low_closed_fraction_escalates(self):
        votes = ["ANSWER: 42"] * 5 + ["..."] * 3
        c, client = ctx({"voltron-1.3-armc-q4": votes, "claude-opus-5-5": "ANSWER: 42"})
        res = BottomUpP1Cascade(proposer="voltron-1.3-armc-q4", escalate="claude-opus-5-5").run(task(), c)
        self.assertTrue(res.diagnostics["escalated"])
        with self.assertRaises(ValueError):
            BottomUpP1Cascade(B=1, proposer="a", escalate="b")


PLAN = ("n1 EXTRACT: the mass in kg\n"
        "n2 CHECK(n1): float(r['n1']) > 0\n"
        "n3 FALSIFY(n1): float(r['n1']) > 1000\n"
        "n4 ANSWER(n2,n3): kinetic energy")


class TopDownOffloadTests(unittest.TestCase):
    def _task(self):
        return task(tid="phys1", domain="phd_physics", oracle="numeric", ref="18",
                    prompt="A 4 kg mass moves at 3 m/s. Kinetic energy in J?")

    def test_plan_offload_check_finalize(self):
        c, client = ctx({"claude-opus-5-5": lambda p, i: PLAN if p.startswith("PLAN") else "ANSWER: 18",
                         "voltron-1.3-armc-q4": "ANSWER: 4"})
        res = TopDownFrontierOffload(planner="claude-opus-5-5", offload="voltron-1.3-armc-q4",
                                     finalizer="claude-opus-5-5").run(self._task(), c)
        self.assertTrue(res.run.verified_pass)
        self.assertEqual(res.diagnostics["nodes"], 4)
        self.assertEqual(res.diagnostics["failed_checks"], [])
        roles = [s.role for s in res.run.steps]
        self.assertEqual(roles, ["plan", "offload", "verify", "verify", "finalize"])
        self.assertLessEqual(res.diagnostics["plan_out_tok"], 400)
        self.assertLessEqual(res.diagnostics["final_out_tok"], 250)
        caps = [c_[2] for c_ in client.calls if c_[0] == "claude-opus-5-5"]
        self.assertEqual(caps, [400, 250])

    def test_plan_over_cap_fails_closed(self):
        c, client = ctx({"claude-opus-5-5": PLAN + "\n" + "x" * 4000, "voltron-1.3-armc-q4": "ANSWER: 4"})
        res = TopDownFrontierOffload(planner="claude-opus-5-5", offload="voltron-1.3-armc-q4",
                                     finalizer="claude-opus-5-5").run(self._task(), c)
        self.assertIn("400-token cap", res.diagnostics["error"])
        self.assertEqual(client.calls_to("claude-opus-5-5"), 1)  # finalizer never called
        self.assertEqual(client.calls_to("voltron-1.3-armc-q4"), 0)
        self.assertFalse(res.run.verified_pass)

    def test_finalize_over_cap_fails_closed(self):
        c, _ = ctx({"claude-opus-5-5": lambda p, i: PLAN if p.startswith("PLAN") else "y" * 2000,
                    "voltron-1.3-armc-q4": "ANSWER: 4"})
        res = TopDownFrontierOffload(planner="claude-opus-5-5", offload="voltron-1.3-armc-q4",
                                     finalizer="claude-opus-5-5").run(self._task(), c)
        self.assertIn("250-token cap", res.diagnostics["error"])

    def test_failed_check_is_reported(self):
        c, _ = ctx({"claude-opus-5-5": lambda p, i: PLAN if p.startswith("PLAN") else "ANSWER: 18",
                    "voltron-1.3-armc-q4": "ANSWER: -4"})
        res = TopDownFrontierOffload(planner="claude-opus-5-5", offload="voltron-1.3-armc-q4",
                                     finalizer="claude-opus-5-5").run(self._task(), c)
        self.assertEqual(res.diagnostics["failed_checks"], ["n2"])

    def test_parse_plan_rejects_bad_dags(self):
        for bad in ("", "a CHECK(b): 1", "a CHECK(b): 1\nb CHECK(a): 1", "a CHECK: 1\na CHECK: 2"):
            with self.assertRaises(PlanError):
                parse_plan(bad)
        order = [n.node_id for n in parse_plan("b CHECK(a): 1\na EXTRACT: x")]
        self.assertEqual(order, ["a", "b"])


FIX = RepoFixture(
    files={"mathx.py": "def absval(x):\n    if x < 0:\n        return x\n    return x\n"},
    entry="mathx:absval",
    prop_src="def prop(f, x):\n    return f(x) == abs(x)",
    gen_src="def gen(rng):\n    return rng.randint(-100, 100)",
    fuzz_n=60,
)
GOOD = "<<<<<<< SEARCH mathx.py\n    if x < 0:\n        return x\n=======\n    if x < 0:\n        return -x\n>>>>>>> REPLACE"
BAD = "<<<<<<< SEARCH mathx.py\n    if x < 0:\n        return x\n=======\n    if x < 0:\n        return x + 1\n>>>>>>> REPLACE"
LOC = "FAULT: mathx.py:3: return x\nFAULT: mathx.py:1: def wrong():\nREPRO: -5"


def _localizer(patch):
    return lambda p, i: LOC if "Cite faulty lines" in p else patch


class RepoLocalizeAndRaceTests(unittest.TestCase):
    def _task(self):
        return task(tid="repo1", domain="repo_fix", oracle="unit_test", ref=None, prompt="absval is wrong")

    def test_fault_packet_is_line_verified_and_capped(self):
        pkt, rejected = build_fault_packet(FIX, LOC)
        self.assertEqual([c[:2] for c in pkt.citations], [("mathx.py", 3)])
        self.assertEqual(rejected, ["mathx.py:1"])
        self.assertEqual(pkt.reproducer, "-5")
        big = "\n".join(f"FAULT: mathx.py:3: return x" for _ in range(500))
        pkt2, _ = build_fault_packet(FIX, big)
        self.assertLessEqual(len(pkt2.text), 4000)

    def test_tier2_race_wins_without_frontier(self):
        guard = L1ACacheGuard(use_engram=False)
        c, client = ctx({"qwen3.8-27b": _localizer(GOOD), "zaya1.5-8b-diffusion": BAD,
                         "claude-opus-5-5": GOOD}, guard)
        pat = RepoLocalizeAndRace(localizer="qwen3.8-27b", racers=["zaya1.5-8b-diffusion", "qwen3.8-27b"],
                                  residual="claude-opus-5-5")
        res = pat.run(self._task(), c, fixture=FIX)
        d = res.diagnostics
        self.assertTrue(d["reproduced"])
        self.assertEqual(d["winner"], "qwen3.8-27b")
        self.assertFalse(d["residual"])
        self.assertTrue(res.run.verified_pass)
        self.assertIn("COUNTEREXAMPLE", d["race"][0])
        self.assertEqual(client.calls_to("claude-opus-5-5"), 0)
        self.assertEqual(res.run.frontier_tokens, 0)
        self.assertIn("-        return x\n+        return -x", res.run.final_answer)
        self.assertIn("mechanically verified", d["cache"])

    def test_residual_goes_to_tier3_only_after_race_fails(self):
        c, client = ctx({"qwen3.8-27b": _localizer(BAD), "zaya1.5-8b-diffusion": "no patch",
                         "claude-opus-5-5": GOOD})
        pat = RepoLocalizeAndRace(localizer="qwen3.8-27b", racers=["zaya1.5-8b-diffusion", "qwen3.8-27b"],
                                  residual="claude-opus-5-5")
        res = pat.run(self._task(), c, fixture=FIX)
        self.assertTrue(res.diagnostics["residual"])
        self.assertEqual(res.diagnostics["winner"], "claude-opus-5-5")
        self.assertTrue(res.run.verified_pass)
        self.assertEqual(client.calls_to("claude-opus-5-5"), 1)
        self.assertIn("Tier-2 attempts failed", [c_ for c_ in client.calls if c_[0] == "claude-opus-5-5"][0][1])

    def test_everything_fails_closed(self):
        c, _ = ctx({"qwen3.8-27b": _localizer(BAD), "zaya1.5-8b-diffusion": BAD, "claude-opus-5-5": BAD})
        res = RepoLocalizeAndRace(localizer="qwen3.8-27b", racers=["zaya1.5-8b-diffusion"],
                                  residual="claude-opus-5-5").run(self._task(), c, fixture=FIX)
        self.assertFalse(res.run.verified_pass)
        self.assertIsNone(res.diagnostics["winner"])


# ---------------------------------------------------------------------------------------------
# routing + $0 guarantees
# ---------------------------------------------------------------------------------------------

class RouterTests(unittest.TestCase):
    def test_voltron_solo_phd_physics_rerouted_to_top_down(self):
        t = task(tid="phys1", domain="phd_physics", oracle="numeric", ref="18", prompt="KE of 4 kg at 3 m/s?")
        c, client = ctx({"claude-opus-5-5": lambda p, i: PLAN if p.startswith("PLAN") else "ANSWER: 18",
                         "voltron-1.3-armc-q4": "ANSWER: 4"})
        router = SynergyRouter(c)
        for name, assign in (("BottomUpP1Cascade", {"proposer": "voltron-1.3-armc-q4", "escalate": "claude-opus-5-5"}),
                             ("Tier0Spec2Exec", {"spec": "voltron-1.3-armc-q4"})):
            res = router.run(t, name, assign)
            self.assertEqual(res.diagnostics["rerouted_from"], name)
            self.assertIn("hard-excluded", res.diagnostics["exclusion"])
            self.assertEqual(res.diagnostics["pattern"], "TopDownFrontierOffload")
            self.assertTrue(res.run.policy_id.startswith("TopDownFrontierOffload["))
            self.assertTrue(res.run.verified_pass)
            self.assertNotIn("solo", [s.role for s in res.run.steps if s.model_id == "voltron-1.3-armc-q4"])
        for model, prompt, _, n in client.calls:
            if model == "voltron-1.3-armc-q4":
                self.assertIn("SUBTASK", prompt)  # only offloaded nodes, never the whole question
                self.assertEqual(n, 1)

    def test_router_passes_through_allowed_routes(self):
        c, _ = ctx({"voltron-1.3-armc-q4": ["ANSWER: 42"] * 8, "claude-opus-5-5": "ANSWER: 42"})
        res = SynergyRouter(c).run(task(), "BottomUpP1Cascade",
                                   {"proposer": "voltron-1.3-armc-q4", "escalate": "claude-opus-5-5"})
        self.assertNotIn("rerouted_from", res.diagnostics)

    def test_live_client_refuses_remote_backends(self):
        cl = HttpOpenAIClient(ModelInventory())
        for m in ("claude-opus-5-5", "gpt-6.3-astra", "gemini-4-neon", "qwen3.8-27b"):
            with self.assertRaises(SpendRefused):
                cl.complete(m, "hi", max_tokens=1)
        self.assertTrue(cl.endpoint("voltron-1.3-armc-q4").startswith("http://127.0.0.1:11531/"))

    def test_frontier_solo_and_oracles(self):
        c, _ = ctx({"claude-opus-5-5": "work...\nANSWER: 42"})
        res = FrontierSolo(solver="claude-opus-5-5").run(task(), c)
        self.assertTrue(res.run.verified_pass)
        self.assertAlmostEqual(res.run.total_usd, res.run.steps[0].usd_cost)
        self.assertTrue(verify(task(oracle="sympy", ref="1/2"), "0.5"))
        self.assertIsNone(verify(task(oracle="consensus"), "42"))
        self.assertTrue(verify(task(oracle="python_exec", ref="assert f(2) == 4"), "def f(x):\n    return x*x"))
        self.assertFalse(verify(task(oracle="unit_test", ref="assert f(2) == 5"), "def f(x):\n    return x*x"))


# ---------------------------------------------------------------------------------------------
# Octave-X policy optimizer
# ---------------------------------------------------------------------------------------------

def synth_runs(pid, cell, n, n_correct, usd_each, *, frontier_tok=0, model="claude-opus-5-5", tier=3,
               start=0, prefix="s"):
    dom, diff, orc = cell
    out = []
    for i in range(start, start + n):
        ok = (i - start) < n_correct
        t = SynergyTask(f"{prefix}{i}", "synth", dom, diff, orc, "p", reference="1")
        st = OrchestrationStep(0, "solo", model, tier, "solo", frontier_tok if tier == 3 else 0,
                               0, 1.0, usd_each, ok, sha256_text(f"{pid}{i}"))
        out.append(build_run(run_id=sha256_text(f"{pid}|{i}")[:24], policy_id=pid, task=t,
                             final_answer="1" if ok else "0", verified_pass=ok, steps=[st]))
    return out


BASE = "FrontierSolo[solver=claude-opus-5-5]"
TD = "TopDownFrontierOffload[finalizer=claude-opus-5-5;offload=voltron-1.3-armc-q4;planner=claude-opus-5-5]"
BU = "BottomUpP1Cascade[escalate=claude-opus-5-5;proposer=voltron-1.3-armc-q4]"
CELL = ("math_competition", "hard", "exact")


@unittest.skipUnless(HAVE_OCTAVE, "Octave-X not importable")
class OptimizerTests(unittest.TestCase):
    def _opt(self, **kw):
        from z0int.synergy_orchestrator.optimizer import PolicyOptimizer
        return PolicyOptimizer(n_boot=300, **kw)

    def test_cheaper_non_inferior_candidate_is_kept(self):
        opt = self._opt()
        opt.ingest(synth_runs(BASE, CELL, 40, 30, 0.02, frontier_tok=3000))
        opt.ingest(synth_runs(TD, CELL, 40, 30, 0.005, frontier_tok=650))
        opt.ingest(synth_runs(BU, CELL, 40, 12, 0.001, frontier_tok=100))  # cheap but much worse
        cp = opt.fit()[CELL]
        self.assertEqual(cp.verdict, "KEEP")
        self.assertEqual(cp.policy_id, TD)
        self.assertEqual(cp.pattern, "TopDownFrontierOffload")
        self.assertAlmostEqual(cp.verified_accuracy, 0.75)
        self.assertAlmostEqual(cp.usd_per_solved, 0.005 * 40 / 30)
        self.assertEqual(cp.frontier_tokens_saved, 40 * (3000 - 650))
        bu = next(c for c in cp.candidates if c["policy_id"] == BU)
        self.assertNotEqual(bu["verdict"], "KEEP")
        self.assertTrue(cp.headroom["digest"])

    def test_accuracy_win_carries_e_value(self):
        opt = self._opt()
        opt.ingest(synth_runs(BASE, CELL, 60, 20, 0.02, frontier_tok=3000))
        opt.ingest(synth_runs(TD, CELL, 60, 55, 0.02, frontier_tok=3000))
        cp = opt.fit()[CELL]
        self.assertEqual(cp.verdict, "KEEP")
        self.assertGreaterEqual(cp.e_value, 1 / 0.05)  # Ville: e >= 1/alpha certifies at level alpha

    def test_fail_closed_to_baseline_and_unassigned(self):
        opt = self._opt()
        opt.ingest(synth_runs(BASE, CELL, 40, 30, 0.02, frontier_tok=3000))
        opt.ingest(synth_runs(BU, CELL, 40, 12, 0.001, frontier_tok=100))
        other = ("code_contest", "hard", "unit_test")
        opt.ingest(synth_runs(BU, other, 30, 30, 0.001, frontier_tok=100, prefix="c"))
        fitted = opt.fit()
        self.assertEqual(fitted[CELL].verdict, "BASELINE")
        self.assertEqual(fitted[CELL].policy_id, BASE)
        self.assertEqual(fitted[other].verdict, "UNASSIGNED")
        table = opt.policy_table(fitted)
        self.assertEqual(len(table["cells"]), 2)
        json.dumps(table)

    def test_too_few_items_is_inconclusive(self):
        opt = self._opt()
        opt.ingest(synth_runs(BASE, CELL, 10, 5, 0.02, frontier_tok=3000))
        opt.ingest(synth_runs(TD, CELL, 10, 10, 0.001, frontier_tok=10))
        cp = opt.fit()[CELL]
        self.assertEqual(cp.verdict, "BASELINE")
        self.assertEqual(cp.candidates[0]["verdict"], "INCONCLUSIVE")

    @unittest.skipUnless(GRADES0.exists() and GRADES1.exists(), "hardbench grades not present")
    def test_real_hardbench_receipts_aa_no_false_keep(self):
        from z0int.synergy_orchestrator.optimizer import ingest_hardbench_grades
        r0 = ingest_hardbench_grades(GRADES0, policy_id="HardbenchSolo[solver=voltron-1.3-armc-q4;pass=0]",
                                     run_usd=HARDBENCH_TPU_USD, run_tag="0")
        r1 = ingest_hardbench_grades(GRADES1, policy_id="VoltronSoloPass1[solver=voltron-1.3-armc-q4]",
                                     run_usd=HARDBENCH_TPU_USD, run_tag="1")
        self.assertEqual(len(r0), 205)
        self.assertAlmostEqual(sum(r.total_usd for r in r0), HARDBENCH_TPU_USD)
        opt = self._opt(baseline_pattern="HardbenchSolo")
        opt.ingest(r0 + r1)
        fitted = opt.fit()
        aime = fitted[("math_competition", "hard", "exact")]
        lcb = fitted[("code_contest", "hard", "unit_test")]
        self.assertEqual((aime.n_items, lcb.n_items), (30, 175))
        self.assertAlmostEqual(aime.verified_accuracy, 12 / 30)
        self.assertAlmostEqual(lcb.verified_accuracy, 60 / 175)
        for cp in (aime, lcb):
            self.assertEqual(cp.verdict, "BASELINE")  # an A/A repeat must never be certified as a win
            cand = cp.candidates[0]
            self.assertNotEqual(cand["verdict"], "KEEP")
            self.assertLess(cand["e_value"], 1 / 0.05)
            self.assertTrue(math.isfinite(cp.usd_per_solved))
            self.assertIn("pooled_accuracy", cp.headroom)


def _write_grades(path, n_aime, ok_aime, n_lcb, ok_lcb):
    rows = {}
    for i in range(n_aime):
        ok = i < ok_aime
        rows[f"aime/{i}"] = {"correct": ok, "correct_lenient": ok, "failure_class": "ok" if ok else "wrong_answer"}
    for i in range(n_lcb):
        ok = i < ok_lcb
        rows[f"lcb/{i}"] = {"correct": ok, "correct_lenient": ok, "failure_class": "ok" if ok else "wrong_answer"}
    Path(path).write_text(json.dumps(rows))


class SyntheticGradesTests(unittest.TestCase):
    """Offline stand-in for the real hardbench receipts: same ingest + A/A policy-fit logic."""

    def _bench_and_failure(self):
        from z0int.synergy_orchestrator import optimizer
        return optimizer.BENCH_CELLS, optimizer.FAILURE_TO_STEP

    def test_synthetic_grades_ingest(self):
        from z0int.synergy_orchestrator.optimizer import ingest_hardbench_grades
        cells, fails = self._bench_and_failure()
        benches = list(cells)[:2]
        fc = "ok" if "ok" in fails else next(iter(fails))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "g.json"
            rows = {f"{benches[i % 2]}/{i}": {"correct": i % 3 == 0, "correct_lenient": i % 3 == 0,
                                              "failure_class": fc} for i in range(20)}
            p.write_text(json.dumps(rows))
            runs = ingest_hardbench_grades(p, policy_id="HardbenchSolo[solver=x;pass=0]", run_usd=0.2, run_tag="0")
            self.assertEqual(len(runs), 20)
            self.assertAlmostEqual(sum(r.total_usd for r in runs), 0.2)
            self.assertEqual(sum(r.verified_pass for r in runs), 7)
            p.write_text(json.dumps({"nope/1": {"correct": True, "failure_class": fc}}))
            with self.assertRaises(SchemaError):
                ingest_hardbench_grades(p, policy_id="x")
            p.write_text("{}")
            with self.assertRaises(SchemaError):
                ingest_hardbench_grades(p, policy_id="x")

    @unittest.skipUnless(HAVE_OCTAVE, "Octave-X not importable")
    def test_synthetic_aa_repeat_no_false_keep(self):
        from z0int.synergy_orchestrator.optimizer import PolicyOptimizer, ingest_hardbench_grades
        cells, fails = self._bench_and_failure()
        fc_ok = "ok" if "ok" in fails else next(iter(fails))
        fc_bad = next((k for k in fails if k != fc_ok and k not in ("no_answer", "no_code", "timeout")), fc_ok)
        benches = [b for b in cells][:2]
        with tempfile.TemporaryDirectory() as td:
            runs = []
            for tag in ("0", "1"):
                rows = {}
                for b in benches:
                    for i in range(40):
                        ok = i < 15
                        rows[f"{b}/{i}"] = {"correct": ok, "correct_lenient": ok, "failure_class": fc_ok if ok else fc_bad}
                p = Path(td) / f"g{tag}.json"
                p.write_text(json.dumps(rows))
                runs += ingest_hardbench_grades(p, policy_id=f"HardbenchSolo[solver=x;pass={tag}]" if tag == "0"
                                                else "VoltronSoloPass1[solver=x]", run_usd=0.3, run_tag=tag)
            opt = PolicyOptimizer(n_boot=300, baseline_pattern="HardbenchSolo")
            opt.ingest(runs)
            for cp in opt.fit().values():
                self.assertEqual(cp.verdict, "BASELINE")
                self.assertNotEqual(cp.candidates[0]["verdict"], "KEEP")
                self.assertLess(cp.candidates[0]["e_value"], 1 / 0.05)


class DepsFailClosedTests(unittest.TestCase):
    def test_missing_dependency_raises(self):
        old = {k: os.environ.get(k) for k in ("SYNERGY_OCTAVE_PATH", "OCTAVE_REPO")}
        try:
            os.environ["SYNERGY_OCTAVE_PATH"] = "/nonexistent/path"
            os.environ.pop("OCTAVE_REPO", None)
            if not HAVE_OCTAVE:
                with self.assertRaises(_deps.DependencyUnavailable):
                    _deps.octave()
                from z0int.synergy_orchestrator.optimizer import PolicyOptimizer
                with self.assertRaises(_deps.DependencyUnavailable):
                    PolicyOptimizer()
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_availability_reports_without_raising(self):
        av = _deps.availability()
        self.assertEqual(set(av), {"octave", "engram"})


class HygieneTests(unittest.TestCase):
    def test_no_private_paths_or_references(self):
        bad = ("/Users/" + "kvn", "/mnt/" + "zer0models", "sandbox" + "/")
        files = [p for p in (ROOT / "src/z0int/synergy_orchestrator").rglob("*")
                 if p.is_file() and p.suffix in (".py", ".json", ".md")]
        files += [ROOT / "tests/test_synergy_orchestrator.py", ROOT / "docs/synergy-orchestrator.md"]
        self.assertTrue(files)
        for f in files:
            text = f.read_text(encoding="utf-8")
            for b in bad:
                self.assertNotIn(b, text, msg=f"{f}: {b}")

    def test_catalog_packaged_and_loads(self):
        from z0int.synergy_orchestrator.inventory import CATALOG_DEFAULT
        self.assertTrue(CATALOG_DEFAULT.is_file())
        self.assertIn("voltron-a100-swarm", [m.model_id for m in ModelInventory.load().all()])


# ---------------------------------------------------------------------------------------------
# spend card + native command builder
# ---------------------------------------------------------------------------------------------

class SpendCardTests(unittest.TestCase):
    def _cmd(self, cap=25.0):
        return NativeCommandBuilder.to_shell(NativeCommandBuilder().build(
            tasks="arena/tasks.jsonl", policies=["FrontierSolo", "TopDownFrontierOffload"], hard_cap_usd=cap))

    def _card(self, **kw):
        base = dict(goal="Certify TopDown <offload> on phd_physics", models=("claude-opus-5-5", "voltron-1.3-armc-q4"),
                    hard_cap_usd=25.0, oracle="numeric (rel 1e-6)", kill_criteria=("spend reaches $25",
                    "e-value < 1 after 60 items"), expected_lift="-60% $/solved at equal accuracy",
                    dry_run_cmd=self._cmd(), estimate_usd=18.5)
        base.update(kw)
        return SpendApprovalCard(**base)

    def test_render_follows_hermes_conventions(self):
        card = self._card()
        html_ = card.render_html()
        self.assertTrue(html_.startswith("🔐 <b>"))
        for tag in ("<b>KEVIN:</b>", "<b>WHY:</b>", "<b>RISK:</b>", "<b>UNDO:</b>", "<blockquote expandable>",
                    "$25.00", card.proposal_id):
            self.assertIn(tag, html_)
        self.assertIn("&lt;offload&gt;", html_)  # escaped for parse_mode=HTML
        self.assertLessEqual(len(html_), 4000)
        payload = card.to_sendmessage_payload(123)
        self.assertEqual(payload["parse_mode"], "HTML")
        kb = payload["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["callback_data"] for b in kb], [f"sp|{card.proposal_id}|o", f"sp|{card.proposal_id}|d"])
        self.assertTrue(all(len(b["callback_data"].encode()) <= 64 for b in kb))
        self.assertEqual(parse_callback(kb[0]["callback_data"], card), "once")
        self.assertEqual(parse_callback(kb[1]["callback_data"], card), "deny")
        with self.assertRaises(SpendCardError):
            parse_callback("sp|0000000000000000|o", card)
        self.assertEqual(set(card.to_dict()) >= {"proposal_id", "goal", "models", "hard_cap_usd", "oracle",
                                                 "kill_criteria", "expected_lift", "dry_run_cmd"}, True)

    def test_proposal_id_is_content_addressed(self):
        self.assertEqual(self._card().proposal_id, self._card().proposal_id)
        self.assertNotEqual(self._card().proposal_id, self._card(goal="other").proposal_id)
        with self.assertRaises(SpendCardError):
            self._card(proposal_id="deadbeefdeadbeef")

    def test_validation(self):
        for kw in (dict(hard_cap_usd=0), dict(hard_cap_usd=float("nan")), dict(hard_cap_usd=True),
                   dict(kill_criteria=()), dict(kill_criteria=("  ",)), dict(models=()),
                   dict(estimate_usd=30.0), dict(goal=" "),
                   dict(dry_run_cmd="python3 -m z0int.synergy_orchestrator arena --tasks t --policies FrontierSolo "
                                    "--hard-cap-usd 25")):
            with self.assertRaises(SpendCardError, msg=str(kw)):
                self._card(**kw)
        with self.assertRaises(SpendCardError):
            self._card(kill_criteria=tuple("k" * 300 for _ in range(20))).render_html()

    def test_native_command_builder_refuses_unsafe_commands(self):
        b = NativeCommandBuilder()
        argv = b.build(tasks="t.jsonl", policies=["FrontierSolo"], hard_cap_usd=5)
        self.assertIn("--dry-run", argv)
        self.assertEqual(argv[1:4], ["-m", "z0int.synergy_orchestrator", "arena"])
        bad = [
            "gcloud compute instances create x",
            "python3 -m z0int.synergy_orchestrator arena --tasks t --policies FrontierSolo --hard-cap-usd 5 --dry-run; curl x",
            "python3 -m z0int.synergy_orchestrator arena --tasks t --policies FrontierSolo --hard-cap-usd 5",
            "python3 -m z0int.synergy_orchestrator policy-fit --receipts r.jsonl",
            "python3 -m z0int.synergy_orchestrator arena --tasks t --policies FrontierSolo --hard-cap-usd 5 --dry-run --bogus",
            "python3 -m z0int.synergy_orchestrator arena --tasks https://api.telegram.org/sendMessage --policies x "
            "--hard-cap-usd 5 --dry-run",
        ]
        for cmd in bad:
            with self.assertRaises(SpendCardError, msg=cmd):
                b.verify(cmd)
        with self.assertRaises(SpendCardError):
            b.verify(argv, hard_cap_usd=6)
        with self.assertRaises(SpendCardError):
            b.build(tasks="t.jsonl", policies=[], hard_cap_usd=5)

    def test_spend_card_module_has_no_network_code(self):
        import z0int.synergy_orchestrator.spend_card as sc
        src = Path(sc.__file__).read_text()
        for mod in ("urllib", "http.client", "socket", "requests", "subprocess"):
            self.assertNotIn(f"import {mod}", src)


# ---------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------

class Tier15SwarmTests(unittest.TestCase):
    SW = "voltron-a100-swarm"

    @staticmethod
    def seq(answers):
        it = iter(answers)
        return lambda prompt, i: f"ANSWER: {next(it)}"

    def run_mcv(self, answers, *, guard=None, ledger=None, planner="plan: try factoring", **kw):
        c, client = ctx({"claude-opus-5-5": planner, self.SW: self.seq(answers)}, guard)
        pat = MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW, **kw)
        res = pat.run(task(), c)
        if ledger is not None:
            ledger.append(res.run)
        return res, client

    def test_inventory_tier_1_5(self):
        inv = ModelInventory()
        p = inv.get(self.SW)
        self.assertEqual(p.tier, 1.5)
        self.assertEqual([m.model_id for m in inv.by_tier(1.5)], [self.SW])
        self.assertEqual((p.max_parallel_lanes, p.packing_mode, p.usd_per_gpu_hour), (256, "2x_mps_apc_multilora", 1.60))
        self.assertAlmostEqual(p.tok_s, 10038.7)
        self.assertTrue(p.supports_multilora and p.supports_prefix_sharing and p.pricing_is_estimate)
        self.assertTrue(p.backend_url.startswith("http://127.0.0.1:11532"))
        self.assertEqual(HttpOpenAIClient(inv).endpoint(self.SW), "http://127.0.0.1:11532/v1/chat/completions")
        with self.assertRaises(DomainExclusion):
            inv.check_route(self.SW, "phd_physics", solo=True)
        with self.assertRaises(DomainExclusion):
            inv.check_route(self.SW, "swe_repo_repair", solo=True)
        self.assertEqual(inv.check_route(self.SW, "phd_physics", solo=False).model_id, self.SW)
        self.assertEqual(ModelInventory().get("voltron-1.3-armc-q4").max_parallel_lanes, 1)  # defaults unchanged

    def test_specialists_stay_strictly_tier_2(self):
        with tempfile.TemporaryDirectory() as td:
            cat = Path(td) / "c.json"
            cat.write_text(json.dumps({"specialists": [{"model_id": "x", "tier": 1.5, "backend_url": "local://x"}]}))
            with self.assertRaises(InventoryError):
                ModelInventory().load_specialists(cat)

    def test_happy_path_early_stop_no_finalizer(self):
        with SynergyLedger() as led:
            res, client = self.run_mcv(["1", "2", "42", "42", "42", "9", "9", "9"], fanout_k=8, ledger=led)
            self.assertTrue(res.run.verified_pass)
            self.assertEqual(res.run.final_answer, "42")
            self.assertEqual(res.diagnostics["trials"], 3)
            self.assertTrue(res.diagnostics["early_stopped"])
            self.assertEqual(client.calls_to(self.SW), 3)  # remaining 5 lanes never called or billed
            self.assertEqual(client.calls_to("claude-opus-5-5"), 1)  # planner only: no finalizer
            plan = [c for c in client.calls if c[0] == "claude-opus-5-5"][0]
            self.assertLessEqual(plan[2], 400)
            self.assertTrue(all(e == {"enable_thinking": False, "shared_prefix": True, "swarm_k": 8, "lane": i}
                                for i, e in enumerate(e for e in client.extras if e)))
            swarm = [s for s in res.run.steps if s.model_id == self.SW]
            self.assertEqual([s.verified_ok for s in swarm], [False, False, True])
            self.assertTrue(all(s.tier == 1.5 and json.loads(s.meta)["enable_thinking"] is False for s in swarm))
            self.assertGreater(swarm[0].usd_cost, 0.0)  # per-lane GPU-time share (estimate)
            back = next(led.iter_runs())
            self.assertEqual([s.tier for s in back.steps if s.model_id == self.SW], [1.5] * 3)
            self.assertGreater(back.slm_tokens, 0)

    def test_require_finalizer_capped_and_reverified(self):
        c, client = ctx({"claude-opus-5-5": lambda p, i: "ANSWER: 42" if "WITNESS" in p else "plan",
                         self.SW: self.seq(["42"])})
        pat = MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW, finalizer="claude-opus-5-5",
                                   fanout_k=4, require_finalizer=True)
        res = pat.run(task(), c)
        self.assertTrue(res.run.verified_pass)
        self.assertEqual(client.calls[-1][2], 250)
        # a finalizer that garbles the witness is not trusted: re-verification fails
        c2, _ = ctx({"claude-opus-5-5": lambda p, i: "ANSWER: 41" if "WITNESS" in p else "plan",
                     self.SW: self.seq(["42"])})
        res = MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW, finalizer="claude-opus-5-5",
                                   fanout_k=4, require_finalizer=True).run(task(), c2)
        self.assertFalse(res.run.verified_pass)

    def test_plan_cap_violation_fails_closed_before_swarm(self):
        res, client = self.run_mcv(["42"] * 8, fanout_k=8, planner="word " * 500)
        self.assertEqual(client.calls_to(self.SW), 0)
        self.assertFalse(res.run.verified_pass)
        self.assertIn("400-token cap", res.diagnostics["error"])

    def test_zero_consensus_unanimous_wrong_never_cached(self):
        guard = L1ACacheGuard(use_engram=False)
        res, client = self.run_mcv(["41"] * 8, guard=guard, fanout_k=8)
        self.assertEqual(client.calls_to(self.SW), 8)
        self.assertFalse(res.run.verified_pass)
        self.assertEqual(res.run.final_answer, "")
        self.assertEqual(res.diagnostics["action"], "abstain")
        self.assertIsNone(guard.lookup(task(), self.SW))
        self.assertEqual(guard._mem, {})

    def test_verified_witness_is_cached_and_non_mechanical_oracle_abstains(self):
        guard = L1ACacheGuard(use_engram=False)
        res, _ = self.run_mcv(["42"], guard=guard, fanout_k=2)
        self.assertEqual(guard.lookup(task(), self.SW), "42")
        c, client = ctx({"claude-opus-5-5": "plan", self.SW: "ANSWER: 42"})
        res = MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW, fanout_k=2).run(
            task(oracle="consensus"), c)
        self.assertFalse(res.run.verified_pass)
        self.assertEqual(client.calls, [])  # refused before any model call

    def test_fanout_and_thinking_guards(self):
        with self.assertRaises(ValueError):
            MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW, enable_thinking=True)
        c, client = ctx({"claude-opus-5-5": "plan", self.SW: "ANSWER: 42"})
        with self.assertRaises(ValueError):
            MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW, fanout_k=257).run(task(), c)
        self.assertEqual(client.calls, [])

    def test_cartridge_and_shared_prefix_provenance_in_ledger(self):
        with SynergyLedger() as led:
            res, client = self.run_mcv(["42"], ledger=led, fanout_k=4, cartridge_id="atom-heat-7", shared_prefix=True)
            self.assertTrue(res.run.verified_pass)
            self.assertEqual(res.diagnostics["cartridge_id"], "atom-heat-7")
            back = next(led.iter_runs())
            m = json.loads([s for s in back.steps if s.model_id == self.SW][0].meta)
            self.assertEqual((m["cartridge_id"], m["shared_prefix"], m["enable_thinking"]), ("atom-heat-7", True, False))
            sw_prompt = [c for c in client.calls if c[0] == self.SW][0][1]
            self.assertIn("[CARTRIDGE atom-heat-7]", sw_prompt)

    def test_router_and_cli_wiring(self):
        c, _ = ctx({"claude-opus-5-5": "plan", self.SW: "ANSWER: 42"})
        res = SynergyRouter(c).run(task(), "MassiveContextVerify",
                                   {"planner": "claude-opus-5-5", "swarm": self.SW, "fanout_k": 2})
        self.assertTrue(res.run.verified_pass)
        rc, out, _ = capture(["status"])
        d = json.loads(out)
        row = [m for m in d["models"] if m["model_id"] == self.SW][0]
        self.assertEqual((row["tier"], row["max_parallel_lanes"], row["pricing_is_estimate"]), (1.5, 256, True))
        self.assertIn("MassiveContextVerify", d["patterns"])
        self.assertIn("phd_physics", row["excluded_domains"])


# ---------------------------------------------------------------------------------------------

class _ConcurrentSim:
    """Thread-safe simulated client: planner answers instantly, swarm lanes sleep 30 ms each."""

    def __init__(self, good_lanes=()):
        self.good = set(good_lanes)
        self.lock = threading.Lock()
        self.swarm_extras: list[dict] = []
        self.active = self.peak = 0

    def complete(self, model_id, prompt, *, max_tokens, n=1, temperature=0.0, extra=None):
        from z0int.synergy_orchestrator.patterns import Completion
        if model_id != "voltron-a100-swarm":
            return [Completion("plan: factor", 3, 3, 1.0)]
        with self.lock:
            self.swarm_extras.append(dict(extra))
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.03)
        with self.lock:
            self.active -= 1
        text = "ANSWER: 42" if extra["lane"] in self.good else "ANSWER: 7"
        return [Completion(text, 10, 5, 30.0)]


class ConcurrentWaveTests(unittest.TestCase):
    SW = "voltron-a100-swarm"

    def run_pat(self, sim, **kw):
        c = RunContext(ModelInventory(), sim)
        return MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW, **kw).run(task(), c)

    def test_wave_runs_concurrently_and_early_stop_skips_next_wave(self):
        sim = _ConcurrentSim(good_lanes={2, 3, 6})
        t0 = time.perf_counter()
        res = self.run_pat(sim, fanout_k=8, max_concurrency=4)
        wall = time.perf_counter() - t0
        self.assertLess(wall, 0.10)  # serial would be >= 0.12 s for 4 lanes alone
        self.assertEqual(sim.peak, 4)
        self.assertEqual(len(sim.swarm_extras), 4)  # wave 2 never called or billed
        d = res.diagnostics
        self.assertEqual((d["trials"], d["waves"], d["witness_lane"], d["early_stopped"]), (4, 1, 2, True))
        self.assertTrue(res.run.verified_pass)
        swarm = [s for s in res.run.steps if s.model_id == self.SW]
        self.assertEqual([s.verified_ok for s in swarm], [False, False, True, True])
        metas = [json.loads(s.meta) for s in swarm]
        self.assertEqual([m["lane"] for m in metas], [0, 1, 2, 3])
        self.assertEqual([m["endpoint"] for m in metas],
                         ["http://127.0.0.1:11532/v1", "http://127.0.0.1:11533/v1"] * 2)
        self.assertTrue(all(m["enable_thinking"] is False and m["wave"] == 0 and m["wave_concurrency"] == 4
                            for m in metas))
        self.assertAlmostEqual(d["wave_wall_ms"], 30.0)

    def test_later_wave_runs_when_first_fails_and_partial_last_wave(self):
        sim = _ConcurrentSim(good_lanes={5})
        d = self.run_pat(sim, fanout_k=6, max_concurrency=4).diagnostics
        self.assertEqual((d["waves"], d["trials"], d["witness_lane"], d["early_stopped"]), (2, 6, 5, False))
        self.assertEqual(sorted(e["wave_concurrency"] for e in sim.swarm_extras), [2, 2, 4, 4, 4, 4])

    def test_all_fail_closed_and_no_early_stop_picks_first_witness(self):
        res = self.run_pat(_ConcurrentSim(), fanout_k=4, max_concurrency=2)
        self.assertFalse(res.run.verified_pass)
        self.assertEqual(res.diagnostics["action"], "abstain")
        res = self.run_pat(_ConcurrentSim({1, 3}), fanout_k=4, max_concurrency=2, early_stop_on_verified=False)
        self.assertEqual((res.diagnostics["witness_lane"], res.diagnostics["trials"]), (1, 4))

    def test_validation_and_sequential_default(self):
        for bad in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW, max_concurrency=bad)
        with self.assertRaises(ValueError):
            MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW, max_concurrency=2, enable_thinking=True)
        self.assertEqual(MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW).max_concurrency, 1)

    def test_non_mechanical_oracle_abstains_before_any_call(self):
        sim = _ConcurrentSim({0})
        c = RunContext(ModelInventory(), sim)
        res = MassiveContextVerify(planner="claude-opus-5-5", swarm=self.SW, max_concurrency=4).run(
            task(oracle="llm_judge"), c)
        self.assertEqual(sim.swarm_extras, [])
        self.assertFalse(res.run.verified_pass)

    def test_endpoint_round_robin_selector(self):
        inv = ModelInventory()
        p = inv.get(self.SW)
        self.assertEqual(p.backend_url, "http://127.0.0.1:11532/v1")
        self.assertEqual(p.endpoints, ("http://127.0.0.1:11532/v1", "http://127.0.0.1:11533/v1"))
        self.assertEqual([resolve_endpoint(p, i)[-8:-3] for i in range(4)], ["11532", "11533", "11532", "11533"])
        self.assertIsNone(resolve_endpoint(inv.get("voltron-1.3-armc-q4"), 3))
        cl = HttpOpenAIClient(inv)
        self.assertEqual(cl.endpoint(self.SW, 1), "http://127.0.0.1:11533/v1/chat/completions")
        self.assertEqual(cl.endpoint(self.SW), "http://127.0.0.1:11532/v1/chat/completions")  # counter fallback
        self.assertEqual(cl.endpoint(self.SW), "http://127.0.0.1:11533/v1/chat/completions")
        self.assertEqual(cl.endpoint("voltron-1.3-armc-q4"), "http://127.0.0.1:11531/v1/chat/completions")
        # an endpoint not in the profile is ignored, never trusted from extra
        self.assertEqual(cl.endpoint(self.SW, 0, preferred="http://evil.example/v1"),
                         "http://127.0.0.1:11532/v1/chat/completions")
        with self.assertRaises(SpendRefused):
            cl.endpoint("claude-opus-5-5")


class CliTests(unittest.TestCase):
    def test_status(self):
        rc, out, _ = capture(["status"])
        self.assertEqual(rc, 0)
        d = json.loads(out)
        self.assertIn("voltron-1.3-armc-q4", [m["model_id"] for m in d["models"]])
        self.assertIn("octave", d["dependencies"])
        self.assertNotIn("probes", d)

    def test_render_spend_card(self):
        args = ["render-spend-card", "--goal", "Certify TopDown", "--models", "claude-opus-5-5,voltron-1.3-armc-q4",
                "--hard-cap-usd", "20", "--oracle", "numeric", "--kill", "spend hits cap", "--expected-lift",
                "-50% $/solved", "--tasks", "arena/tasks.jsonl", "--policies", "FrontierSolo,TopDownFrontierOffload"]
        rc, out, _ = capture(args)
        self.assertEqual(rc, 0)
        self.assertIn("🔐", out)
        self.assertIn("[dry run: not sent]", out)
        rc, out, _ = capture(args + ["--json"])
        d = json.loads(out)
        self.assertFalse(d["sent"])
        self.assertIn("--dry-run", d["card"]["dry_run_cmd"])
        rc, _, err = capture(args[:-1] + ["FrontierSolo;rm"])
        self.assertEqual(rc, 2)

    def test_arena_dry_run_routes_exclusions_and_refuses_live(self):
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td) / "tasks.jsonl"
            rows = [dict(task_id="p1", benchmark="gpqa", domain="phd_physics", difficulty="hard",
                         oracle_kind="exact", prompt="q", reference="A"),
                    dict(task_id="m1", benchmark="aime", domain="math_competition", difficulty="hard",
                         oracle_kind="exact", prompt="q", reference="1")]
            tp.write_text("\n".join(json.dumps(r) for r in rows))
            rc, out, _ = capture(["arena", "--tasks", str(tp), "--policies", "BottomUpP1Cascade",
                                  "--hard-cap-usd", "5", "--dry-run"])
            self.assertEqual(rc, 0)
            plan = json.loads(out)
            routes = {r["task_id"]: r["route"] for r in plan["rows"]}
            self.assertEqual(routes, {"p1": "TopDownFrontierOffload", "m1": "BottomUpP1Cascade"})
            self.assertTrue(plan["within_cap"])
            rc, _, err = capture(["arena", "--tasks", str(tp), "--policies", "FrontierSolo", "--hard-cap-usd", "5"])
            self.assertEqual(rc, 3)
            self.assertIn("refused", err)
            rc, _, _ = capture(["arena", "--tasks", str(tp), "--policies", "FrontierSolo",
                                "--hard-cap-usd", "0.00001", "--dry-run"])
            self.assertEqual(rc, 4)

    @unittest.skipUnless(HAVE_OCTAVE, "Octave-X not importable")
    def test_policy_fit(self):
        with tempfile.TemporaryDirectory() as td:
            with SynergyLedger(os.path.join(td, "l.sqlite")) as led:
                led.extend(synth_runs(BASE, CELL, 40, 30, 0.02, frontier_tok=3000))
            rp = Path(td) / "w2.jsonl"
            rp.write_text("\n".join(json.dumps(r.to_dict())
                                    for r in synth_runs(TD, CELL, 40, 30, 0.005, frontier_tok=650)))
            outp = Path(td) / "policy.json"
            rc, out, _ = capture(["policy-fit", "--ledger", os.path.join(td, "l.sqlite"), "--receipts", str(rp),
                                  "--out", str(outp)])
            self.assertEqual(rc, 0)
            cells = json.loads(out)["cells"]
            self.assertEqual(cells[0]["verdict"], "KEEP")
            self.assertEqual(cells[0]["pattern"], "TopDownFrontierOffload")
            self.assertEqual(json.loads(outp.read_text())["receipts"], 80)
            rc, _, _ = capture(["policy-fit"])
            self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
