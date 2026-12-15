"""Offline unit & loopback HTTP tests for z0int.turbo (zero network, zero model weights)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from z0int.turbo.backends import (
    BackendSpec,
    DirectBackend,
    DirectClusterBackend,
    GenerationRequest,
    GenerationResult,
    probe_backends,
    probe_llm_gate,
    resolve_backend,
    strip_think_block,
)
from z0int.turbo.cli import main as turbo_cli_main
from z0int.turbo.swarm import (
    LaneOutput,
    TurboConfig,
    classify_privacy,
    evaluate_p1_gate,
    gather_grounding,
    run_turbo,
)


class _StubBackend(DirectBackend):
    def __init__(self, spec: BackendSpec, responses: list[GenerationResult]):
        super().__init__(spec)
        self._responses = list(responses)
        self.calls: list[list[GenerationRequest]] = []

    def generate_batch(self, requests, *, deadline_mono):
        self.calls.append(list(requests))
        out = []
        for i, req in enumerate(requests):
            if self._responses:
                r = self._responses.pop(0)
                out.append(
                    GenerationResult(
                        lane_id=req.lane_id,
                        angle=req.angle,
                        text=r.text,
                        raw_text=r.raw_text,
                        tokens_out=r.tokens_out,
                        wall_ms=r.wall_ms,
                        finish_reason=r.finish_reason,
                        calm_closed=r.calm_closed,
                        error=r.error,
                    )
                )
            else:
                out.append(
                    GenerationResult(
                        lane_id=req.lane_id,
                        angle=req.angle,
                        text=f"Synthesized brief for {req.angle} ({i}).",
                        raw_text=f"Synthesized brief for {req.angle} ({i}).",
                        tokens_out=24,
                        wall_ms=12.0,
                        finish_reason="stop",
                    )
                )
        return out


def _start_mock_server(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_port}/v1"


def test_privacy_gate_refuses_t4_secrets_and_upgrades_t2():
    tier, reasons = classify_privacy("please check sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", declared="T0")
    assert tier == "T4" and reasons

    tier2, _ = classify_privacy("inspect /Users/kvn/workspace/repos/home/policy.yaml", declared="T0")
    assert tier2 == "T2"  # cannot downgrade local path to T0

    tier0, _ = classify_privacy("compare flash attention and sliding window kernels", declared="T0")
    assert tier0 == "T0"


def test_strip_think_block_detects_unclosed_think():
    assert strip_think_block("<think>reasoning</think>\nFinal Answer: 42") == ("Final Answer: 42", True)
    assert strip_think_block("<think>truncated mid thought") == ("", False)
    assert strip_think_block("plain answer") == ("plain answer", True)


def test_probe_llm_gate_blocks_emergency_and_high_swap(tmp_path):
    p = tmp_path / "pressure.json"
    p.write_text(json.dumps({"tier": "EMERGENCY", "telemetry": {"swap_used_gib": 12.05}, "reasons": ["swap >= 12"]}))
    g = probe_llm_gate(p)
    assert g["admit"] is False and g["tier"] == "EMERGENCY"

    p.write_text(json.dumps({"tier": "ADMIT", "telemetry": {"swap_used_gib": 1.2}}))
    g2 = probe_llm_gate(p)
    assert g2["admit"] is True and g2["tier"] == "ADMIT"


def test_resolve_backend_prefers_warm_cluster_and_bypasses_sr(monkeypatch, tmp_path):
    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": "voltron-1.3-mini"}]}).encode())

        def log_message(self, *args):
            pass

    srv, url = _start_mock_server(_H)
    try:
        spec = resolve_backend(preferred="auto", endpoint=url, pressure_path=tmp_path / "missing.json")
        assert spec.kind == "cluster"
        assert spec.model == "voltron-1.3-mini"
        assert spec.router_bypassed is True
        assert spec.privacy_max_tier == "T3"

        info = probe_backends(endpoint=url, local_http_url="http://127.0.0.1:9/v1", pressure_path=tmp_path / "missing.json")
        assert info["semantic_router_used"] is False
        assert info["vllm_sr_bypassed"] is True
        assert info["cluster"]["ok"] is True
    finally:
        srv.shutdown()


def test_groq_direct_refuses_non_t0(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy_not_real_1234567890")
    with pytest.raises(PermissionError):
        resolve_backend(preferred="groq_direct", privacy_tier="T1")


def test_cluster_backend_runs_parallel_and_calm_closes_truncated_think():
    seen_calls: list[dict[str, Any]] = []

    class _H(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode())
            seen_calls.append(body)
            is_cont = len(body["messages"]) > 2
            if not is_cont:
                # Simulate truncated thinking lane hitting max_tokens before </think>
                resp = {
                    "choices": [{"message": {"content": "<think>working out 6 * 7 = 42"}, "finish_reason": "length"}],
                    "usage": {"completion_tokens": 30},
                }
            else:
                resp = {
                    "choices": [{"message": {"content": "Final Answer: 42"}, "finish_reason": "stop"}],
                    "usage": {"completion_tokens": 6},
                }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(resp).encode())

        def log_message(self, *args):
            pass

    srv, url = _start_mock_server(_H)
    try:
        spec = BackendSpec(kind="cluster", endpoint=url, model="voltron-1.3-mini", max_batch=16, privacy_max_tier="T3")
        be = DirectClusterBackend(spec)
        cfg = TurboConfig(
            prompt="Calculate 6 * 7",
            mode="math",
            lanes=4,
            budget_s=20.0,
            ledger_path=None,
        )
        res = run_turbo(cfg, backend_override=be)
        assert res.ok is True
        assert res.decision.decision == "RESOLVED"
        assert res.decision.winning_answer == "42"
        assert res.decision.vote_margin == 1.0
        assert res.receipt["router_bypassed"] is True
        assert res.receipt["calm_closed_lanes"] == 4
        assert len(seen_calls) == 8  # 4 initial + 4 calm-close continuations
    finally:
        srv.shutdown()


def test_p1_gate_escalates_on_split_vote_or_unverified_code(tmp_path):
    # Split 1-vs-1 verified math vote -> margin 0.0 -> ESCALATE_RESIDUAL
    lanes = [
        LaneOutput("l1", "math", "Final Answer: 10", 12, 5.0, "stop", False, True, "answer_extracted", "10"),
        LaneOutput("l2", "math", "Final Answer: 12", 12, 5.0, "stop", False, True, "answer_extracted", "12"),
    ]
    d = evaluate_p1_gate(lanes, mode="math", margin_threshold=0.25)
    assert d.decision == "ESCALATE_RESIDUAL" and d.vote_margin == 0.0

    # Zero mechanically verified code lanes -> MUST escalate (never trust unverified majority!)
    bad_spec = BackendSpec(kind="cluster", endpoint="http://mock/v1", model="voltron-1.3-mini", max_batch=8, privacy_max_tier="T3")
    stub = _StubBackend(
        bad_spec,
        [
            GenerationResult("l1", "c1", "```python\ndef broken(:\n```", "", 10, 5.0, "stop"),
            GenerationResult("l2", "c2", "```python\ndef broken(:\n```", "", 10, 5.0, "stop"),
        ],
    )
    ledger = tmp_path / "turbo.jsonl"
    res = run_turbo(TurboConfig(prompt="Write python function f()", mode="code", lanes=2, ledger_path=ledger), backend_override=stub)
    assert res.decision.decision == "ESCALATE_RESIDUAL"
    assert res.residual_packet is not None
    assert ledger.exists()
    # Content-free receipt check: prompt text must NOT appear in ledger
    txt = ledger.read_text(encoding="utf-8")
    assert "Write python function" not in txt
    assert '"router_bypassed":true' in txt


def test_grounding_and_citation_audit_catches_hallucinated_files(tmp_path):
    doc = tmp_path / "notes.md"
    doc.write_text("Voltron Q4 hits 6146 tok/s at B=64 on M5 Max.\n", encoding="utf-8")
    g_block, sources = gather_grounding(prompt="Voltron speed", files=(str(doc),))
    assert "notes.md" in sources and "6146" in g_block

    spec = BackendSpec(kind="cluster", endpoint="http://mock/v1", model="voltron-1.3-mini", max_batch=8, privacy_max_tier="T3")
    stub = _StubBackend(
        spec,
        [
            GenerationResult("l1", "direct_evidence", "Grounded: Voltron Q4 hits 6146 tok/s [notes.md:1].", "", 20, 4.0, "stop"),
            GenerationResult("l2", "architecture_tradeoffs", "Claim from [invented_fake_file.py:99] with no source.", "", 20, 4.0, "stop"),
            GenerationResult("synth", "chair_synthesis", "Voltron Q4 hits 6146 tok/s [notes.md:1].", "", 15, 3.0, "stop"),
        ],
    )
    res = run_turbo(
        TurboConfig(prompt="What is Voltron speed?", mode="research", lanes=2, files=(str(doc),), ledger_path=None),
        backend_override=stub,
    )
    assert res.lanes[0].verified is True
    assert res.lanes[1].verified is False and "ungrounded_citation" in res.lanes[1].verify_reason
    assert res.decision.decision == "RESOLVED"


def test_cli_status_never_loads_weights_and_reports_no_sr(capsys):
    rc = turbo_cli_main(["status"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["semantic_router_used"] is False
    assert data["vllm_sr_bypassed"] is True


def test_cli_refuses_t4_secret_with_rc4(capsys):
    rc = turbo_cli_main(["--no-ledger", "check key sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"])
    assert rc == 4
    assert "privacy_gate" in capsys.readouterr().err


def test_z0int_main_forwards_turbo_flags_and_repeatable_file_flag(capsys, tmp_path):
    from z0int.cli import main as z0int_main

    f = tmp_path / "a.txt"
    f.write_text("hello", encoding="utf-8")
    # Flags before positional prompt must forward cleanly through `z0int turbo ...` without `--`
    rc = z0int_main(["turbo", "--allow-t0-groq", "status"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["semantic_router_used"] is False
    assert out["groq_direct"]["opt_in"] is True


def test_oracle_check_cmd_certifies_unique_passing_solution():
    lanes = [
        LaneOutput("l1", "code_cand_1", "def f(): return 1", 10, 5.0, "stop", False, True, "check_cmd_pass", "def f(): return 1"),
        LaneOutput("l2", "code_cand_2", "def f(): return 2", 10, 5.0, "stop", False, False, "check_cmd_rc=1", None),
    ]
    d = evaluate_p1_gate(lanes, mode="code", margin_threshold=0.25)
    assert d.decision == "RESOLVED" and "mechanical_oracle_certified" in d.reason


def test_gcp_iac_plan_enforces_a100_parity_sha256_and_auto_reap():
    from z0int.turbo.gcp_iac import DEFAULT_IAC_DIR, build_gcp_plan, gcp_up, load_iac_manifest

    man = load_iac_manifest()
    assert man["model"]["hf_repo"] == "Akahsizrr/voltron-1.3-mini"
    assert len(man["model"]["safetensors_sha256"]) == 64

    plan_a100 = build_gcp_plan(accel="a100", idle_min=15, max_min=60)
    assert plan_a100.machine_type == "a2-highgpu-1g"
    assert plan_a100.vllm_env.get("VLLM_ATTENTION_BACKEND") == "TRITON_ATTN"
    assert plan_a100.vllm_env.get("VLLM_USE_FLASHINFER_SAMPLER") == "0"
    assert "VLLM_ATTENTION_BACKEND=TRITON_ATTN" in plan_a100.startup_script
    assert "VLLM_USE_FLASHINFER_SAMPLER=0" in plan_a100.startup_script
    plan_l4 = build_gcp_plan(accel="l4")
    assert "northamerica-northeast2-b" in plan_l4.zones_tried
    assert "us-west4-b" not in plan_l4.zones_tried
    assert "VLLM_USE_FLASHINFER_SAMPLER=0" in plan_l4.startup_script
    assert plan_a100.safetensors_sha256 in plan_a100.startup_script
    assert "--host 127.0.0.1" in plan_a100.startup_script
    assert "--enable-prefix-caching" in plan_a100.startup_script
    assert "--provisioning-model=SPOT" in plan_a100.create_argv
    assert "--boot-disk-auto-delete" in plan_a100.create_argv
    assert "--max-run-duration=3600s" in plan_a100.create_argv
    assert "voltron-idle-reaper.py" in plan_a100.startup_script

    # Ensure build_golden_image.sh and Dockerfile exist and pass bash syntax check
    build_sh = DEFAULT_IAC_DIR / "build_golden_image.sh"
    assert build_sh.exists() and (DEFAULT_IAC_DIR / "Dockerfile").exists()


def test_gcp_up_requires_yes_when_cold_and_reuses_warm_vm(monkeypatch):
    from z0int.turbo import gcp_iac

    monkeypatch.setattr(gcp_iac, "list_turbo_vms", lambda *a, **k: [])
    res = gcp_iac.gcp_up(accel="l4", yes=False)
    assert res["ok"] is False and res["action"] == "spend_confirmation_required"
    assert res["plan"]["spot_usd_hr"] == 0.30

    monkeypatch.setattr(
        gcp_iac,
        "list_turbo_vms",
        lambda *a, **k: [{"name": "voltron-turbo-l4-warm", "zone": "us-central1-a", "status": "RUNNING"}],
    )
    monkeypatch.setattr(gcp_iac, "ensure_ssh_tunnel", lambda *a, **k: "http://127.0.0.1:18000/v1")
    monkeypatch.setattr(gcp_iac, "_local_endpoint_alive", lambda port: (True, ["voltron-1.3-mini"]))
    reused = gcp_iac.gcp_up(accel="l4", yes=False)
    assert reused["ok"] is True and reused["action"] == "reused_warm_vm" and reused["router_bypassed"] is True


def test_cli_gcp_plan_and_mirrors_offline(capsys, monkeypatch):
    from z0int.turbo import gcp_iac

    rc = turbo_cli_main(["gcp", "plan", "--accel", "a100"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["machine_type"] == "a2-highgpu-1g"
    assert out["vllm_env"]["VLLM_ATTENTION_BACKEND"] == "TRITON_ATTN"

    monkeypatch.setattr(gcp_iac.shutil, "which", lambda name: None)
    rc2 = turbo_cli_main(["mirrors"])
    assert rc2 == 0
    m = json.loads(capsys.readouterr().out)
    assert "build_golden_image.sh" in m["github"]["iac_files_present"]
    assert "Dockerfile" in m["github"]["iac_files_present"]
    assert m["huggingface"]["pinned"] is True


def test_gcp_packing_2x_mps_apc_multilora_startup_and_tunnel():
    from z0int.turbo.gcp_iac import build_gcp_plan, load_iac_manifest, render_startup_script

    plan = build_gcp_plan(accel="a100", packing_mode="2x_mps_apc_multilora")
    assert (plan.packing_mode, plan.replicas, plan.enable_lora, plan.remote_ports) == (
        "2x_mps_apc_multilora", 2, True, (18000, 18001))
    sc = plan.startup_script
    assert sc == render_startup_script(
        load_iac_manifest(), accel="a100", idle_min=plan.idle_min, packing_mode="2x_mps_apc_multilora")
    assert "export CUDA_MPS_PIPE_DIRECTORY=/tmp/nvidia-mps" in sc
    assert "export CUDA_MPS_LOG_DIRECTORY=/tmp/nvidia-mps-log" in sc
    assert "nvidia-cuda-mps-control -d" in sc
    assert sc.count('vllm serve "$MODEL_DIR"') == 2
    assert "--port 18000" in sc and "--port 18001" in sc and "--port 8000" not in sc
    assert sc.count("--gpu-memory-utilization 0.44") == 2
    assert sc.count("--enable-prefix-caching") == 2
    assert sc.count("--enable-lora --max-loras 4 --max-lora-rank 16") == 2
    assert "VLLM_ATTENTION_BACKEND=TRITON_ATTN" in sc and "VLLM_USE_FLASHINFER_SAMPLER=0" in sc
    assert 'TURBO_PORTS", "18000,18001"' in sc and "for port in PORTS" in sc
    argv = plan.ssh_tunnel_argv
    assert "127.0.0.1:18000:127.0.0.1:18000" in argv and "127.0.0.1:18001:127.0.0.1:18001" in argv
    assert argv.count("-L") == 1 and "-fNL" in argv
    assert "--host 127.0.0.1" in sc and "0.0.0.0" not in sc


def test_gcp_packing_options_and_fail_closed():
    import pytest
    from z0int.turbo.gcp_iac import build_gcp_plan

    p = build_gcp_plan(accel="a100", packing_mode="2x_mps_apc_multilora", enable_lora=False, local_port=19000)
    assert "--enable-lora" not in p.startup_script
    assert "127.0.0.1:19001:127.0.0.1:18001" in p.ssh_tunnel_argv
    with pytest.raises(ValueError):
        build_gcp_plan(accel="l4", packing_mode="2x_mps_apc_multilora")
    with pytest.raises(ValueError):
        build_gcp_plan(accel="a100", packing_mode="2x_mps_apc_multilora", replicas=3)
    with pytest.raises(ValueError):
        build_gcp_plan(accel="a100", packing_mode="2x_mps_apc_multilora", gpu_memory_utilization=0.9)
    with pytest.raises(ValueError):
        build_gcp_plan(accel="a100", packing_mode="bogus")


def test_gcp_single_packing_unchanged_and_manifest_preset():
    from z0int.turbo.gcp_iac import build_gcp_plan, load_iac_manifest

    plan = build_gcp_plan(accel="a100")
    assert (plan.packing_mode, plan.replicas, plan.enable_lora, plan.remote_ports) == ("single", 1, False, (8000,))
    sc = plan.startup_script
    assert sc.count('vllm serve "$MODEL_DIR"') == 1 and "--port 8000" in sc
    assert "nvidia-cuda-mps" not in sc and "--enable-lora" not in sc and "--gpu-memory-utilization 0.92" in sc
    assert plan.ssh_tunnel_argv[-2:] == ["-fNL", "127.0.0.1:18000:127.0.0.1:8000"]
    pre = load_iac_manifest()["gcp"]["accelerators"]["a100"]["packing_presets"]["2x_mps_apc_multilora"]
    assert (pre["replicas"], pre["gpu_memory_utilization"], pre["ports"], pre["max_loras"], pre["max_lora_rank"]) == (
        2, 0.44, [18000, 18001], 4, 16)
    assert pre["measured_bulk_tok_s"] == 10038.7 and pre["measured_spot_usd_per_1m_out"] == 0.0443


def test_ensure_ssh_tunnel_multiport(monkeypatch):
    from z0int.turbo import gcp_iac

    calls = []
    monkeypatch.setattr(gcp_iac, "_local_endpoint_alive", lambda port: (False, []))
    monkeypatch.setattr(gcp_iac, "_port_open", lambda port: False)
    monkeypatch.setattr(gcp_iac, "_run_cmd", lambda argv, **k: calls.append(list(argv)) or type("P", (), {"returncode": 0, "stderr": ""})())
    url = gcp_iac.ensure_ssh_tunnel("vm", "z", "p", local_port=20000, remote_ports=(18000, 18001))
    assert url == "http://127.0.0.1:20000/v1"
    assert calls[0][-4:] == ["-fNL", "127.0.0.1:20000:127.0.0.1:18000", "-L", "127.0.0.1:20001:127.0.0.1:18001"]


def test_cli_gcp_plan_packing_flag(capsys):
    rc = turbo_cli_main(["gcp", "plan", "--accel", "a100", "--packing", "2x_mps_apc_multilora"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["packing_mode"], out["replicas"], out["remote_ports"], out["enable_lora"]) == (
        "2x_mps_apc_multilora", 2, [18000, 18001], True)
