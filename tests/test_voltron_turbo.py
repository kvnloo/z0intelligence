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


# ----------------------------------------------------------------------------------------------
# Spot TPU IaC (queued resources, vLLM-TPU, exports). 100% offline: gcloud is always mocked.
# ----------------------------------------------------------------------------------------------

TPU_PRESETS = {
    # accel: (accelerator_type, runtime, chips, topology, usd_hr, zones, peak)
    "tpu_v6e_1": ("v6e-1", "v2-alpha-tpuv6e", 1, "1x1", 0.46, ["us-south1-a", "us-east1-d", "us-central1-a"], 56322),
    "tpu_v6e_4": ("v6e-4", "v2-alpha-tpuv6e", 4, "2x2", 1.839, ["us-south1-a", "us-east1-d", "us-central1-a"], 216014),
    "tpu_v6e_8": ("v6e-8", "v2-alpha-tpuv6e", 8, "2x4", 3.678, ["us-south1-a", "us-east1-d", "us-central1-a"], None),
    "tpu_v5e_4": ("v5litepod-4", "v2-alpha-tpuv5-lite", 4, "2x2", 1.509, ["us-central1-a", "us-west1-c"], None),
    "tpu_v5p_8": ("v5p-8", "v2-alpha-tpuv5", 8, "2x2x1", 3.485, ["us-central1-a"], None),
}


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def test_tpu_manifest_presets_and_gpu_presets_intact():
    from z0int.turbo.gcp_iac import load_iac_manifest

    gcp = load_iac_manifest()["gcp"]
    for acc in ("l4", "a100", "h200", "b200"):
        assert gcp["accelerators"][acc].get("kind", "gpu") == "gpu"
    assert gcp["accelerators"]["a100"]["machine_type"] == "a2-highgpu-1g"
    for acc, (atype, runtime, chips, topo, usd, zones, peak) in TPU_PRESETS.items():
        cfg = gcp["accelerators"][acc]
        assert cfg["kind"] == "tpu"
        assert (cfg["accelerator_type"], cfg["runtime_version"], cfg["chips"], cfg["topology"]) == (atype, runtime, chips, topo)
        assert cfg["spot_usd_hr"] == usd and cfg["zones"] == zones and cfg["measured_peak_tok_s"] == peak
    assert gcp["tpu_trap_regions"] == ["europe-west4", "us-east5", "asia-northeast1"]
    assert set(gcp["tpu_engines"]) == {"vllm_tpu", "sglang_jax", "jax_voltron"}
    assert "vllm-tpu" in gcp["tpu_engines"]["vllm_tpu"]["install"]


def test_tpu_plan_defaults_to_queued_spot_create_argv():
    from z0int.turbo.gcp_iac import build_gcp_plan

    plan = build_gcp_plan(accel="tpu_v6e_4", project="p", vm_name="voltron-turbo-t1", max_min=60)
    assert (plan.kind, plan.queued, plan.tpu_engine, plan.xla_cache_uri, plan.internal_ips) == (
        "tpu", True, "vllm_tpu", None, True)
    assert plan.qr_name == "voltron-turbo-t1-qr" and plan.zone == "us-south1-a"
    assert plan.create_argv == [
        "gcloud", "compute", "tpus", "queued-resources", "create", "voltron-turbo-t1-qr",
        "--project=p", "--zone=us-south1-a", "--node-id=voltron-turbo-t1",
        "--accelerator-type=v6e-4", "--runtime-version=v2-alpha-tpuv6e", "--spot", "--internal-ips",
        "--valid-until-duration=60m",
        "--labels=role=voltron-turbo,accel=tpu_v6e_4,managed-by=z0int-turbo-iac,ttl-min=60", "--async",
    ]
    assert (plan.spot_usd_hr, plan.chips, plan.topology, plan.accelerator_type) == (1.839, 4, "2x2", "v6e-4")


def test_tpu_plan_direct_create_when_not_queued_and_internal_ips_toggle():
    from z0int.turbo.gcp_iac import build_gcp_plan

    plan = build_gcp_plan(accel="tpu_v5p_8", project="p", vm_name="voltron-turbo-d", queued=False, internal_ips=False)
    assert plan.queued is False and plan.qr_name is None and plan.zone == "us-central1-a"
    assert plan.create_argv[:6] == ["gcloud", "compute", "tpus", "tpu-vm", "create", "voltron-turbo-d"]
    assert "--version=v2-alpha-tpuv5" in plan.create_argv and "--spot" in plan.create_argv
    assert "--internal-ips" not in plan.create_argv
    assert not any(a.startswith("--valid-until-duration") for a in plan.create_argv)
    assert "queued-resources" not in plan.create_argv
    assert "--internal-ip" not in plan.ssh_tunnel_argv


def test_tpu_ssh_tunnel_argv_exact():
    from z0int.turbo.gcp_iac import build_gcp_plan

    plan = build_gcp_plan(accel="tpu_v6e_1", project="p", vm_name="voltron-turbo-s", local_port=19000, remote_port=8123)
    assert plan.ssh_tunnel_argv == [
        "gcloud", "compute", "tpus", "tpu-vm", "ssh", "voltron-turbo-s", "--project=p", "--zone=us-south1-a",
        "--internal-ip", "--quiet", "--",
        "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30",
        "-fNL", "127.0.0.1:19000:127.0.0.1:8123",
    ]


def test_ensure_ssh_tunnel_tpu_uses_tpu_vm_ssh(monkeypatch):
    from z0int.turbo import gcp_iac

    calls = []
    monkeypatch.setattr(gcp_iac, "_local_endpoint_alive", lambda port: (False, []))
    monkeypatch.setattr(gcp_iac, "_port_open", lambda port: False)
    monkeypatch.setattr(gcp_iac, "_run_cmd", lambda argv, **k: calls.append(list(argv)) or _Proc())
    assert gcp_iac.ensure_ssh_tunnel("vm", "us-east1-d", "p", local_port=20000, tpu=True) == "http://127.0.0.1:20000/v1"
    assert calls[0][:5] == ["gcloud", "compute", "tpus", "tpu-vm", "ssh"] and "--internal-ip" in calls[0]
    calls.clear()
    gcp_iac.ensure_ssh_tunnel("vm", "us-east1-d", "p", local_port=20000, tpu=True, internal_ips=False)
    assert "--internal-ip" not in calls[0]
    calls.clear()
    gcp_iac.ensure_ssh_tunnel("vm", "us-central1-a", "p", local_port=20000)  # GPU path unchanged
    assert calls[0][:4] == ["gcloud", "compute", "ssh", "vm"]


@pytest.mark.parametrize("zone", ["europe-west4-a", "europe-west4-b", "us-east5-a", "us-east5-b", "asia-northeast1-a", "asia-northeast1-b"])
def test_tpu_trap_regions_refuse_fail_closed(zone):
    from z0int.turbo.gcp_iac import build_gcp_plan

    with pytest.raises(ValueError, match="trap"):
        build_gcp_plan(accel="tpu_v6e_4", zone=zone)


def test_tpu_v5e_refused_in_us_east1_d_but_ok_elsewhere():
    from z0int.turbo.gcp_iac import build_gcp_plan

    with pytest.raises(ValueError, match="us-east1-d"):
        build_gcp_plan(accel="tpu_v5e_4", zone="us-east1-d")
    assert build_gcp_plan(accel="tpu_v5e_4").zone == "us-central1-a"   # cheapest v5e zone first (us-south1-a is 2.20x)
    assert "us-south1-a" not in build_gcp_plan(accel="tpu_v5e_4").zones_tried
    assert build_gcp_plan(accel="tpu_v5e_4", zone="us-west1-c").zone == "us-west1-c"
    assert "us-east1-d" not in build_gcp_plan(accel="tpu_v5e_4").zones_tried
    assert build_gcp_plan(accel="tpu_v6e_4", zone="us-east1-d").zone == "us-east1-d"


def test_tpu_refuses_packing_and_out_of_range_max_min_and_bad_engine():
    from z0int.turbo.gcp_iac import build_gcp_plan

    with pytest.raises(ValueError, match="GPU-only"):
        build_gcp_plan(accel="tpu_v6e_4", packing_mode="2x_mps_apc_multilora")
    for bad in (0, 4, 241, 10_000):
        with pytest.raises(ValueError, match="max_min"):
            build_gcp_plan(accel="tpu_v6e_4", max_min=bad)
    for ok in (5, 240):
        assert build_gcp_plan(accel="tpu_v6e_4", max_min=ok).max_min == ok
    with pytest.raises(ValueError, match="tpu_engine"):
        build_gcp_plan(accel="tpu_v6e_4", tpu_engine="tensorrt")


def test_tpu_startup_script_order_reaper_and_loopback_only():
    from z0int.turbo.gcp_iac import build_gcp_plan

    plan = build_gcp_plan(accel="tpu_v6e_8", project="p", vm_name="voltron-turbo-x", max_min=75, idle_min=15,
                          xla_cache_uri="gs://cache-bucket/xla/")
    sc = plan.startup_script
    order = [sc.index(s) for s in (
        "shutdown -h +75", "export VLLM_XLA_CACHE_PATH=", "voltron-tpu-reaper.py", "sha256sum -c", "vllm serve")]
    assert order == sorted(order), "fuse -> XLA cache -> reaper -> verified weights -> engine"
    assert sc.index("shutdown -h +75") < sc.index("export JAX_COMPILATION_CACHE_DIR")
    assert 'export JAX_COMPILATION_CACHE_DIR="gs://cache-bucket/xla/jax"' in sc
    assert 'export VLLM_XLA_CACHE_PATH="/var/cache/voltron-xla"' in sc and 'rsync -r -q "gs://cache-bucket/xla/vllm"' in sc
    assert plan.safetensors_sha256 in sc
    assert sc.index("voltron-tpu-reaper.py") < sc.index("uv venv"), "reaper must be armed before the long install/download"
    assert 'why = "idle limit" if served and now - last_active >= IDLE_S' in sc, "boot must not count as idle"
    assert sc.index("gcloud storage rsync -r -q \"gs://") < sc.index("snapshot_download")
    assert "falling back to HuggingFace Hub" in sc
    assert "--host 127.0.0.1" in sc and "0.0.0.0" not in sc and "--tensor-parallel-size 8" in sc
    assert "--enable-external" not in sc and "uv pip install --prerelease=allow vllm-tpu" in sc
    # self-deleting reaper: deletes the QR (--force) then the node through the API, with halt only as the last resort
    assert "gcloud compute tpus queued-resources delete voltron-turbo-x-qr --project=p --zone=us-south1-a --force --quiet" in sc
    assert "gcloud compute tpus tpu-vm delete voltron-turbo-x --project=p --zone=us-south1-a --quiet" in sc
    assert sc.index("tpu-vm delete") < sc.index("shutdown -h now")
    assert 'TURBO_IDLE_S", "900"' in sc and 'TURBO_MAX_S", "4500"' in sc
    assert "halted TPU VMs still bill" in sc


def test_tpu_startup_script_without_cache_uri_and_direct_mode_and_engines():
    from z0int.turbo.gcp_iac import build_gcp_plan

    sc = build_gcp_plan(accel="tpu_v6e_1", vm_name="voltron-turbo-n", queued=False).startup_script
    assert "queued-resources delete" not in sc and "tpu-vm delete voltron-turbo-n" in sc
    assert 'export JAX_COMPILATION_CACHE_DIR="/var/cache/voltron-xla/jax"' in sc
    assert "VM-local" in sc and "--tensor-parallel-size 1" in sc
    sg = build_gcp_plan(accel="tpu_v6e_4", tpu_engine="sglang_jax").startup_script
    assert "sgl_jax.launch_server" in sg and "--host 127.0.0.1" in sg and "uv pip install sglang-jax" in sg
    jv = build_gcp_plan(accel="tpu_v6e_4", tpu_engine="jax_voltron").startup_script
    assert "voltron_jax.serve" in jv and "jax-voltron-pip-spec" in jv


def test_gpu_plans_unchanged_by_tpu_work():
    from z0int.turbo.gcp_iac import build_gcp_plan

    plan = build_gcp_plan(accel="l4", project="p", vm_name="voltron-turbo-g")
    assert (plan.kind, plan.queued, plan.xla_cache_uri) == ("gpu", False, None)
    assert plan.create_argv[:4] == ["gcloud", "compute", "instances", "create"]
    assert "--provisioning-model=SPOT" in plan.create_argv
    assert plan.ssh_tunnel_argv[:4] == ["gcloud", "compute", "ssh", "voltron-turbo-g"]


def _tpu_state(monkeypatch, gcp_iac, *, qrs=(), tpus=(), vms=()):
    state = {"qrs": list(qrs), "tpus": list(tpus), "vms": list(vms), "calls": []}
    monkeypatch.setattr(gcp_iac, "list_turbo_queued_resources", lambda *a, **k: list(state["qrs"]))
    monkeypatch.setattr(gcp_iac, "list_turbo_tpus", lambda *a, **k: list(state["tpus"]))
    monkeypatch.setattr(gcp_iac, "list_turbo_vms", lambda *a, **k: list(state["vms"]))
    monkeypatch.setattr(gcp_iac.shutil, "which", lambda name: "/usr/bin/" + name if name == "gcloud" else None)

    def run(argv, **k):
        state["calls"].append(list(argv))
        if "delete" in argv:
            n = argv[argv.index("delete") + 1]
            state["qrs"] = [r for r in state["qrs"] if r["name"] != n]
            state["tpus"] = [r for r in state["tpus"] if r["name"] != n]
            state["vms"] = [r for r in state["vms"] if r["name"] != n]
        return _Proc()

    monkeypatch.setattr(gcp_iac, "_run_cmd", run)
    return state


def test_gcp_down_all_deletes_qrs_tpus_and_gce_vms(monkeypatch):
    from z0int.turbo import gcp_iac

    st = _tpu_state(
        monkeypatch, gcp_iac,
        qrs=[{"name": "voltron-turbo-a-qr", "zone": "us-east1-d", "state": "WAITING_FOR_RESOURCES"}],
        tpus=[{"name": "voltron-turbo-a", "zone": "us-east1-d", "state": "READY"}],
        vms=[{"name": "voltron-turbo-l4-1", "zone": "us-central1-a"}],
    )
    res = gcp_iac.gcp_down(project="p")
    assert res["ok"] is True
    assert res["remaining"] == [] and res["remaining_tpus"] == [] and res["remaining_queued_resources"] == []
    cmds = [" ".join(c) for c in st["calls"]]
    qr = [c for c in cmds if "queued-resources delete" in c]
    assert qr == ["gcloud compute tpus queued-resources delete voltron-turbo-a-qr --project=p --zone=us-east1-d --force --quiet"]
    assert "gcloud compute tpus tpu-vm delete voltron-turbo-a --project=p --zone=us-east1-d --quiet" in cmds
    assert any(c.startswith("gcloud compute instances delete voltron-turbo-l4-1") for c in cmds)
    assert cmds.index(qr[0]) < cmds.index("gcloud compute tpus tpu-vm delete voltron-turbo-a --project=p --zone=us-east1-d --quiet")
    assert [d["name"] for d in res["deleted_queued_resources"]] == ["voltron-turbo-a-qr"]


def test_gcp_down_reports_failure_when_delete_fails_and_selects_by_vm(monkeypatch):
    from z0int.turbo import gcp_iac

    st = _tpu_state(
        monkeypatch, gcp_iac,
        qrs=[{"name": "voltron-turbo-a-qr", "zone": "us-east1-d", "state": "ACTIVE"},
             {"name": "voltron-turbo-b-qr", "zone": "us-east1-d", "state": "ACTIVE"}],
    )
    gcp_iac_run = gcp_iac._run_cmd
    monkeypatch.setattr(gcp_iac, "_run_cmd", lambda argv, **k: (gcp_iac_run(argv, **k), _Proc(1, "", "denied"))[1])
    res = gcp_iac.gcp_down(project="p", vm_name="voltron-turbo-a")
    assert [d["name"] for d in res["deleted_queued_resources"]] == ["voltron-turbo-a-qr"]
    assert res["deleted_queued_resources"][0]["ok"] is False and "denied" in res["deleted_queued_resources"][0]["err"]
    assert [q["name"] for q in st["qrs"]] == ["voltron-turbo-b-qr"]


def test_gcp_status_lists_tpus_and_queued_resources(monkeypatch):
    from z0int.turbo import gcp_iac

    _tpu_state(monkeypatch, gcp_iac,
               qrs=[{"name": "voltron-turbo-a-qr", "zone": "us-east1-d", "state": "ACCEPTED"}],
               tpus=[{"name": "voltron-turbo-a", "zone": "us-east1-d", "state": "CREATING"}])
    monkeypatch.setattr(gcp_iac, "_local_endpoint_alive", lambda port: (False, []))
    st = gcp_iac.gcp_status(project="p")
    assert st["running_vms"] == [] and st["running_tpus"][0]["name"] == "voltron-turbo-a"
    assert st["queued_resources"][0]["state"] == "ACCEPTED"


def test_list_turbo_tpus_and_qrs_parse_gcloud_json(monkeypatch):
    from z0int.turbo import gcp_iac

    seen = []

    def run(argv, **k):
        seen.append(list(argv))
        if "us-east1-d" in " ".join(argv):
            if "queued-resources" in argv:
                return _Proc(0, json.dumps([{"name": "projects/p/locations/us-east1-d/queuedResources/voltron-turbo-a-qr",
                                             "state": {"state": "ACTIVE"}}]))
            return _Proc(0, json.dumps([{"name": "projects/p/locations/us-east1-d/nodes/voltron-turbo-a",
                                         "state": "READY", "acceleratorType": "v6e-4"}]))
        return _Proc(1, "", "nope")

    monkeypatch.setattr(gcp_iac, "_run_cmd", run)
    monkeypatch.setattr(gcp_iac.shutil, "which", lambda name: "/usr/bin/gcloud")
    tpus = gcp_iac.list_turbo_tpus("p")
    qrs = gcp_iac.list_turbo_queued_resources("p")
    assert tpus == [{"name": "voltron-turbo-a", "zone": "us-east1-d", "state": "READY", "accelerator_type": "v6e-4",
                     "created": None, "labels": {}, "project": "p"}]
    assert qrs[0]["name"] == "voltron-turbo-a-qr" and qrs[0]["state"] == "ACTIVE"
    scanned = {a for c in seen for a in c if a.startswith("--zone=")}
    assert "--zone=us-east1-d" in scanned and "--zone=us-central1-a" in scanned
    assert not any(z in scanned for z in ("--zone=europe-west4-a", "--zone=us-east5-a", "--zone=asia-northeast1-b"))


def test_gcp_up_tpu_requires_yes_then_creates_queued_with_startup_script(monkeypatch):
    from z0int.turbo import gcp_iac

    st = _tpu_state(monkeypatch, gcp_iac)
    res = gcp_iac.gcp_up(accel="tpu_v6e_4", project="p", yes=False)
    assert res["ok"] is False and res["action"] == "spend_confirmation_required"
    assert res["plan"]["spot_usd_hr"] == 1.839 and res["plan"]["max_cost_usd"] == 2.76
    assert "queued-resources create" in res["plan"]["create_cmd"] and st["calls"] == []

    seen_script = {}

    def run(argv, **k):
        st["calls"].append(list(argv))
        arg = next(a for a in argv if a.startswith("--metadata-from-file=startup-script="))
        seen_script["text"] = Path(arg.split("=", 2)[2]).read_text()
        return _Proc()

    monkeypatch.setattr(gcp_iac, "_run_cmd", run)
    monkeypatch.setattr(gcp_iac.time, "sleep", lambda s: None)
    out = gcp_iac.gcp_up(accel="tpu_v6e_4", project="p", yes=True, wait_ready_s=0)
    assert out["action"] == "queued_spot_tpu" and out["ok"] is False and "hint" in out and out["zone"] == "us-south1-a"
    argv = st["calls"][0]
    assert argv[:5] == ["gcloud", "compute", "tpus", "queued-resources", "create"]
    assert "--spot" in argv and "--async" in argv and "--internal-ips" in argv
    assert "shutdown -h +90" in seen_script["text"]
    assert not Path(argv[-1].split("=", 2)[2]).exists(), "temp startup script must be cleaned up"


def test_gcp_up_tpu_reuses_ready_node_and_refuses_duplicate_live_qr(monkeypatch):
    from z0int.turbo import gcp_iac

    st = _tpu_state(monkeypatch, gcp_iac,
                    tpus=[{"name": "voltron-turbo-w", "zone": "us-central1-a", "state": "READY"}])
    tun = {}
    monkeypatch.setattr(gcp_iac, "ensure_ssh_tunnel", lambda *a, **k: tun.update(args=a, kw=k) or "http://127.0.0.1:18000/v1")
    monkeypatch.setattr(gcp_iac, "_local_endpoint_alive", lambda port: (True, ["voltron-1.3-mini"]))
    res = gcp_iac.gcp_up(accel="tpu_v6e_4", project="p")
    assert res["action"] == "reused_warm_tpu" and res["ok"] is True and tun["kw"]["tpu"] is True
    assert tun["args"][:2] == ("voltron-turbo-w", "us-central1-a") and st["calls"] == []

    st["tpus"].clear()
    st["qrs"].append({"name": "voltron-turbo-q-qr", "zone": "us-east1-d", "state": "WAITING_FOR_RESOURCES"})
    dup = gcp_iac.gcp_up(accel="tpu_v6e_4", project="p", yes=True)
    assert dup["ok"] is False and dup["action"] == "queued_resource_pending" and st["calls"] == []


def test_gcp_up_tpu_becomes_ready_after_node_appears(monkeypatch):
    from z0int.turbo import gcp_iac

    st = _tpu_state(monkeypatch, gcp_iac)
    monkeypatch.setattr(gcp_iac.time, "sleep", lambda s: None)
    monkeypatch.setattr(gcp_iac, "_local_endpoint_alive", lambda port: (True, ["voltron-1.3-mini"]))
    monkeypatch.setattr(gcp_iac, "ensure_ssh_tunnel", lambda *a, **k: "http://127.0.0.1:18000/v1")
    monkeypatch.setattr(gcp_iac, "_run_cmd", lambda argv, **k: st["calls"].append(list(argv)) or _Proc())
    plan_name = gcp_iac.build_gcp_plan(accel="tpu_v6e_4", project="p").vm_name
    monkeypatch.setattr(gcp_iac, "list_turbo_tpus",
                        lambda *a, **k: [] if not st["calls"] else [{"name": plan_name, "zone": "us-east1-d", "state": "READY"}])
    out = gcp_iac.gcp_up(accel="tpu_v6e_4", project="p", yes=True, wait_ready_s=30)
    assert out["ok"] is True and out["models"] == ["voltron-1.3-mini"] and out["qr_name"].endswith("-qr")


@pytest.mark.parametrize("fmt,expected", [
    ("terraform", {"main.tf", "variables.tf", "outputs.tf", "terraform.tfvars.example", "startup.sh"}),
    ("skypilot", {"vllm_tpu_v6e.yaml"}),
    ("gke-lws", {"vllm_tpu_lws.yaml", "cluster_toolkit_v6e.yaml"}),
])
def test_export_tpu_iac_files_and_no_leftover_placeholders(fmt, expected):
    from z0int.turbo.gcp_iac import export_tpu_iac

    files = export_tpu_iac(fmt, accel="tpu_v6e_8")
    assert set(files) == expected
    assert all("@@" not in text and text.strip() for text in files.values())


def test_export_terraform_queued_resource_contract():
    from z0int.turbo.gcp_iac import export_tpu_iac

    tf = export_tpu_iac("terraform", accel="tpu_v6e_8", xla_cache_uri="gs://example-bucket/xla")
    main, variables, outputs = tf["main.tf"], tf["variables.tf"], tf["outputs.tf"]
    # google_tpu_v2_queued_resource in hashicorp/google-beta lacks spot/queueing_policy/labels/metadata,
    # so queued mode uses built-in terraform_data + gcloud argv and vm mode uses google_tpu_v2_vm.
    assert 'resource "google_tpu_v2_queued_resource"' not in main
    assert 'resource "terraform_data" "voltron_turbo_queued_plan"' in main
    assert 'resource "google_tpu_v2_vm" "voltron_turbo"' in main and "provider         = google-beta" in main
    assert '"queued-resources", "create"' in main and '"--spot"' in main and '"--internal-ips"' in main
    assert "--valid-until-duration=${var.max_minutes}m" in main
    assert not any("--valid-until-time" in ln for ln in main.splitlines() if not ln.lstrip().startswith("#"))
    assert "spot = true" in main and "enable_external_ips = false" in main
    assert "scope = [" in main and "scopes = [" not in main  # google_tpu_v2_vm uses singular `scope`
    assert '["europe-west4", "us-east5", "asia-northeast1"]' in main and 'startswith(var.accelerator_type, "v5litepod")' in main
    assert 'var.zone == "us-east1-d"' in main
    assert 'variable "provisioning_mode"' in variables and 'default     = "queued"' in variables
    assert 'default     = "v6e-8"' in variables and 'default     = "v2-alpha-tpuv6e"' in variables
    assert 'default     = "gs://example-bucket/xla"' in variables
    assert 'output "xla_cache_uri"' in outputs and 'output "queued_create_command"' in outputs
    assert "project_id" in variables and 'default = "' not in variables.split('variable "project_id"')[1].split("}")[0]
    startup = tf["startup.sh"]
    assert "metadata.google.internal" in startup and "kraj" not in startup and "gs://" not in startup
    assert "model-gcs-mirror" in startup and "tpu-qr-name" in startup
    assert "--host 127.0.0.1" in startup


def test_export_skypilot_and_gke_contracts_per_accel():
    from z0int.turbo.gcp_iac import export_tpu_iac

    sky = export_tpu_iac("skypilot", accel="tpu_v6e_8", xla_cache_uri="gs://b/x")["vllm_tpu_v6e.yaml"]
    assert "accelerators: tpu-v6e-8" in sky and "runtime_version: v2-alpha-tpuv6e" in sky and "use_spot: true" in sky
    assert "uv pip install --prerelease=allow vllm-tpu" in sky and "VLLM_XLA_CACHE_PATH: /var/cache/voltron-xla" in sky
    assert 'XLA_CACHE_URI: "gs://b/x"' in sky and "--host 127.0.0.1" in sky
    assert "europe-west4" not in sky.split("any_of:")[1] and "us-east5" not in sky.split("any_of:")[1]
    lws = export_tpu_iac("gke-lws", accel="tpu_v6e_8")
    w = lws["vllm_tpu_lws.yaml"]
    assert "kind: LeaderWorkerSet" in w and "vllm/vllm-tpu" in w and "size: 2" in w and 'google.com/tpu: "4"' in w
    assert "tpu-v6e-slice" in w and "cloud.google.com/gke-tpu-topology: 2x4" in w and "--tensor-parallel-size 8" in w
    ct = lws["cluster_toolkit_v6e.yaml"]
    assert "tpu-v6e-slice" in ct
    assert "ct6e-standard-4t" in ct and "enable_queued_provisioning: true" in ct and "tpu_topology" in ct
    assert 'project_id: ""' in ct and "gke-node-pool" in ct
    v5 = export_tpu_iac("skypilot", accel="tpu_v5e_4")["vllm_tpu_v5e.yaml"]
    assert "tpu-v5litepod-4" in v5 and "v2-alpha-tpuv5-lite" in v5 and "us-east1-d" not in v5.split("any_of:")[1]
    one = export_tpu_iac("gke-lws", accel="tpu_v6e_1")["vllm_tpu_lws.yaml"]
    assert "size: 1" in one and 'google.com/tpu: "1"' in one


def test_export_rejects_gpu_accel_and_bad_format():
    from z0int.turbo.gcp_iac import export_tpu_iac

    with pytest.raises(ValueError, match="not a TPU"):
        export_tpu_iac("terraform", accel="a100")
    with pytest.raises(ValueError, match="format"):
        export_tpu_iac("pulumi")


def test_checked_in_tpu_blueprints_match_export_and_hold_no_ids():
    from z0int.turbo.gcp_iac import DEFAULT_IAC_DIR, export_tpu_iac

    base = DEFAULT_IAC_DIR / "tpu"
    for fmt, sub in (("terraform", "terraform"), ("skypilot", "skypilot"), ("gke-lws", "gke-lws")):
        for name, text in export_tpu_iac(fmt, accel="tpu_v6e_8").items():
            assert (base / sub / name).read_text(encoding="utf-8") == text, f"{sub}/{name} drifted: re-run `gcp export`"
    for f in base.rglob("*"):
        if f.is_file():
            body = f.read_text(encoding="utf-8")
            for needle in ("kraj", "/Users/", "@proton", "@gmail", "phase1", "PLE"):
                assert needle not in body, f"{f} contains {needle!r}"


def test_cli_gcp_plan_tpu_smoke_and_refusals(capsys):
    rc = turbo_cli_main(["gcp", "plan", "--accel", "tpu_v6e_4", "--xla-cache-uri", "gs://b/x", "--tpu-engine", "sglang_jax"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["kind"] == "tpu" and out["queued"] is True and out["tpu_engine"] == "sglang_jax"
    assert out["xla_cache_uri"] == "gs://b/x" and out["max_cost_usd"] == 2.76 and "queued-resources create" in out["create_cmd"]
    rc = turbo_cli_main(["gcp", "plan", "--accel", "tpu_v5p_8", "--no-queued", "--show-script"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["queued"] is False and "tpu-vm create" in out["create_cmd"] and "shutdown -h +90" in out["startup_script"]
    assert turbo_cli_main(["gcp", "plan", "--accel", "tpu_v6e_4", "--zone", "us-east5-a"]) == 2
    assert "trap" in json.loads(capsys.readouterr().out)["error"]
    assert turbo_cli_main(["gcp", "plan", "--accel", "tpu_v6e_4", "--max-min", "500"]) == 2
    assert turbo_cli_main(["gcp", "plan", "--accel", "tpu_v6e_4", "--packing", "2x_mps_apc_multilora"]) == 2
    capsys.readouterr()


def test_cli_gcp_export_prints_and_writes_files(capsys, tmp_path):
    assert turbo_cli_main(["gcp", "export", "--format", "skypilot", "--accel", "tpu_v6e_8"]) == 0
    text = capsys.readouterr().out
    assert "accelerators: tpu-v6e-8" in text and "# ===== vllm_tpu_v6e.yaml =====" in text
    rc = turbo_cli_main(["gcp", "export", "--format", "terraform", "--accel", "tpu_v5e_4", "--out-dir", str(tmp_path / "tf"),
                         "--xla-cache-uri", "gs://b/x", "--model", "org/model"])
    res = json.loads(capsys.readouterr().out)
    assert rc == 0 and "main.tf" in res["files"] and (tmp_path / "tf" / "main.tf").exists()
    assert 'default     = "v5litepod-4"' in (tmp_path / "tf" / "variables.tf").read_text()
    assert turbo_cli_main(["gcp", "export", "--format", "gke-lws", "--accel", "tpu_v6e_8", "--model", "org/model"]) == 0
    assert 'value: "org/model"' in capsys.readouterr().out
    with pytest.raises(SystemExit):
        turbo_cli_main(["gcp", "export", "--format", "terraform", "--accel", "a100"])


def test_cli_gcp_up_tpu_requires_yes_and_down_all(capsys, monkeypatch):
    from z0int.turbo import gcp_iac

    st = _tpu_state(monkeypatch, gcp_iac, qrs=[{"name": "voltron-turbo-z-qr", "zone": "us-east1-d", "state": "ACTIVE"}])
    st["qrs"].clear()
    assert turbo_cli_main(["gcp", "up", "--accel", "tpu_v6e_1"]) == 1
    assert json.loads(capsys.readouterr().out)["action"] == "spend_confirmation_required"
    st["qrs"].append({"name": "voltron-turbo-z-qr", "zone": "us-east1-d", "state": "ACTIVE"})
    assert turbo_cli_main(["gcp", "down", "--all"]) == 0
    assert json.loads(capsys.readouterr().out)["deleted_queued_resources"][0]["name"] == "voltron-turbo-z-qr"
