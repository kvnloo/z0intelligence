"""Tests for z0int.voltron_server.blast_verify and MCP `voltron_blast_verify` dispatch.

Execution is never mocked: every candidate runs as real Python in an isolated subprocess
against a real verifier. The only stand-in is the LLM HTTP server.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from z0int.voltron_server import blast_verify as bv
from z0int.voltron_server.mcp_server import TOOLS, VoltronMcpDispatcher


def fence(code: str) -> str:
    return "```python\n" + code.strip() + "\n```"


class StubLLM:
    """Real HTTP server speaking /v1/chat/completions."""

    def __init__(self, script, delay_s: float = 0.0):
        self.requests: list[dict] = []
        self.script = script
        self.delay_s = delay_s
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with lock:
                    idx = len(stub.requests)
                    stub.requests.append(body)
                if stub.delay_s:
                    time.sleep(stub.delay_s)
                texts = stub.script(body, idx)
                out = json.dumps({
                    "model": body["model"],
                    "choices": [{"index": i, "message": {"role": "assistant", "content": t}}
                                for i, t in enumerate(texts)],
                    "usage": {"completion_tokens": 10 * len(texts)},
                }).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                except OSError:
                    pass

        lock = threading.Lock()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)


@pytest.fixture
def stub_factory():
    made = []

    def make(script, delay_s=0.0):
        s = StubLLM(script, delay_s)
        made.append(s)
        return s

    yield make
    for s in made:
        s.close()


@pytest.fixture(autouse=True)
def _clean_cache():
    bv.clear_cache()
    yield
    bv.clear_cache()


LIS_VERIFIER = r'''
import random
def _oracle(a):
    best = [1] * len(a)
    for i in range(len(a)):
        for j in range(i):
            if a[j] < a[i]:
                best[i] = max(best[i], best[j] + 1)
    return max(best, default=0)

def verify(ns):
    f = ns.get("lis")
    if not callable(f):
        return False, "no lis()"
    rng = random.Random(7)
    cases = [[], [5], [2, 2, 2], [3, 1, 2]] + [[rng.randint(-5, 5) for _ in range(rng.randint(0, 12))] for _ in range(300)]
    for a in cases:
        got = f(list(a))
        if got != _oracle(a):
            return False, f"lis({a})={got} want {_oracle(a)}"
    return True, "300 random + 4 edge cases"
'''

LIS_GOOD = '''
import bisect
def lis(a):
    tails = []
    for x in a:
        i = bisect.bisect_left(tails, x)
        if i == len(tails):
            tails.append(x)
        else:
            tails[i] = x
    return len(tails)
'''

LIS_BUGGY = LIS_GOOD.replace("bisect_left", "bisect_right")

MAXSUB_CE_VERIFIER = r'''
def _target(a):
    best = cur = 0
    for x in a:
        cur = max(0, cur + x)
        best = max(best, cur)
    return best

def _oracle(a):
    return max(sum(a[i:j]) for i in range(len(a)) for j in range(i + 1, len(a) + 1))

def verify(ns):
    a = ns["counterexample"]()
    if isinstance(a, tuple) and len(a) == 1:
        a = a[0]
    a = list(a)
    if not a or len(a) > 50 or not all(isinstance(x, int) for x in a):
        return False, "invalid input"
    if _target(a) != _oracle(a):
        return True, f"a={a} target={_target(a)} oracle={_oracle(a)}"
    return False, f"agree on {a}"
'''


def test_extract_code_fenced_and_think_stripped():
    text = "<think>```python\nbroken(\n```</think>Here:\n```python\ndef f():\n    return 1\n```\nbye"
    assert bv.extract_code(text) == "def f():\n    return 1"


def test_extract_code_unterminated_fence_from_max_tokens():
    assert bv.extract_code("```python\ndef f(x):\n    return x + 1\n") == "def f(x):\n    return x + 1"


def test_extract_code_rejects_prose_and_syntax_errors():
    assert bv.extract_code("I think the answer is to loop over it.") is None
    assert bv.extract_code("```python\ndef f(:\n```") is None
    assert bv.extract_code("") is None


def test_dedup_ignores_comments_docstrings_and_formatting():
    a = 'def f(x):\n    """doc"""\n    return x+1  # inc\n'
    b = "def f(x):\n\n    return (x + 1)\n"
    assert bv.code_key(a) == bv.code_key(b)
    assert bv.code_key(a) != bv.code_key("def f(x):\n    return x + 2\n")


def test_run_candidate_real_witness_passes():
    r = bv.run_candidate(LIS_GOOD, LIS_VERIFIER, timeout_s=5)
    assert r["status"] == "pass" and r["ok"] is True
    assert "300 random" in r["detail"]


def test_run_candidate_subtle_bug_fails_with_concrete_input():
    r = bv.run_candidate(LIS_BUGGY, LIS_VERIFIER, timeout_s=5)
    assert r["status"] == "fail" and r["ok"] is False
    assert r["detail"].startswith("lis([2, 2, 2])=3 want 1")


def test_run_candidate_timeout_kills_infinite_loop():
    t0 = time.perf_counter()
    r = bv.run_candidate("def lis(a):\n    while True:\n        pass\n", LIS_VERIFIER, timeout_s=0.5)
    assert r["status"] == "timeout" and not r["ok"]
    assert time.perf_counter() - t0 < 2.0


def test_run_candidate_timeout_kills_child_processes_too():
    code = "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\ndef lis(a):\n    while True: pass\n"
    t0 = time.perf_counter()
    r = bv.run_candidate(code, LIS_VERIFIER, timeout_s=0.5)
    assert r["status"] == "timeout"
    assert time.perf_counter() - t0 < 2.0


def test_run_candidate_crash_and_exit_are_failures():
    assert bv.run_candidate("import os\nos._exit(0)\n", LIS_VERIFIER, 3)["status"] == "crash"
    assert bv.run_candidate("raise SystemExit(0)\n", LIS_VERIFIER, 3)["status"] == "fail"
    assert bv.run_candidate("def lis(a): return 1/0\n", LIS_VERIFIER, 3)["detail"].startswith("ZeroDivisionError")


def test_run_candidate_cannot_forge_pass_by_printing():
    forged = 'print("\\n@@BV0000000000000000@@{\\"ok\\": true, \\"detail\\": \\"x\\"}")\ndef lis(a): return 0\n'
    r = bv.run_candidate(forged, LIS_VERIFIER, 3)
    assert r["ok"] is False and r["status"] == "fail"


def test_run_candidate_runs_in_isolated_temp_cwd():
    code = "import os\nCWD = os.getcwd()\n"
    ver = "import os\ndef verify(ns):\n    return os.path.basename(ns['CWD']).startswith('bv_'), ns['CWD']\n"
    r = bv.run_candidate(code, ver, 3)
    assert r["ok"], r


def test_real_counterexample_discovery():
    wrong = "def counterexample():\n    return [1, 2, 3]\n"
    right = "def counterexample():\n    return [-3, -1, -2]\n"
    assert bv.run_candidate(wrong, MAXSUB_CE_VERIFIER, 3)["ok"] is False
    r = bv.run_candidate(right, MAXSUB_CE_VERIFIER, 3)
    assert r["ok"] is True and "target=0 oracle=-1" in r["detail"]


def test_blast_verify_finds_witness_among_wrong_candidates(stub_factory):
    def script(body, i):
        k = body["n"]
        texts = [fence(LIS_BUGGY), "no code here", fence("def lis(a): return len(set(a))")] * k
        texts = texts[:k]
        if i == 2:
            texts[-1] = fence(LIS_GOOD)
        return texts

    s = stub_factory(script)
    pkt = bv.blast_verify("Write lis(a): length of the longest strictly increasing subsequence.",
                          LIS_VERIFIER, n_trials=64, backend_url=s.url, model_id="voltron-1.3-mini",
                          timeout_s=20, chunk_size=16, return_trace=True)
    assert pkt["status"] == "verified"
    assert "bisect_left" in pkt["witness_or_counterexample"]
    assert pkt["n_passed"] >= 1 and pkt["n_unique"] >= 3
    assert bv.packet_tokens({k: v for k, v in pkt.items() if k != "_trace"}) <= bv.PACKET_TOKEN_CAP
    assert sorted(r["n"] for r in s.requests) == [16, 16, 16, 16]
    assert all(r["chat_template_kwargs"] == {"enable_thinking": False} for r in s.requests)
    assert len({r["seed"] for r in s.requests}) == 4


def test_blast_verify_counterexample_mode(stub_factory):
    cands = ["def counterexample():\n    return [1, 2]\n", "def counterexample():\n    return [4, -1, 5]\n",
             "def counterexample():\n    return [-7]\n"]
    s = stub_factory(lambda body, i: [fence(cands[j % 3]) for j in range(body["n"])])
    pkt = bv.blast_verify("TARGET: max subarray sum (Kadane with reset to 0). Return a list of ints.",
                          MAXSUB_CE_VERIFIER, n_trials=16, mode="counterexample", backend_url=s.url, timeout_s=20)
    assert pkt["status"] == "verified"
    assert "-7" in pkt["witness_or_counterexample"] and "oracle=-7" in pkt["detail"]
    assert pkt["n_unique"] == 3


def test_short_circuit_kills_slow_candidates(stub_factory):
    slow = "import time\ntime.sleep(20)\ndef lis(a): return 0\n"
    texts = [fence(slow + f"\nX{j} = {j}") for j in range(15)] + [fence(LIS_GOOD)]
    s = stub_factory(lambda body, i: texts[: body["n"]])
    t0 = time.perf_counter()
    pkt = bv.blast_verify("lis spec", LIS_VERIFIER, n_trials=16, backend_url=s.url, timeout_s=30,
                          exec_timeout_s=25, chunk_size=16, exec_workers=16)
    assert pkt["status"] == "verified"
    assert time.perf_counter() - t0 < 5.0
    assert pkt["n_executed"] == 1


def test_exhausted_returns_fail_hint_and_is_not_cached(stub_factory):
    s = stub_factory(lambda body, i: [fence(LIS_BUGGY)] * body["n"])
    pkt = bv.blast_verify("lis spec", LIS_VERIFIER, n_trials=32, backend_url=s.url, timeout_s=20)
    assert pkt["status"] == "exhausted"
    assert pkt["n_generated"] == 32 and pkt["n_unique"] == 1 and pkt["n_passed"] == 0
    assert "lis([2, 2, 2])" in pkt["fail_hint"]
    assert bv.cache_size() == 0


def test_verified_result_cached_and_reverified(stub_factory):
    s = stub_factory(lambda body, i: [fence(LIS_GOOD)] * body["n"])
    p1 = bv.blast_verify("lis spec", LIS_VERIFIER, n_trials=16, backend_url=s.url, timeout_s=20)
    assert p1["status"] == "verified" and bv.cache_size() == 1
    n_req = len(s.requests)
    p2 = bv.blast_verify("lis spec", LIS_VERIFIER, n_trials=16, backend_url=s.url, timeout_s=20)
    assert p2["status"] == "verified" and p2.get("cached") is True
    assert len(s.requests) == n_req
    stricter = LIS_VERIFIER.replace('return True, "300', 'return False, "300')
    p3 = bv.blast_verify("lis spec", stricter, n_trials=16, backend_url=s.url, timeout_s=20)
    assert p3["status"] == "exhausted" and len(s.requests) > n_req


def test_no_candidates_and_backend_down_and_timeout(stub_factory):
    s_prose = stub_factory(lambda body, i: ["Sure! Here is my reasoning."] * body["n"])
    pkt = bv.blast_verify("lis spec", LIS_VERIFIER, n_trials=16, backend_url=s_prose.url, timeout_s=20)
    assert pkt["status"] == "no_candidates" and pkt["n_unique"] == 0

    pkt_err = bv.blast_verify("lis spec", LIS_VERIFIER, n_trials=16, backend_url="http://127.0.0.1:9/v1", timeout_s=5)
    assert pkt_err["status"] == "error" and pkt_err["n_generated"] == 0

    s_slow = stub_factory(lambda body, i: [fence(LIS_GOOD)] * body["n"], delay_s=3.0)
    pkt_to = bv.blast_verify("lis spec", LIS_VERIFIER, n_trials=16, backend_url=s_slow.url, timeout_s=1.0)
    assert pkt_to["status"] == "timeout"


def test_packet_cap_and_guards(stub_factory):
    filler = "\n".join(f"CONST_{i} = {i} * {i} + {i}" for i in range(400))
    big = LIS_GOOD + "\n" + filler
    ver = LIS_VERIFIER.replace('return True, "300 random + 4 edge cases"', 'return True, "ok " * 500')
    s = stub_factory(lambda body, i: [fence(big)] * body["n"])
    pkt = bv.blast_verify("lis spec", ver, n_trials=16, backend_url=s.url, timeout_s=20)
    assert pkt["status"] == "verified"
    assert bv.packet_tokens(pkt) <= bv.PACKET_TOKEN_CAP

    with pytest.raises(ValueError, match="banned"):
        bv.blast_verify("x", LIS_VERIFIER, enable_thinking=True)
    with pytest.raises(ValueError):
        bv.blast_verify("x", LIS_VERIFIER, mode="vote")
    with pytest.raises(ValueError):
        bv.blast_verify("x", "def check(ns): return True")
    with pytest.raises(ValueError):
        bv.blast_verify("x", LIS_VERIFIER, n_trials=0)


def test_mcp_dispatch_voltron_blast_verify(stub_factory):
    tool_names = [t["name"] for t in TOOLS]
    assert "voltron_blast_verify" in tool_names
    assert len(tool_names) == 8

    s = stub_factory(lambda body, i: [fence(LIS_BUGGY)] * (body["n"] - 1) + [fence(LIS_GOOD)])
    disp = VoltronMcpDispatcher(base_url=s.url.removesuffix("/v1"), cache_db=":memory:", registry_db=":memory:")
    resp = disp.handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {
            "name": "voltron_blast_verify",
            "arguments": {
                "context_spec": "Write lis(a).",
                "verifier_code": LIS_VERIFIER,
                "n_trials": 16,
                "chunk_size": 16,
                "timeout_s": 20.0,
            },
        },
    })
    assert resp is not None and resp["result"]["isError"] is False
    pkt = json.loads(resp["result"]["content"][0]["text"])
    assert pkt["status"] == "verified"
    assert "bisect_left" in pkt["witness_or_counterexample"]

    bad = disp.handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {
            "name": "voltron_blast_verify",
            "arguments": {
                "context_spec": "Write lis(a).",
                "verifier_code": LIS_VERIFIER,
                "enable_thinking": True,
            },
        },
    })
    assert bad is not None and bad["result"]["isError"] is True
    assert "banned" in bad["result"]["content"][0]["text"]


def _live_url():
    url = os.environ.get("BV_LIVE_URL")
    if not url:
        return None
    try:
        with urllib.request.urlopen(url.rstrip("/").removesuffix("/v1") + "/health", timeout=10) as r:
            r.read()
        return url
    except OSError:
        return None


@pytest.mark.skipif(_live_url() is None, reason="set BV_LIVE_URL to a live Voltron backend")
def test_live_backend_lis():
    pkt = bv.blast_verify(
        "Write a Python function lis(a) that returns the length of the longest strictly increasing "
        "subsequence of the list of ints a (0 for an empty list).",
        LIS_VERIFIER, n_trials=16, backend_url=_live_url(), timeout_s=60, max_tokens=256)
    assert pkt["status"] in ("verified", "exhausted", "no_candidates")
    assert pkt["n_generated"] > 0
    assert bv.packet_tokens(pkt) <= bv.PACKET_TOKEN_CAP
