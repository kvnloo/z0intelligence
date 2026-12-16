"""CPU-only unit tests for local Voltron-1.3 Arm C Q4 server, verified Engram L1-A, fast lanes, MCP, and functional_sr wiring."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
VLLM_SR = ROOT / "deploy" / "vllm-sr"
for p in (str(SRC), str(VLLM_SR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from z0int.voltron_server.engine import (  # noqa: E402
    VerifiedEngramCache,
    format_chat_prompt,
    probe_memguard,
    split_reasoning_and_content,
)
from z0int.voltron_server.lanes import (  # noqa: E402
    code_verified,
    format_strict,
    race_b8,
    route_or_spec,
    scan_pii_residuals,
    score_p1_escalation,
    solve_aodl_spec_exact,
    summarize_grounded,
)
from z0int.voltron_server.mcp_server import TOOLS, VoltronMcpDispatcher  # noqa: E402


class _FakeVoltronClient:
    """Deterministic stub replacing HTTP calls to 127.0.0.1:11531 in CPU unit tests."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict] = []

    def health(self) -> dict:
        return {"ok": True, "model_id": "voltron-1.3-armc-q4", "loaded": True, "ewma_b1_tok_s": 280.0}

    def race(self, messages, **kwargs) -> dict:
        self.calls.append({"messages": list(messages), **kwargs})
        return self._handler(messages, kwargs, len(self.calls))


class TestPromptAndEngramInvariants(unittest.TestCase):
    def test_chat_template_matches_voltron13_jinja(self) -> None:
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
        p_think = format_chat_prompt(msgs, enable_thinking=True)
        p_nothink = format_chat_prompt(msgs, enable_thinking=False)
        self.assertTrue(p_think.startswith("<|startoftext|><|im_start|>system\nsys<|im_end|>\n"))
        self.assertTrue(p_think.endswith("<|im_start|>assistant\n<think>"))
        self.assertTrue(p_nothink.endswith("<|im_start|>assistant\n<think></think>"))

    def test_split_reasoning_handles_closed_and_unclosed(self) -> None:
        r, c, closed = split_reasoning_and_content("2+2=4</think>\n4", started_in_think=True)
        self.assertEqual((r, c, closed), ("2+2=4", "4", True))
        r2, c2, closed2 = split_reasoning_and_content("still thinking...", started_in_think=True)
        self.assertEqual((c2, closed2), ("", False))
        self.assertIn("still thinking", r2)
        r3, c3, closed3 = split_reasoning_and_content('{"ok": true}', started_in_think=False)
        self.assertEqual((r3, c3, closed3), ("", '{"ok": true}', True))

    def test_engram_l1a_strictly_blocks_consensus_and_unverified(self) -> None:
        cache = VerifiedEngramCache(":memory:")
        msgs = [{"role": "user", "content": "format this"}]
        # Consensus / unverified / stochastic MUST be rejected
        for bad_verifier, temp, verified in (
            ("consensus", 0.0, True),
            ("majority_consensus", 0.0, True),
            ("unverified", 0.0, True),
            ("json_schema_check", 0.0, False),
            ("json_schema_check", 0.6, True),
        ):
            ok = cache.put_verified(
                model_id="voltron-1.3-armc-q4",
                lane_id="test",
                messages=msgs,
                temperature=temp,
                response={"output": "bad"},
                verifier_name=bad_verifier,
                verified=verified,
                tokens_saved=100,
            )
            self.assertFalse(ok, f"should reject {bad_verifier}, temp={temp}, verified={verified}")

        self.assertIsNone(
            cache.get_verified(model_id="voltron-1.3-armc-q4", lane_id="test", messages=msgs, temperature=0.0)
        )
        # Mechanical verifier at temp==0 succeeds and hits on normalized whitespace
        ok = cache.put_verified(
            model_id="voltron-1.3-armc-q4",
            lane_id="test",
            messages=msgs,
            temperature=0.0,
            response={"output": '{"ok":true}'},
            verifier_name="json_schema_check",
            verified=True,
            tokens_saved=128,
        )
        self.assertTrue(ok)
        hit = cache.get_verified(
            model_id="voltron-1.3-armc-q4",
            lane_id="test",
            messages=[{"role": "user", "content": "  format   this "}],
            temperature=0.0,
        )
        self.assertIsNotNone(hit)
        rec, match_kind = hit  # type: ignore[misc]
        self.assertEqual(match_kind, "normalized")
        self.assertEqual(rec["output"], '{"ok":true}')
        st = cache.stats()
        self.assertEqual(st["rejected_unverified_writes"], 5)
        self.assertEqual(st["policy"], "mechanical_verifier_only_consensus_off")

    def test_memguard_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "pressure.json"
            p.write_text(json.dumps({"tier": "EMERGENCY", "telemetry": {"kernel_pressure": 2, "mem_free_pct": 44}}))
            mg = probe_memguard(p)
            self.assertFalse(mg["admit"])
            self.assertEqual(mg["max_batch"], 0)
            p.write_text(
                json.dumps(
                    {
                        "tier": "EMERGENCY",
                        "telemetry": {"kernel_pressure": 1, "mem_free_pct": 74, "swap_out_mib_s": 0.0, "compressor_gib": 1.8},
                    }
                )
            )
            mg_stale = probe_memguard(p)
            self.assertTrue(mg_stale["admit"])
            self.assertEqual(mg_stale["max_batch"], 8)
            p.write_text(json.dumps({"tier": "SHED", "telemetry": {"kernel_pressure": 1, "mem_free_pct": 60}}))
            mg2 = probe_memguard(p)
            self.assertTrue(mg2["admit"])
            self.assertEqual(mg2["max_batch"], 8)


class TestFastLanesAndVerifiers(unittest.TestCase):
    def test_lane1_grounded_quote_verification(self) -> None:
        def _stub(_msgs, _kw, _call):
            return {
                "prompt_tokens": 50,
                "total_tokens_out": 24,
                "agg_tok_s": 280.0,
                "total_ms": 95.0,
                "lanes": [
                    {
                        "index": 0,
                        "content": 'The log shows "Arm C recovered 88.5% of the 4-bit gap" at line 1.',
                        "closed": True,
                        "calm_closed": False,
                        "tokens_out": 24,
                    }
                ],
            }

        res = summarize_grounded(
            _FakeVoltronClient(_stub),  # type: ignore[arg-type]
            question="What did Arm C recover?",
            text="Arm C recovered 88.5% of the 4-bit gap on 6 benchmarks.",
        )
        self.assertEqual(res["decision"], "ACCEPT_LOCAL")
        self.assertEqual(res["citation_check"]["verified_quotes"], 1)
        self.assertEqual(res["citation_check"]["hallucination_rate"], 0.0)

    def test_lane2_format_strict_retries_pii_and_caches(self) -> None:
        cache = VerifiedEngramCache(":memory:")

        def _stub(_msgs, _kw, call_idx):
            # First attempt leaks email; second attempt redacts cleanly
            content = '{"contact": "alice@example.com"}' if call_idx == 1 else '{"contact": "[REDACTED]"}'
            return {
                "prompt_tokens": 40,
                "total_tokens_out": 12,
                "agg_tok_s": 285.0,
                "total_ms": 50.0,
                "lanes": [{"index": 0, "content": content, "closed": True, "calm_closed": False, "tokens_out": 12}],
            }

        cli = _FakeVoltronClient(_stub)
        r1 = format_strict(
            cli,  # type: ignore[arg-type]
            text="Email alice@example.com",
            instruction="Extract contact as JSON and redact PII.",
            required_keys=("contact",),
            redact_pii=True,
            cache=cache,
        )
        self.assertEqual(r1["decision"], "ACCEPT_LOCAL")
        self.assertEqual(r1["attempts"], 2)
        self.assertEqual(r1["parsed"], {"contact": "[REDACTED]"})
        self.assertEqual(len(cli.calls), 2)

        # Second call hits Engram L1-A with ZERO model calls!
        r2 = format_strict(
            cli,  # type: ignore[arg-type]
            text="Email alice@example.com",
            instruction="Extract contact as JSON and redact PII.",
            required_keys=("contact",),
            redact_pii=True,
            cache=cache,
        )
        self.assertEqual(r2["cache_hit"], "exact")
        self.assertEqual(len(cli.calls), 2)
        self.assertTrue(scan_pii_residuals("test@foo.com"))

    def test_lane3_p3_exact_solver(self) -> None:
        spec = {
            "models": {
                "voltron_q4": {"mem_gib": 1.5, "usd_per_call": 0.0002, "skills": ["summarize", "json"], "backends": ["mlx", "gpu", "tpu"]},
                "qwen_27b": {"mem_gib": 16.0, "usd_per_call": 0.004, "skills": ["summarize", "json", "reasoning"], "backends": ["gpu"]},
                "frontier": {"mem_gib": 0.0, "usd_per_call": 0.05, "skills": ["*"], "remote": True, "frontier": True},
            },
            "envs": {
                "studio_18g": {"mem_gib": 18.0, "usd_per_hour": 0.0, "backend": "mlx", "on_device_allowed": True},
                "gcp_a100": {"mem_gib": 80.0, "usd_per_hour": 1.2, "backend": "gpu", "on_device_allowed": False},
            },
            "stages": [
                {"id": "s1", "role": "extractor", "skill": "json", "width": 10},
                {"id": "s2", "role": "summarizer", "skill": "summarize", "width": 10},
            ],
            "on_device": True,
            "hours": 0.5,
            "pattern": "pipeline",
        }
        out = solve_aodl_spec_exact(spec)
        self.assertEqual(out["decision"], "ACCEPT_LOCAL")
        self.assertEqual(out["plan"]["env"], "studio_18g")
        self.assertEqual(out["plan"]["total_cost_usd"], 0.004)
        self.assertEqual([s["model"] for s in out["plan"]["stages"]], ["voltron_q4", "voltron_q4"])

    def test_lane4_code_verified_runs_tests_and_caches(self) -> None:
        cache = VerifiedEngramCache(":memory:")

        def _stub(_msgs, _kw, _call):
            return {
                "prompt_tokens": 60,
                "total_tokens_out": 80,
                "agg_tok_s": 1800.0,
                "total_ms": 65.0,
                "lanes": [
                    {"index": 0, "content": "```python\ndef fib(n):\n    return 0\n```", "closed": True, "calm_closed": False, "tokens_out": 40},
                    {
                        "index": 1,
                        "content": "```python\ndef fib(n):\n    a, b = 0, 1\n    for _ in range(n):\n        a, b = b, a + b\n    return a\n```",
                        "closed": True,
                        "calm_closed": False,
                        "tokens_out": 40,
                    },
                ],
            }

        cli = _FakeVoltronClient(_stub)
        res = code_verified(
            cli,  # type: ignore[arg-type]
            task="Write fib(n)",
            test_code="assert fib(0)==0 and fib(1)==1 and fib(10)==55",
            lanes=2,
            cache=cache,
        )
        self.assertEqual(res["decision"], "ACCEPT_LOCAL")
        self.assertEqual(res["winning_lane"], 1)
        # Repeat hits Engram L1-A
        res2 = code_verified(
            cli,  # type: ignore[arg-type]
            task="Write fib(n)",
            test_code="assert fib(0)==0 and fib(1)==1 and fib(10)==55",
            lanes=2,
            cache=cache,
        )
        self.assertEqual(res2["cache_hit"], "exact")
        self.assertEqual(len(cli.calls), 1)

    def test_lane5_p1_escalation_accept_and_escalate(self) -> None:
        strong = [{"content": r"Therefore \boxed{42}", "closed": True}] * 6 + [
            {"content": r"\boxed{41}", "closed": True},
            {"content": r"\boxed{42}", "closed": True},
        ]
        p_ok = score_p1_escalation(strong, mode="math")
        self.assertEqual(p_ok["decision"], "ACCEPT_LOCAL")
        self.assertEqual(p_ok["winner_key"], "42")
        self.assertGreaterEqual(p_ok["vote_margin"], 0.7)

        split = [{"content": r"\boxed{42}", "closed": True}] * 4 + [{"content": r"\boxed{41}", "closed": True}] * 4
        p_esc = score_p1_escalation(split, mode="math")
        self.assertEqual(p_esc["decision"], "ESCALATE_TO_FRONTIER")
        self.assertEqual(p_esc["vote_margin"], 0.0)

        def _stub(_msgs, _kw, _call):
            return {
                "prompt_tokens": 30,
                "total_tokens_out": 200,
                "agg_tok_s": 1950.0,
                "per_lane_tok_s": 243.7,
                "total_ms": 110.0,
                "lanes": [{"index": i, **row} for i, row in enumerate(split)],
            }

        r = race_b8(_FakeVoltronClient(_stub), prompt="hard math", mode="math", lanes=8)  # type: ignore[arg-type]
        self.assertEqual(r["decision"], "ESCALATE_TO_FRONTIER")
        self.assertFalse(r["consensus_cached"])
        self.assertIn("residual_packet", r)


class TestMcpAndFunctionalSrWiring(unittest.TestCase):
    def test_mcp_jsonrpc_handshake_and_p3_call(self) -> None:
        disp = VoltronMcpDispatcher(cache_db=":memory:", registry_db=":memory:")
        init = disp.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "voltron-fast")  # type: ignore[index]
        listed = disp.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        self.assertEqual(len(listed["result"]["tools"]), len(TOOLS))  # type: ignore[index]

        # Experiment Registry dedup & graveyard blocking test
        disp.registry.register(
            exp_id="exp_live_1",
            status="RUNNING",
            model_id="zaya1.5-8b",
            intervention_family="calm_close_24k",
            dataset_id="clean_dev_337",
        )
        disp.registry.add_graveyard_rule(
            rule_id="ban_offpol_sft",
            model_regex="zaya",
            intervention_regex="offpolicy_sft|pto_sft",
            falsified_by_exp_id="zaya_pto_stage1b",
            witness_summary="Collapsed cond acc -7.4..-13.4 pp and created 11-13 unclosed_think",
        )
        dup = disp.call_tool(
            "voltron_exp_registry",
            {"action": "check", "model_id": "zaya1.5-8b", "intervention_family": "calm_close_24k", "dataset_id": "clean_dev_337"},
        )
        self.assertEqual(dup["verdict"], "BLOCK_DUPLICATE")
        self.assertEqual(dup["exit_code"], 2)
        grave = disp.call_tool(
            "voltron_exp_registry",
            {"action": "check", "model_id": "zaya1.5-8b", "intervention_family": "pto_sft_v2", "dataset_id": "gpqa_198"},
        )
        self.assertEqual(grave["verdict"], "BLOCK_GRAVEYARD")
        self.assertEqual(grave["exit_code"], 3)
        allow_diff = disp.call_tool(
            "voltron_exp_registry",
            {
                "action": "check",
                "model_id": "zaya1.5-8b",
                "intervention_family": "pto_sft_v2",
                "dataset_id": "gpqa_198",
                "new_mechanism_diff": "on-policy KL<=0.01 length-normalized",
            },
        )
        self.assertEqual(allow_diff["verdict"], "ALLOW")

        # P3 exact solver works offline with zero HTTP calls
        call = disp.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "voltron_route_or_spec",
                    "arguments": {
                        "mode": "aodl_spec",
                        "spec": {
                            "models": {"m1": {"mem_gib": 1.5, "usd_per_call": 0.001, "skills": ["x"]}},
                            "envs": {"e1": {"mem_gib": 8.0, "usd_per_hour": 0.0, "on_device_allowed": True}},
                            "stages": [{"id": "s1", "skill": "x", "width": 2}],
                        },
                    },
                },
            }
        )
        self.assertFalse(call["result"]["isError"])  # type: ignore[index]
        body = json.loads(call["result"]["content"][0]["text"])  # type: ignore[index]
        self.assertEqual(body["decision"], "ACCEPT_LOCAL")
        self.assertEqual(body["plan"]["env"], "e1")

    def test_functional_sr_voltron_route_and_registry(self) -> None:
        from functional_sr import config, registry, security, tokenomics  # type: ignore

        route = security.parse_model("vllm-sr/voltron")
        self.assertIsNotNone(route)
        self.assertEqual(route.kind, "voltron")  # type: ignore[union-attr]

        cfg = config.Config(
            voltron_local_url="http://127.0.0.1:11531/v1",
            voltron_local_models=("voltron-1.3-armc-q4",),
            discover_local=False,
        )
        reg = registry.Registry(cfg)
        self.assertIn("local/voltron-1.3-armc-q4", reg.endpoints)
        cls = security.classify("T2", "internal project note")
        pool = tokenomics.pool_for(route, reg, cls)  # type: ignore[arg-type]
        self.assertEqual([e.id for e in pool], ["local/voltron-1.3-armc-q4"])


if __name__ == "__main__":
    unittest.main()
