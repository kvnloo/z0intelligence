# Functional SR control plane (Studio)

The router (`vllm-sr`) stays on mbp (`:30899` live, `:30898` shadow). This is the control plane in front of it, on the Studio: it decides
**which endpoint a request may use** (T0-T4 privacy + spend gate), **ranks endpoints** by live burn pace (O14), **plans lanes**, and **runs AODL
topologies** (race / fanout / quorum / reducer / council / sequence), including compiling the eligible T0 subgraphs to vllm-sr v0.5 config.
Stdlib only (no pip install), so it runs under launchd with nothing else on the box. Binds `127.0.0.1:8749` (`FUNCTIONAL_SR_PORT`).

```
caller ──► functional-sr :8749 ──► T0 ► mbp vllm-sr :30899 | Boat shim :8109 | local llama-server | paid seat
                                   T1 ► paid seat (allow_paid) | local            [free only if anonymized, see below]
                                   T2/T3 ► local llama-server only                T4 ► refused
```

## Privacy and spend rules (`security.py`, fail closed)

| Tier | Meaning | May go to |
|---|---|---|
| T0 | public | free pool (mbp, Boat), local, paid seats |
| T1 | personal-safe | paid seats (needs `allow_paid`) or local. **Never free** unless a paid/local model anonymized it first |
| T2 / T3 | sensitive / third-party | local llama-server only, never leaves the Studio |
| T4 | secret | refused everywhere |

- Declare with `X-Privacy-Tier: T0..T4` (or body `tier`). **No declaration = T1**, so a free lane needs an explicit `T0`.
- The effective tier is `join(declared, content scan)`: keys/tokens => T4, emails/phones/home paths/tailnet IPs/"confidential" => T2. A caller can raise a tier, never lower it.
- Anonymized T1 text may use a free lane: send `X-Privacy-Tier: T1` + `X-Privacy-Sanitized: paid|local` (which model anonymized it). Ignored for anything but an explicit T1, and rejected if PII is still in the text.
- Paid never leaks (O19): a paid seat is used only with `allow_paid` (`X-Allow-Paid: true`, implied by `vllm-sr/private`). Paid never goes through vllm-sr.
- Google/Gemini/Gemma are never registered on, or routed through, a free lane.
- `vllm-sr/turbo` with T0: `brief`, `tv_state` and `exchanges` are stripped before the scan and before forwarding.
- A refusal is a JSON 403 `{"error": {"type": "privacy_gate", "code": ..., "tier": ..., "allowed_lanes": [...], "refused": [...]}}`; nothing is sent upstream.
- Any internal error is a 500 and the request is not forwarded.

Codes: `tier_exceeds_lane`, `secret_refused`, `paid_spill_blocked`, `paid_via_sr_forbidden`, `google_banned_on_free`, `seat_unconfigured` (503), `no_headroom` (429).

## Tokenomics (`tokenomics.py`)

`score = (ttft_s + expected_out_tokens / max(tps, 1)) * (1 + lam * burn_pace) / max(p_accept, 0.05)`, lower is better, `lam = 1` (O14).
`burn_pace` for a paid seat reads `~/.local/state/routing/live.json` (`pace_ratio` or `observed_ewma_pct_per_h / effective_sustainable_pct_per_h`, `backoff_s`, `codex_tier`, `allowed_models`, `reset_credit_mode`, and unified bands `under-burn`/`on-pace`/`caution`/`throttle`/`conserve`/`hard-stop`; missing/stale/malformed => 1.5, "assume ahead of pace").
Soft pressure bands (`caution`, `throttle`, `conserve`, legacy `hard-throttle`) smoothly scale `burn_pace` with `pace_ratio` and `backoff_s` instead of binary lockout; only true exhaustion (`hard-stop`, `weekly_used_pct >= 100`, `codex_tier == exhausted`, `max_workflow_agents == 0`, or weekly usage at/over the guard `claude_seats.balance.weekly_guard_for_fable`, default 95) removes a seat — and lanes with `reset_credit_mode` in `fable-reset-continue`/`full-reset-continue`/`credit-drain` bypass exhaustion lockouts/penalties.
For free backends pressure falls with rpm headroom (`limits.json` minus `free-pace.json` blocks). `ttft_s`/`tps` combine `pool.json` / Boat `best.json` with live execution & verified outcomes (`outcomes.py`).

## Auto-suppressed thinking (`upstream.py`)

On mechanical/structured/local routes (`vllm-sr/free-classify`, `vllm-sr/free-extract`, `vllm-sr/free-format`, `vllm-sr/local`, or any `local/*` endpoint) and any request specifying `response_format` (non-`text`), `grammar`, or `max_tokens <= 256`, `functional_sr` automatically injects backend-safe thinking suppression unless the caller explicitly passed `chat_template_kwargs.enable_thinking`, `reasoning_effort`, `reasoning`, or `thinking`:
- `chat_template_kwargs: {"enable_thinking": false}` for local `llama-server`, Qwen3/3.5, GLM, Nemotron, DeepSeek, Kimi, and `vllm-sr` cascades.
- `reasoning_effort: "low"` for `gpt-oss` / OpenAI-reasoning backends (never sends `chat_template_kwargs` to strict endpoints).
`grammar`, `logprobs`, `top_logprobs`, and `chat_template_kwargs` are passed cleanly through to `:11530`.

## Endpoints

```
GET  /health                 control plane + mbp :30899/:30898 + Boat + local llama-server reachability + live.json age
GET  /v1/models              virtual endpoints and the annotated inventory (tier, endpoint_kind, ttft_s, tps, measured, verified, headroom_rpm)
POST /v1/lanes               {"lanes": N, "models": K, "family": f, "tier": "T0", "pinned": true, "allow_paid": false}
POST /v1/topology/run        AODL / HOTL 0.2 / native topology -> executed result + trace
POST /v1/topology/compile    same input -> vllm-sr v0.5 fusion/workflows YAML + what stays on the Studio
POST /v1/chat/completions    OpenAI-compatible; model = vllm-sr/{local,private,free-private,turbo,free,auto,m/<model>,b/<backend>} or an endpoint id
POST /v1/classify            what tier would this request get (no call is made)
POST /v1/shield/resolve      Loop 1 Known-State Shield (deterministic-first + shadow Voltron REFLEX + engram receipts; shadow-only default)
GET  /v1/shield/status       Known-State Shield shadow telemetry (content-free, 0600 log)
GET  /v1/quota               T3 Code / Elements HTTP quota source (`version: 1`) for `sr:free` providers + per-model partitions
```

```bash
B=http://127.0.0.1:8749
curl -s $B/health | python3 -m json.tool
curl -s -XPOST $B/v1/lanes -d '{"lanes":6,"models":3,"family":"quality","tier":"T0","pinned":true}'

# public work on the free pool
curl -s $B/v1/chat/completions -H 'X-Privacy-Tier: T0' -d '{"model":"vllm-sr/turbo","messages":[{"role":"user","content":"label: great movie"}]}'
# personal data: local lane (T2/T3) or paid lane (T1, opt in)
curl -s $B/v1/chat/completions -H 'X-Privacy-Tier: T2' -d '{"model":"vllm-sr/local","messages":[{"role":"user","content":"..."}]}'
curl -s $B/v1/chat/completions -H 'X-Privacy-Tier: T1' -H 'X-Allow-Paid: true' -d '{"model":"vllm-sr/private","messages":[...]}'
# the gate says no (403, nothing leaves the Studio):
curl -s $B/v1/chat/completions -H 'X-Privacy-Tier: T2' -d '{"model":"vllm-sr/free-private","messages":[...]}'
```

A `/v1/lanes` lane is replayable as-is: send `request_model` to `base_url` with its `headers`.

## Topologies (`aodl_bridge.py`)

```json
{"id": "demo", "tier": "T0", "prompt": "Name the capital of France.",
 "root": {"op": "reducer",
          "inputs": {"op": "race", "branches": [{"select": {"endpoint": "vllm-sr/b/groq-gpt-oss-120b"}}, {"select": {"endpoint": "vllm-sr/b/groq-gpt-oss-20b"}}]},
          "reducer": {"select": {"endpoint": "local/qwen3.5-4b-local"}}}}
```
Selectors: `endpoint`/`endpoints`, `models` (list of keys, or K), `lanes`, `family`, `pinned`, `tier` (a node may raise the tier, never lower it); a node with no selector gets the best permitted
endpoint for the tier. Accepted inputs: native (`root`), HOTL/AODL 0.2 (`intentGraph` + `policies.kinds`/`fanIn`), hermes-aodl (`pattern` + `lanes`).

- `race` first non-empty (or `accept`-passing) answer wins, losers' sockets are closed. `fanout` runs all branches in parallel, capped per provider (local = 1 slot).
  `quorum` `k` of `n` agree (`agree`: `normalized` | `exact` | `completion`), the rest are cancelled. `reducer`/`council` aggregate branch outputs on a reducer node judged under the same T0-T4 rules.
- Planning authorizes **every** node before the first call, so a forbidden node means zero requests were sent. Bounds: 64 nodes, 32 branches, depth 8, 128 calls.
- `compile` emits `recipes:` + `entrypoints:` (`vllm-sr/fsr/<topology>-<node>`) for subgraphs that are T0 and made only of named router backends: `fanout`/`quorum`/`reducer`/`council` -> `fusion`,
  `race`/`sequence` -> `workflows` (flagged `exact: false`: no first-wins looper in v0.5; cancellation and `{prev}` chaining stay on the Studio). Boat, local and paid nodes stay on the Studio and are listed under `studio` with the reason.
  mbp runs v0.3 today, so the fragment is a review artifact until the v0.5 upgrade; merge it **after** `free_pool.py render` (render rewrites `config.yaml`).

## Run

```bash
cd deploy/vllm-sr
python3 -m functional_sr serve                       # or: health | lanes 6 --models 3 | compile topo.json --yaml-only | run topo.json | plist
python3 -m pytest functional_sr                      # synthetic fixtures + loopback mocks only: no network, no host state
```

Config (env): `FUNCTIONAL_SR_{HOST,PORT,SR_URL,SR_SHADOW_URL,BOAT_URL,LOCAL_URL,LOCAL_MODELS,DISCOVER_LOCAL,LIVE_JSON,ROUTING_JSON,LAMBDA,TIMEOUT}`; `VLLM_SR_URL`/`ROUTER_BASE` are honored like the rest of this dir.
Studio's local `llama-server` (`com.zer0.local-slm`) runs on `http://127.0.0.1:11530/v1`: by default `Config.from_env()` auto-discovers models from `/v1/models` with fallback `qwen3.5-4b-local`, while setting `FUNCTIONAL_SR_LOCAL_MODELS` explicitly pins the local model list (unless `FUNCTIONAL_SR_DISCOVER_LOCAL=1` is also set). If `:11530` is unreachable, T2/T3 requests fail closed with 502 `upstream_unavailable` rather than spilling.
Paid seats are dispatched to a bridge you configure (`FUNCTIONAL_SR_SEAT_BRIDGE_URL`, one OpenAI-compatible endpoint that picks the seat from `X-Seat-Lane`, e.g. the Hermes directsdk bridge; `FUNCTIONAL_SR_CHATGPT_URL`;
or a JSON list in `FUNCTIONAL_SR_SEATS`). Unconfigured seats show `configured: false` and answer 503.

## Install

LaunchAgent: `com.zer0.functional-sr.plist.template`, installed only via the pc card in [PC-CARD.draft.md](PC-CARD.draft.md) (needs Kevin's OK; nothing here loads it).

## Not done / caveats

- No DirectSDK/Hermes bridge is wired yet (needs the bridge URL); paid dispatch is proven only against a mock endpoint.
- `tps` is unmeasured (no tokens/s probe exists), so O14 ranks mostly on TTFT, burn pace and `p_accept` until a probe lands.
- The content scan is a heuristic backstop for the declared tier, not a classifier. Anything it misses is only as private as the caller's declaration.
- PR #307's `free-private` lane (Cerebras, T1) conflicts with the 2026-11-29 rule "free-tier models never see personal data"; here `free-private` serves T0 (or attested-anonymized T1) only.
- v0.5 output is validated as YAML only, not against a running v0.5 router.
