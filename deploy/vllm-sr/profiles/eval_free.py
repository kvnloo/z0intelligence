#!/usr/bin/env python3
"""Rank free models for router profiles: accuracy, reliability, TTFT, decode speed, per task family.

Run under dsh-env-exec with the provider keys. One worker per model, tasks sequential with a per-provider
gap that stays inside published RPM. Appends every call to results.jsonl (resumable: done calls skip).
Usage: eval_free.py [--repeats 2] [--only provider/model,...]
"""
import argparse, json, os, ssl, threading, time, urllib.request
from pathlib import Path

from tasks import TASKS
import sr_providers as sp

HERE = Path(__file__).resolve().parent
CTX = ssl.create_default_context()
BASES = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", 2.5),
    "cerebras": ("https://api.cerebras.ai/v1", "CEREBRAS_API_KEY", 1.0),
    "nvidia": ("https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY", 2.0),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", 4.0),
    # default/t_62777d2b: the six free hosts. Gap = Boat's per-provider spacing (sr_providers.PROVIDERS); Vercel and Nous
    # are credit-bearing, so call() refuses them unless a fresh catalog read listed the model at $0.
    **{k: (v["base"], v["env"], v["gap"]) for k, v in sp.PROVIDERS.items()},
    # end-to-end through the deployed router's virtual models (no key; the router holds them)
    "router": (os.environ.get("VSR_URL", "http://<private:lan-ipv4>:8899/v1"), "VSR_KEY", 3.0),
}
MODELS = [
    "groq/openai/gpt-oss-120b", "groq/openai/gpt-oss-20b", "groq/qwen/qwen3.8-27b",
    "cerebras/gpt-oss-120b", "cerebras/qwen-3.8-27b",
    "nvidia/deepseek-ai/deepseek-v4.1-flash", "nvidia/minimaxai/minimax-m3.1-flash",
    "nvidia/moonshotai/kimi-k2.6", "nvidia/mistralai/mistral-large-4-1t-a52b", "nvidia/nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/nvidia/nemotron-3-super-120b-a12b", "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b", "nvidia/z-ai/glm-5.3-flash",
    "nvidia/stepfun-ai/step-5-preview",
    "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free",     "openrouter/thinkingmachines/inkling:free", "openrouter/dots-studio/dots-3-note-preview:free",
    "openrouter/xingchen-agi/xing4.0-29b-a4b:free", "openrouter/nvidia/nemotron-3.5-super-vl:free",
    # $0 SKUs seen in the 2026-12-06 catalogs (more arrive through Boat's discovery, not this list)
    "vercel/nvidia/nemotron-3.5-lightning-free", "vercel/recursive/flint-v1.1",
    "nous/upstage/solar-mini-4-5:free", "opencode/deepseek-v4.1-flash-free",
]
# Owner rule O19: no Google/Gemini model or key in sr:free evals. `gemma` rows were dropped with the Gemini ones.
LOCK = threading.Lock()


def call(provider, model, prompt, timeout=180):
    base, env, _ = BASES[provider]
    if sp.GOOGLE.search(model) or sp.GOOGLE.search(provider):
        raise PermissionError("Google/Gemini models are banned from sr:free evals (owner rule O19)")
    if provider in sp.GUARDED and not sp.free_proven(provider, model):
        raise PermissionError(f"{provider}/{model} has no fresh $0 catalog proof; refusing to spend credit")
    base = sp.resolve_base(base)
    if base is None:
        raise PermissionError(f"{provider}: base URL needs CLOUDFLARE_ACCOUNT_ID")
    key = sp.api_key(env)
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": True,
            "max_tokens": 4096, "temperature": 0}
    if provider in sp.GUARDED:
        body["stream_options"] = {"include_usage": True}  # usage.cost arrives in the last chunk: the paid-call tripwire
    if provider == "openrouter":
        body["provider"] = {"max_price": {"prompt": 0, "completion": 0, "request": 0}, "allow_fallbacks": False}
    req = urllib.request.Request(base + "/chat/completions", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "z0int-vllm-sr-eval/1",
                                          **({"Authorization": f"Bearer {key}"} if key else {})})
    t0 = time.time(); ttft = None; text = []; reasoning_chars = 0; usage = None
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                ev = json.loads(data)
            except ValueError:
                continue
            usage = ev.get("usage") or usage
            for ch in ev.get("choices") or []:
                d = ch.get("delta") or {}
                piece = d.get("content") or ""
                rpiece = d.get("reasoning") or d.get("reasoning_content") or ""
                if (piece or rpiece) and ttft is None:
                    ttft = time.time() - t0
                text.append(piece); reasoning_chars += len(rpiece)
    total = time.time() - t0
    if provider in sp.GUARDED and sp.paid_usage({"usage": usage}):
        raise PermissionError(f"{provider}/{model} billed usage.cost > 0; stopped")
    out = "".join(text)
    return {"ttft_s": ttft, "total_s": total, "text": out, "reasoning_chars": reasoning_chars, "usage": usage}


def worker(spec, repeats, results_path, done):
    provider, model = spec.split("/", 1)
    gap = BASES[provider][2]
    for rep in range(repeats):
        for task in TASKS:
            key = (spec, task["id"], rep)
            if key in done:
                continue
            row = {"model": spec, "provider": provider, "task": task["id"], "family": task["family"], "rep": rep,
                   "at": time.time()}
            try:
                r = call(provider, model, task["prompt"])
                row.update({k: r[k] for k in ("ttft_s", "total_s", "reasoning_chars", "usage")})
                row["out_chars"] = len(r["text"])
                row["ok"] = bool(r["text"].strip())
                try:
                    row["correct"] = bool(task["grade"](r["text"]))
                except Exception:
                    row["correct"] = False
                row["sample"] = r["text"][:300]
            except Exception as e:
                code = getattr(e, "code", None)
                row.update({"ok": False, "correct": False, "error": f"{type(e).__name__} {code or ''} {str(e)[:120]}"})
                if code == 429:
                    time.sleep(gap * 6)
            with LOCK, open(results_path, "a") as f:
                f.write(json.dumps(row) + "\n")
            time.sleep(gap)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default=str(HERE / "results.jsonl"))
    a = ap.parse_args()
    models = a.only.split(",") if a.only else MODELS
    done = set()
    if Path(a.out).exists():
        for l in open(a.out):
            r = json.loads(l)
            if r.get("ok") or "error" not in r or "429" not in r.get("error", ""):
                done.add((r["model"], r["task"], r["rep"]))
    threads = [threading.Thread(target=worker, args=(m, a.repeats, a.out, done)) for m in models]
    for t in threads: t.start()
    for t in threads: t.join()


if __name__ == "__main__":
    main()
