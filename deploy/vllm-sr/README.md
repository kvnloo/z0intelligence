# Turbo router (vLLM Semantic Router)

Part of turbo mode (RFC #175). Turbo sends independent, tool-free small calls in parallel to the fastest free backends.
The router is the executor: one OpenAI-compatible endpoint, `model: vllm-sr/auto`.
Main agent turns stay on the session's frontier model.

## Files

| File | Role |
|---|---|
| `config.yaml` | Router config: backend pool, `turbo-fanout` decision, and cross-model fallback |
| `chart-local.patch` | Changes to the upstream Helm chart at the pinned commit: image digest pin and memory caps that leave room for the desktop |
| `deploy.sh` | Idempotent deploy to local k3s, namespace `vllm-sr`. Fetches and patches the chart once, gets keys through `dsh-env-exec`, and gates on the Deployment rollout |
| `free_pool.py` | The free pool, all in one file: `probe` (which backends work, how big a prompt) -> `pool.json`; `render` -> `config.yaml`; `pace` (free-pace.timer, every minute) tracks rate limits from router traffic and pulls capped backends |
| `limits.json` | The one rate-limit table: per-model rows (Groq) and per-account buckets (OpenRouter, Kilo, NIM) |
| `sync_boat_pool.py` | Reconciles Boat's verified pool (`srfree/best.json`) with the candidate pool: dry-run diff, rendered + validated candidate config, `--apply` writes repo files only |
| `bench_fanout.py` | Runs N small tasks through the router, first serially, then at concurrency C |

## Backend pool (probed 2026-11-01)

| Model (router name) | TTFT | In pool |
|---|---|---|
| groq-gpt-oss-20b / -120b / qwen3.8-27b | ~0.21 s | yes |
| cerebras-gpt-oss-120b / qwen-3.8-27b | 0.18–0.25 s | yes |
| NVIDIA NIM gpt-oss-20b | 18–29 s | no (too slow); NIM gpt-oss-120b is end-of-life (410) |
| OpenRouter nemotron-3-super:free | — | no: no longer free (404) |
| OpenRouter other `:free` | flaky (403/429/503) | no |
| OpenCode Zen deepseek-v4.1-flash-free | — | no: the API refuses ("free models work in OpenCode only") |

`decision: turbo-fanout` picks a model uniformly at random. On 413, 429 or 5xx it falls back across the other models
(up to 4 attempts), with a per-backend circuit breaker.

## Measured (2026-11-02, small sentiment-classification calls)

| Run | Wall | OK | Peak in flight | Agg. completion tok/s |
|---|---|---|---|---|
| 60 serial | 13.1–18.6 s | 60/60 | 1 | 130–165 |
| 60 at c=20 | 1.19–1.30 s | 60/60 | 20 | ~1,700 |
| 200 at c=50 | 1.18 s | 200/200 | 50 | ~7,600 |

The c=50 run used fallback on 39 calls (Groq returned 429; the calls finished on Cerebras), and no calls failed.
Turbo v1 (PR #176) never ran more than one call at a time; the router fixes that.

## Known router quirks (upstream candidates)

- Cerebras returns a non-OpenAI `time_info` field, and the strict decoder answers 502.
  Workaround: `provider: vllm` with `openai_compat_gateway: true`.
- `vllm-sr serve --target kubernetes` waits with `kubectl wait pod -l ...`. That command can latch onto the outgoing pod
  and block for 600 s. `deploy.sh` cuts it at 180 s and gates on `kubectl rollout status` instead.
- The chart keeps the live ConfigMap unless `configMap.applyValuesRevision` changes.
  `deploy.sh` sets the revision to the config file's hash.

## Free cascade (2026-11-05)

`free_pool.py probe` tests every zero-cost backend (tool call, then 6K/30K/100K-token prompts) into `pool.json`;
`free_pool.py render` writes `config.yaml`. `vllm-sr/free` (= `auto`) tries them most capable first,
`vllm-sr/turbo` fastest first; on 408/413/429/5xx the router moves to the next one (up to the whole pool), and the
circuit breaker skips a backend for 120 s after two failures. Auth/billing failures (401/402/403) are left out of
the pool; rate-limited ones stay in. Re-run probe + render + `deploy.sh` to refresh the pool.

## Not yet

- Pool generated from z0int `/v1/providers` and Kerdoios placement (PLAN P1).
- Turbo runtime (#176) calling this endpoint instead of its per-provider adapters (PLAN P2).

## Endpoints by workflow (2026-11-15)

One router, base URL `http://<private:tailnet-ipv4>:30899/v1` (mbp k3s NodePort; shadow `:30898`; <private:host-name> no longer answers). `free_pool.py inventory` prints all of
this live, with per-model rpm headroom from free-pace's counts; nothing below is probed.

| Workflow | Endpoint | Behaviour | Typical caller |
|---|---|---|---|
| free | `vllm-sr/free` (= `auto`, `free-quality`) | every free model, best first, endless fallback; task keywords pick `auto-<family>` | Hermes `delegation`, z0live smol lanes |
| free by task | `vllm-sr/free-{reason,verify,longctx,extract,classify,format}` | same pool, ranked by that family's eval | callers that know the task |
| turbo | `vllm-sr/turbo` | fastest first | burst small units |
| one model | `vllm-sr/m/<model>` (e.g. `m/gpt-oss-120b`, `m/nemotron-3-ultra`) | that model on any free host, falls over only to its other hosts | GEPA arms, diversity lanes |
| one host | `vllm-sr/b/<backend>` (e.g. `b/groq-gpt-oss-120b`) | that host only, fallback off | evals, A/B arms that must not be scored on a substitute |
| decision | `http://127.0.0.1:11532/v1` (outside the router) | local d1, native `/v1/systemone` | sr:decision |
| paid | outside the router | Claude via `burn-gate --pick` / `t3pace.py pick`, Sol via fx | sr:paid |

Lane plans: `free_pool.py lanes <x> [--models y] [--family f] [--pinned]` picks the y best models (by family eval)
that have headroom now and splits x lanes across them in proportion to headroom. Each lane gets an endpoint and an
`rpm_budget`; the plan warns when lanes would get under 1 request/min. `--pinned` hands out `b/` hosts instead of `m/`.

## Router URL (2026-12-06)

Every script and the `sr` plugin resolve the router the same way: `VLLM_SR_URL`, then `ROUTER_BASE` (plugin: `VLLM_SR_BASE` first),
then `http://<private:tailnet-ipv4>:30899` (mbp live). A trailing `/v1` or `/v1/chat/completions` is accepted. `free_pool.py router` checks it
and exits 1 with the URL and the env var to change when it is unreachable. `bench_fanout.py` also honours `VSR_URL`.
Other host knobs: `VLLM_SR_LOCAL_URL` (the llama.cpp fallback, still defaulting to the old <private:host-name> address; set it empty to render
without the fallback), `VLLM_SR_DECISION_URL`, and `VLLM_SR_NODE` for `deploy.sh` (k3s node holding the router binary; default <private:host-name>,
set it <private:host-name> node name).

## Boat pool sync

Boat (boat-lane srfree cycles) live-evals free models on OpenRouter, Kilo, NVIDIA NIM and (after the BOAT-SYNC.md patch) the six t_62777d2b providers and keeps the best in
`~/.local/state/boat-lane/srfree/best.json`. `sync_boat_pool.py` turns that into router candidates:

```
python3 sync_boat_pool.py                          # dry run: plan + diff, nothing written
python3 sync_boat_pool.py --out /tmp/boat-sync     # + boat-sync-plan.json, boat_candidates.json, pool.json, config.yaml
python3 sync_boat_pool.py --apply                  # writes boat_candidates.json + pool.json here (repo files only)
python3 free_pool.py render && git diff config.yaml   # review; deploy through the pc card, never from here
```

- Boat's models are matched to existing backends by (host, model id); new ones get `or-`/`kilo-`/`nim-` + slug (a model already known on
  another host reuses that slug, so `vllm-sr/m/<model>` groups every host).
- Excluded, each with a printed reason: Cerebras (402), closed/Google models, non-chat models, meta-routers (`openrouter/free`,
  `kilo-auto/free`), low quality/reliability, p50 over 30 s.
- The router refuses more than 32 `modelRefs` per decision, so the plan keeps the best Boat scores first, then providers Boat has no keys
  for (Groq, Cohere, SambaNova) and drops existing OpenRouter/Kilo/NIM backends Boat did not verify (`--keep-unverified` keeps them).
- New backends carry a `boat_verified` pool row (chat eval, tool support unproven) until `free_pool.py reprobe` tool-probes them.
- `boat_candidates.json` is read by `free_pool.candidates()`/`render()` when present; delete it to go back to the static list.
- Tests use synthetic fixtures (`test_sync_boat_pool.py`); no Studio path is read in CI.

## Every free provider (default/t_62777d2b)

Six providers join OpenRouter, Kilo, NIM, Groq, SambaNova, OVH, LLM7, Cohere, Z.ai and SiliconFlow. None has a hand-kept
model list: `free_pool.refresh_catalogs()` (run by `reprobe`, and by Boat's cycle) reads each provider's own model list and
keeps only what is free, `discovered()` turns that into router candidates (`<prefix>-<slug>`), and the usual tool probe,
pacing (`limits.json` accounts) and per-model 429 cooldowns apply. Filters and keys live in `profiles/sr_providers.py`.

| Provider | Router prefix / Boat name | Key env (names only) | What counts as free | Seen 2026-12-06 |
|---|---|---|---|---|
| Vercel AI Gateway | `vercel-` / `vercel` | `VERCEL_AI_GW_KEY` (or `AI_GATEWAY_API_KEY`) | `type=language` and `pricing.input = pricing.output = 0`, no other non-zero price | 6 language rows at $0 (`nvidia/nemotron-3.5-lightning-free`, `recursive/flint-v1.1`, `reflection/beam-contributor`, `scaledown/toolcall`, 2 stealth); a $0 probe left the gateway balance unchanged |
| Nous Portal | `nous-` / `nous` | `NOUS_API_KEY`, else Hermes' `nous` login (in memory, ~30 min) | `pricing.prompt = completion = 0`, no `billing_mode` (subscription rows are NOT free here) | 404 listed, 2 at $0 (`upstage/solar-mini-4-5:free`, `stealth/tinsel-alpha`); Step 3.7 Flash, Hy3, Solar Pro 4 are paid today |
| Mistral Experiment | `mistral-` / `mistral` | `MISTRAL_API_KEY` | open-weight families (`mistral-small`, `codestral`, `devstral-small`, `ministral`, `pixtral`), chat-capable, `-latest` over dated twins | not read (no key) |
| GitHub Models | `gh-` / `github` | `GITHUB_MODELS_TOKEN` | publishers meta, deepseek, mistral-ai, microsoft, cohere, qwen, ai21-labs, core42; text output | catalog endpoint answered a non-JSON stub: filter follows the documented schema, unverified live |
| Cloudflare Workers AI | `cf-` / `cloudflare` | `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID` | `@cf/...` Text Generation models; the account must stay on the Free plan (10,000 neurons/day) | not read (no account) |
| OpenCode Zen | `zen-` / `opencode` | `OPENCODE_ZEN_API_KEY` | ids ending `-free` (Zen publishes no price) | 11 `-free` ids listed keyless; the vault key is expired (401) |

Safeguards (owner rules O19):

- **Vercel and Nous cannot spend credit.** `free_pool.call()`, `eval_free.call()` and `render()` refuse a Vercel/Nous model unless a
  catalog read in the last 24 h listed it at $0 (`sr_providers.free_proven`); a response whose `usage.cost` is above 0 stops the call
  (`paid`). A model that turns paid drops out of the catalog, so it drops out of the pool at the next refresh.
- **No Google/Gemini**: `sr_providers.GOOGLE` filters every catalog, `eval_free` refuses such a model or provider, the Gemini eval
  rows are gone, `sync_boat_pool` lists `gemini`/`google` as dead providers, and `no_google_guard.py` still gates `deploy.sh`.
- **No Cerebras**: unchanged (`CREDIT = []`, dead provider in the sync).
- No key value is read into a file, a log, a test or the config: keys are looked up by name at call time. `render()` writes the
  Cloudflare account id into `config.yaml` (it is in the URL), so do not commit a config rendered on a box that has it set.

`hermes sr providers` lists all of them with key presence (names only) and the guard each one has. Boat needs `boat_shim.py` plus
`boat-sync.patch`: see [BOAT-SYNC.md](BOAT-SYNC.md).

## Spoken lane (<400 ms) and `broadcast()`

`broadcast(prompt)` (#380) sends one prompt to every free model at once and returns when *all* have answered or hit the 180 s deadline,
so it is a fan-out for diversity (`free_pool.py broadcast "<prompt>"`), not a low-latency path. Measured against mbp live on 2026-12-06
with `stream: true`: `vllm-sr/b/groq-gpt-oss-20b` first byte 0.06 s, `vllm-sr/turbo` 0.21 s. A spoken lane under 400 ms should stream
from `vllm-sr/turbo` or a pinned Groq endpoint and race at the client; Boat's verified models have p50 1.5-15 s end to end, too slow
for it. Use `broadcast()` for the text lane that wants every model's answer.

## `sr` plugin on Studio (needs the `pc` card; do not edit `~/.hermes/plugins/` by hand)

Install without root, from a checkout of this repo at `live` (Hermes follows the symlink, so `SR_DIR` resolves to `deploy/vllm-sr`):

```
ln -sfn "$REPO/deploy/vllm-sr/hermes-plugin" "$HOME/.hermes/plugins/sr"   # REPO = the deployed z0intelligence clone
hermes plugins validate "$REPO/deploy/vllm-sr/hermes-plugin"              # expect all checks, one private-import warning
hermes plugins enable sr
VLLM_SR_BASE=http://<private:tailnet-ipv4>:30899/v1 hermes sr status              # up: true, models: 59+, turbo: true
```
