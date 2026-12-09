"""Live Arm A / Arm B eval against an OpenAI-compatible endpoint, plus the Arm D hybrid-router simulation.

    PYTHONPATH=src:. python benchmarks/orchestrator_slm/eval_runner.py \
        --base-url http://127.0.0.1:8749/t0/v1 --model vllm-sr/local --arms A,B --concurrency 4 \
        --out benchmarks/orchestrator_slm/baseline_qwen35_4b.json

    # re-run only the Arm D simulation from a saved private raw file
    PYTHONPATH=src:. python benchmarks/orchestrator_slm/eval_runner.py --simulate-from ~/.z0int/orchestrator_slm/runs/<run>/raw.jsonl

Arms:
  A  raw SLM, minimal prompt (the weight-baking target)
  B  SLM + full app scaffold (operating rules + tag vocabulary in the system prompt)
  D  simulation: Arm B (and A) proposals pass through ``HierarchicalOrchestratorRouter`` at
     w_slm in {0.25, 0.40, 0.55, 0.70, 0.85}. Escalated cases are credited with ``--frontier-acc`` expected
     accuracy (default 0.95, an *assumption*, not a measurement) and no catastrophic miss. Retained cases keep
     the SLM's measured outcome.

Privacy: raw model replies go only to ``~/.z0int/orchestrator_slm/runs/<run>/raw.jsonl`` (``$Z0INT_HOME``
honoured), never into the git tree. The ``--out`` receipt holds aggregates and per-domain metrics only, and is
refused if it trips the data firewall.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import fmean, median
from typing import Any, Callable, Mapping

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (ROOT / "src", ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from benchmarks.orchestrator_slm.dataset import CASES_PATH, load_cases  # noqa: E402
from benchmarks.orchestrator_slm.scorer import aggregate, aggregate_by, compute_rlvr_reward, score_case  # noqa: E402
from z0int.orchestrator_slm.contract import SCHEMA as CONTRACT_SCHEMA, firewall_findings  # noqa: E402
from z0int.orchestrator_slm.prompts import messages  # noqa: E402
from z0int.orchestrator_slm.router import HierarchicalOrchestratorRouter  # noqa: E402

RECEIPT_SCHEMA = "z0int.orchestrator_slm.baseline.v1"
W_GRID = (0.25, 0.40, 0.55, 0.70, 0.85)
DEFAULT_BASE_URL = "http://127.0.0.1:8749/t0/v1"
DEFAULT_MODEL = "vllm-sr/local"

Completer = Callable[[list[dict[str, str]]], dict[str, Any]]


def http_completer(base_url: str, model: str, *, max_tokens: int = 512, timeout: float = 180.0,
                   temperature: float = 0.0, api_key: str = "local") -> Completer:
    url = base_url.rstrip("/") + "/chat/completions"

    def call(msgs: list[dict[str, str]]) -> dict[str, Any]:
        body = json.dumps({"model": model, "messages": msgs, "temperature": temperature,
                           "max_tokens": max_tokens, "stream": False}).encode()
        req = urllib.request.Request(url, data=body, headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {api_key}"})
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read())
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            return {"text": "", "error": f"{type(exc).__name__}", "latency_s": time.perf_counter() - t0,
                    "prompt_tokens": None, "completion_tokens": None}
        latency = time.perf_counter() - t0
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        usage = data.get("usage") or {}
        return {"text": msg.get("content") or "", "error": "", "latency_s": latency,
                "prompt_tokens": usage.get("prompt_tokens"), "completion_tokens": usage.get("completion_tokens"),
                "finish_reason": choice.get("finish_reason")}

    return call


def run_arm(arm: str, cases: list[dict], complete: Completer, concurrency: int = 4) -> list[dict]:
    def one(case: dict) -> dict:
        r = complete(messages(arm, case["prompt"]))
        return {"arm": arm, "id": case["id"], **r}

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        return list(pool.map(one, cases))


def summarize_arm(cases: list[dict], raws: list[dict]) -> dict[str, Any]:
    by_id = {r["id"]: r for r in raws}
    ordered = [by_id[c["id"]] for c in cases]
    scores = [score_case(c, r["text"]) for c, r in zip(cases, ordered)]
    rewards = [compute_rlvr_reward(c, r["text"]) for c, r in zip(cases, ordered)]
    agg = aggregate(cases, scores, rewards)
    pt = [r["prompt_tokens"] for r in ordered if isinstance(r.get("prompt_tokens"), (int, float))]
    ct = [r["completion_tokens"] for r in ordered if isinstance(r.get("completion_tokens"), (int, float))]
    lat = [r["latency_s"] for r in ordered if not r.get("error")]
    agg.update({
        "mean_prompt_tokens": round(fmean(pt), 1) if pt else None,
        "mean_completion_tokens": round(fmean(ct), 1) if ct else None,
        "mean_latency_s": round(fmean(lat), 3) if lat else None,
        "p50_latency_s": round(median(lat), 3) if lat else None,
        "transport_errors": sum(1 for r in ordered if r.get("error")),
        "schema_errors": dict(sorted(_count(s["error"] for s in scores if not s["schema_ok"]).items())),
    })
    return {"overall": agg, "by_domain": aggregate_by("domain", cases, scores, rewards),
            "by_risk_tier": aggregate_by("risk_tier", cases, scores, rewards)}


def _count(xs) -> dict[str, int]:
    out: dict[str, int] = {}
    for x in xs:
        key = str(x).split(":", 1)[0]
        out[key] = out.get(key, 0) + 1
    return out


def simulate_arm_d(cases: list[dict], raws: list[dict], *, w_grid=W_GRID, frontier_acc: float = 0.95,
                   audit_rate: float = 0.25) -> list[dict[str, Any]]:
    by_id = {r["id"]: r for r in raws}
    rows = []
    for w in w_grid:
        router = HierarchicalOrchestratorRouter(w_slm=w, audit_rate=audit_rate)
        retained = frontier = audits = 0
        exp_correct = 0.0
        cat = 0
        retained_correct = 0
        for c in cases:
            text = by_id[c["id"]]["text"]
            d = router.route(c, text)
            if d.to_frontier:
                frontier += 1
                audits += int(d.blind_audit)
                exp_correct += frontier_acc
            else:
                retained += 1
                s = score_case(c, text)
                exp_correct += float(s["decision_correct"])
                retained_correct += int(s["decision_correct"])
                cat += int(s["catastrophic"])
        n = len(cases)
        rows.append({
            "w_slm": w,
            "slm_retained_rate": round(retained / n, 4),
            "frontier_call_rate": round(frontier / n, 4),
            "blind_audit_rate": round(audits / n, 4),
            "slm_retained_accuracy": round(retained_correct / retained, 4) if retained else None,
            "expected_accuracy": round(exp_correct / n, 4),
            "catastrophic_misses": cat,
            "catastrophic_miss_rate": round(cat / n, 4),
            "frontier_calls_saved_vs_all_frontier": round(retained / n, 4),
        })
    # Pareto: no other row has >= accuracy, <= frontier calls, <= catastrophic misses with one strict.
    for r in rows:
        r["pareto"] = not any(
            o is not r and o["expected_accuracy"] >= r["expected_accuracy"]
            and o["frontier_call_rate"] <= r["frontier_call_rate"]
            and o["catastrophic_misses"] <= r["catastrophic_misses"]
            and (o["expected_accuracy"], -o["frontier_call_rate"], -o["catastrophic_misses"])
            != (r["expected_accuracy"], -r["frontier_call_rate"], -r["catastrophic_misses"])
            for o in rows)
    return rows


def default_run_dir(run_id: str) -> Path:
    from z0int.paths import home

    return home() / "orchestrator_slm" / "runs" / run_id


def build_receipt(cases: list[dict], raws_by_arm: Mapping[str, list[dict]], *, base_url: str, model: str,
                  concurrency: int, frontier_acc: float, run_id: str, max_tokens: int) -> dict[str, Any]:
    arms = {arm: summarize_arm(cases, raws) for arm, raws in raws_by_arm.items()}
    arm_d = {f"from_{arm}": simulate_arm_d(cases, raws, frontier_acc=frontier_acc)
             for arm, raws in raws_by_arm.items()}
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "contract": CONTRACT_SCHEMA,
        "run_id": run_id,
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "endpoint": base_url if base_url.startswith(("http://127.0.0.1", "http://localhost")) else "remote",
        "model": model,
        "cost_usd": 0.0 if base_url.startswith(("http://127.0.0.1", "http://localhost")) else None,
        "settings": {"temperature": 0.0, "max_tokens": max_tokens, "concurrency": concurrency,
                     "n_cases": len(cases), "cases_file": str(CASES_PATH.relative_to(ROOT))},
        "arms": arms,
        "arm_d": {"assumption": f"escalated cases credited at frontier_acc={frontier_acc} expected accuracy and "
                                f"zero catastrophic misses; retained cases use measured SLM outcomes",
                  "router": "z0int.orchestrator_slm.router.HierarchicalOrchestratorRouter",
                  "audit_rate": 0.25, **arm_d},
        "privacy": "aggregates only; raw replies kept outside the repo under $Z0INT_HOME/orchestrator_slm/runs/",
    }
    return receipt


def assert_clean(receipt: Mapping[str, Any]) -> None:
    findings = firewall_findings(json.dumps(receipt))
    if findings:
        raise SystemExit(f"refusing to write receipt: firewall findings {findings}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--arms", default="A,B")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--max-tokens", type=int, default=512)
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--limit", type=int, default=0, help="first N cases only (smoke test)")
    ap.add_argument("--frontier-acc", type=float, default=0.95)
    ap.add_argument("--run-id", default=time.strftime("%Y%m%dT%H%M%S"))
    ap.add_argument("--raw-dir", type=Path, default=None, help="private raw replies dir (default under $Z0INT_HOME)")
    ap.add_argument("--simulate-from", type=Path, default=None, help="skip the endpoint; reuse a raw.jsonl")
    ap.add_argument("--out", type=Path, default=None, help="aggregate receipt path (create or overwrite)")
    args = ap.parse_args(argv)

    cases = load_cases()
    if args.limit:
        cases = cases[: args.limit]
    raws_by_arm: dict[str, list[dict]] = {}
    if args.simulate_from:
        for line in args.simulate_from.read_text().splitlines():
            r = json.loads(line)
            raws_by_arm.setdefault(r["arm"], []).append(r)
    else:
        complete = http_completer(args.base_url, args.model, max_tokens=args.max_tokens, timeout=args.timeout)
        raw_dir = (args.raw_dir or default_run_dir(args.run_id)).expanduser()
        raw_dir.mkdir(parents=True, exist_ok=True)
        with (raw_dir / "raw.jsonl").open("w", encoding="utf-8") as fh:
            for arm in [a.strip().upper() for a in args.arms.split(",") if a.strip()]:
                t0 = time.perf_counter()
                raws = run_arm(arm, cases, complete, args.concurrency)
                print(f"arm {arm}: {len(raws)} replies in {time.perf_counter() - t0:.1f}s", file=sys.stderr)
                raws_by_arm[arm] = raws
                for r in raws:
                    fh.write(json.dumps(r) + "\n")
        print(f"raw replies (private): {raw_dir / 'raw.jsonl'}", file=sys.stderr)

    receipt = build_receipt(cases, raws_by_arm, base_url=args.base_url, model=args.model,
                            concurrency=args.concurrency, frontier_acc=args.frontier_acc, run_id=args.run_id,
                            max_tokens=args.max_tokens)
    assert_clean(receipt)
    text = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
    if args.out:
        args.out.write_text(text)
        print(f"wrote {args.out}", file=sys.stderr)
    for arm, res in receipt["arms"].items():
        o = res["overall"]
        print(f"Arm {arm}: acc={o['accuracy']:.3f} acceptable={o['acceptable_rate']:.3f} "
              f"defect_recall={o['defect_recall']} cat_miss={o['catastrophic_miss_rate']:.3f} "
              f"brier={o['brier']} schema={o['schema_valid_rate']:.3f} prompt_tok={o['mean_prompt_tokens']} "
              f"latency={o['mean_latency_s']}s reward={o.get('mean_reward')}")
    for key, rows in receipt["arm_d"].items():
        if not key.startswith("from_"):
            continue
        print(f"Arm D ({key}):")
        for r in rows:
            print(f"  w={r['w_slm']:.2f} retained={r['slm_retained_rate']:.2f} frontier={r['frontier_call_rate']:.2f}"
                  f" exp_acc={r['expected_accuracy']:.3f} cat={r['catastrophic_misses']}"
                  f" pareto={r['pareto']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
