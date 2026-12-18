# Synergy Orchestrator

## Goal

Build a production, unit-tested **Multi-Model Synergy Orchestrator** and a **Telegram Spend-Approval Card generator**. Together they learn and run the best orchestration policy across five tiers (`0, 1, 1.5, 2, 3`):

- **Tier 0:** exact solvers
- **Tier 1:** Voltron-1.3 on :11531
- **Tier 1.5:** `voltron-a100-swarm`, a warm Spot A100-40GB reached through a localhost tunnel (`2x_mps_apc_multilora`, 10,038.7 tok/s, about $0.0443 per 1M tokens at the estimated $1.60/hr Spot rate)
- **Tier 2:** ZAYA1.5, Qwen3.8-27B and HF specialists
- **Tier 3:** Astra, Opus and Neon

Policies are fitted with Octave-X (ParetoSurrogate, SequentialDeployedGate and HeadroomAllocator). The run must spend **$0**, make **no live Telegram sends**, and make **no edits to deployed repos**.

## Verdict: PASS

- `python3 -m unittest discover -s tests -p 'test_synergy_orchestrator.py'` and `pytest tests/test_synergy_orchestrator.py -q -W error` both pass offline, with and without the optional Octave-X and Engram checkouts.
- Spend was $0. Every model call in the tests goes through `ScriptedClient`. The live client refuses any backend that is not on 127.0.0.1 or localhost (`SpendRefused`). `arena` refuses to run without `--dry-run` (exit 3). Nothing posts to Telegram: the card module has no network imports, and a test checks this.
- Octave-X and Engram are optional and only imported, never written. All code lives in `src/z0int/synergy_orchestrator/`.

## Files

| Path | What |
|---|---|
| `src/z0int/synergy_orchestrator/schema.py` | `ModelProfile`, `SynergyTask`, `OrchestrationStep` and `SynergyRun`, all validated and with totals derived from the steps. `SynergyLedger` is SQLite in WAL mode; triggers make it append-only, and it exports JSONL. |
| `src/z0int/synergy_orchestrator/inventory.py` | Builds the 8-model inventory and hot-plugs HF specialists from `catalog/slm_inventory.json` (bundled as package data) (Tier 2 only, local or hf:// only, all-or-nothing). `check_route` raises `DomainExclusion` for **Voltron on solo phd_physics**. Also holds the zero-consensus `L1ACacheGuard`, backed by Engram `CacheStore` with a dict fallback. |
| `src/z0int/synergy_orchestrator/oracles.py` | Mechanical verifiers: exact, numeric, sympy (with a fallback) and python_exec/unit_test. Runs code in a subprocess with a timeout. |
| `src/z0int/synergy_orchestrator/patterns.py` | `Tier0Spec2Exec`, `BottomUpP1Cascade`, `TopDownFrontierOffload` (plan capped at 400 tokens and finalize at 250, both fail closed) and `RepoLocalizeAndRace` (line-verified fault packet ≤ 4000 characters, Tier 2 patch race, Tier 3 residual). Also holds `FrontierSolo` as the baseline, `SynergyRouter` (reroutes exclusions to TopDown), `ScriptedClient`, and a localhost-only `HttpOpenAIClient`. |
| `src/z0int/synergy_orchestrator/optimizer.py` | `PolicyOptimizer` fits one Octave-X Ville gate per (domain, difficulty, oracle) cell against the baseline, plus a Pareto front, the ParetoSurrogate and HeadroomAllocator. It reports verified_accuracy, $/solved, frontier_tokens_saved and e_value. `ingest_hardbench_grades` reads real receipts. |
| `src/z0int/synergy_orchestrator/spend_card.py` | `SpendApprovalCard` uses the Hermes approval-telegram conventions: HTML, 🔐 head, KEVIN/WHY/RISK/UNDO lines, `<blockquote expandable>`, ≤ 4000 characters, `sp\|<id16>\|o/d` callbacks and a content-addressed proposal_id. `NativeCommandBuilder` builds the dry-run command and checks it against the CLI's own parser. |
| `src/z0int/synergy_orchestrator/cli.py` | Subcommands `policy-fit`, `render-spend-card`, `status`, and `arena` (dry-run planner with a spend cap). |
| `catalog/slm_inventory.json` (bundled as package data) | Specialist catalog; empty until specialists are added. |
| `tests/test_synergy_orchestrator.py` | The offline test suite. |

## What the tests prove

- **Voltron solo phd_physics:** `check_route` raises. `SynergyRouter` reroutes both Cascade and Tier0 to `TopDownFrontierOffload`, recording `rerouted_from`. Voltron then only receives `SUBTASK` offload prompts, never the whole question.
- **Five orchestration patterns** (Tier0Spec2Exec, BottomUpP1Cascade, TopDownFrontierOffload, RepoLocalizeAndRace and MassiveContextVerify, described below):
  - **Tier0:** a Voltron spec is run by the exact solver, with 0 frontier tokens and $0. A crashing spec fails closed.
  - **Cascade:** a clear verified vote is accepted with no Opus call. A split vote or a low closed fraction escalates to Tier 3.
  - **TopDown:** plan, offload, CHECK/FALSIFY, then finalize. Both caps fail closed, and the finalizer is never called when the plan is over its cap. A failed CHECK is reported.
  - **Repo:** hallucinated citations are rejected. The Tier 2 race wins with a fuzz counterexample shown, and the Opus residual runs only after the race fails.
- **Zero-consensus L1-A guard:** these are refused:
  - consensus evidence
  - an LLM-judge oracle
  - a failed verifier
  - temperature ≠ 0
  - a **unanimous 8/8 wrong vote**, which the oracle check catches before acceptance

  Only mechanical passes are admitted. This is tested on both the Engram and dict backends.
- **Octave-X Ville, synthetic receipts:**
  - A cheaper TopDown with equal accuracy is **KEEP** through the Pareto cost route.
  - An accuracy win is KEEP with e ≥ 1/α.
  - A worse candidate leaves the cell at **BASELINE** (fail closed).
  - A cell with no baseline is **UNASSIGNED**.
  - Fewer than 20 items gives INCONCLUSIVE.
- **Octave-X Ville, real receipts:** the hardbench `grades{0,1}.json` pair (not committed; set `Z0INT_HARDBENCH_GRADES0` / `Z0INT_HARDBENCH_GRADES1` to run the receipt-bound test) is an A/A repeat of 205 items:
  - aime2026: 12 of 30 correct
  - lcb_test6: 60 of 175 correct
  - cost: $0.3348

  The optimizer gives **BASELINE in both cells with e-value < 20**, so an A/A repeat is never certified as a win. The same result comes from the CLI:

  ```
  python3 -m z0int.synergy_orchestrator policy-fit --grades grades0.json grades1.json \
    --grades-policy 'HardbenchSolo[...]' 'VoltronSoloPass1[...]' --grades-usd 0.3348 --baseline-pattern HardbenchSolo
  ```

- **Spend card:**
  - Rendering, HTML escaping, the 4000-character budget, the keyboard and callback round-trip are covered, and a foreign callback is refused.
  - Validation rejects a cap ≤ 0, NaN or bool; empty kill criteria; an estimate above the cap; and a command without `--dry-run`.
  - The command builder refuses `gcloud`, `; curl`, `api.telegram.org`, non-arena subcommands, unknown flags and a mismatched cap.

## Tier 1.5 `voltron-a100-swarm` + `MassiveContextVerify`

- **Tier 1.5:** `TIERS` is now `(0, 1, 1.5, 2, 3)`, and `by_tier(1.5)` works. Specialist hot-plug is still strictly `tier == 2`. Swarm tokens count toward `slm_tokens`.
- **`ModelProfile` fields:** `max_parallel_lanes=1`, `packing_mode="single"`, `usd_per_gpu_hour=0.0`, `supports_multilora=False`, `supports_prefix_sharing=False`. All defaults leave existing constructors unchanged. A swarm step costs token price plus `usd_per_gpu_hour × wall / max_parallel_lanes`.
- **Default entry:** `voltron-a100-swarm` is at `http://127.0.0.1:11532/v1`, a localhost tunnel to the warm Spot A100-40GB, so the `HttpOpenAIClient` localhost guard passes. It has 256 lanes, `2x_mps_apc_multilora` packing and $1.60/GPU-hr.
- **Pricing:** the Spot hourly rate stays `pricing_is_estimate=True`; throughput and layout come from the measured receipt below.
- **Solo ban:** `excluded_domains` covers the PhD domains plus `swe_repo_repair` and `repo_fix` (graveyard `ban_1.7b_solo_phd_physics`). Solo use raises `DomainExclusion`. Use as an offloaded worker (`solo=False`) passes.
- **`MassiveContextVerify(planner, swarm[, finalizer], fanout_k=64, early_stop_on_verified=True, cartridge_id=None, shared_prefix=True, require_finalizer=False)`:**
  1. The frontier planner is capped at 400 output tokens and fails closed on overrun, before any swarm call.
  2. The swarm runs up to `fanout_k` lanes (at most `max_parallel_lanes`), one request per lane, at temperature 0 with `enable_thinking=False`. The lane id is the only varying prompt suffix, so the prefix is shareable. `enable_thinking=True` is refused (`ban_voltron_thinking_on_for_tool_scripts`).
  3. Every trial goes through the mechanical Tier-0 oracle. A non-mechanical oracle abstains before any model call, and votes or judges are never evidence.
  4. The first verified witness wins. With `early_stop_on_verified`, the remaining lanes are neither called nor billed.
  5. If all K trials fail, the answer is `None`, `verified_pass=False` and `action="abstain"`. Nothing is cached.
  6. With `require_finalizer`, a frontier finalizer capped at 250 tokens restates the witness. Its output is re-verified.
- **Provenance:** `OrchestrationStep.meta` (a JSON string, with a new ledger column and an additive migration for old DBs) records `enable_thinking`, `shared_prefix`, `cartridge_id`, `swarm_k` and `lane`. The `extra` kwarg on `ModelClient.complete` carries the same flags, and `HttpOpenAIClient` sends them as `chat_template_kwargs`.
- **Wiring:** `PATTERNS`, `SynergyRouter` and `cli.py` (`DEFAULT_ASSIGNMENTS`, and `status` lists tier and lanes).
- **Measured A100-40GB packing receipt wired in (`syn-voltron-pack-a100-r1`, `2026-12-15`, receipt `voltron_a100_packing_microbench` in `kvnloo/octave-field`):** `voltron-a100-swarm` updated from planning defaults to **`2x_mps_apc_multilora`** at **`10,038.7 tok/s`** (`87.22 trials/s`, `2.935 s` E2E for `B=256`, `$0.0443 / 1M` Spot at `$1.60/hr`, `+47.4%` over single-engine trunk, `3.8x-4.1x` faster mixed `B=1` interactive TTFT). Spot USD rate remains `pricing_is_estimate=True`.
- **Concurrent dual-MPS waves:** `MassiveContextVerify(..., max_concurrency=N)` (default `1` = the sequential early stop above). With `N > 1`, lanes run in waves of `min(N, remaining)` threads. Lane `i` is pinned to `ModelProfile.endpoints[i % 2]` (`:11532` / `:11533` for `voltron-a100-swarm`), so each MPS replica keeps its own warm prefix cache. `step.meta` records `lane`, `endpoint`, `wave` and `wave_concurrency`. Steps are logged in lane order and the first verified lane in a wave is the witness. A verified wave stops later waves, which are never called or billed. `diagnostics["wave_wall_ms"]` is the wave-parallel wall time (sum of each wave's slowest lane); `total_wall_ms` on the run still sums per-lane time. `HttpOpenAIClient` only honours endpoints listed on the profile and still refuses non-local URLs.
- **Provisioning the 2x MPS A100:** `z0int turbo gcp plan --accel a100 --packing 2x_mps_apc_multilora` (add `--enable-lora/--show-script`; `up` takes the same flags). It renders the CUDA MPS daemon, two `vllm serve` replicas on remote `18000`/`18001` (`--gpu-memory-utilization 0.44`, prefix caching, `--enable-lora --max-loras 4 --max-lora-rank 16`), an idle reaper that needs every replica idle, and one SSH tunnel forwarding `local_port+i`. Tunnel those to `11532`/`11533` for the orchestrator. The default `--packing single` output is unchanged.
- **Tests:** all offline with `ScriptedClient`, $0; `Tier15SwarmTests` covers the measured Arm C profile.

## Design choices (reversible)

- **Baseline:** `FrontierSolo[solver=claude-opus-5-5]` is the default baseline for every cell, and a cell stays on it unless a candidate is certified KEEP. Change it with `--baseline-pattern`.
- **Excluded routes:** the default fallback for an excluded route is TopDown(planner=Opus, offload=Voltron, finalizer=Opus). Voltron may still act as an offload worker under a frontier planner. Only solo, propose and spec roles are refused.
- **Pricing:** Opus is $4/$20 per 1M tokens. **Astra ($5/$25) and Neon ($2.5/$15) are estimates**, flagged `pricing_is_estimate`. Update them in `inventory.py` once prices are measured.
- **Card is render-only:** `to_sendmessage_payload` returns the Bot API body with `chat_id="<KEVIN_CHAT_ID>"` and nothing sends it. A human-approved sender is a separate, future piece of work.

## Caveats

- **No real lift data yet.** The real receipts are A/A only (Voltron vs Voltron), and their token counts are 0 because the grades files don't record tokens. So frontier_tokens_saved stays 0 and the real-data test only shows there are no false KEEPs. Real lift needs Arena receipts from Worker 2/3 (multi-pattern, same tasks); `policy-fit --receipts` ingests them directly.
- **Exec isolation is not a security sandbox.** Oracle and repo code runs in a subprocess with a timeout and a temp directory only. Treat model-written code as untrusted.
- **Optional dependencies.** If Octave-X is not importable, the optimizer tests skip and `policy-fit` exits 2. Engram is optional and falls back to a dict cache. `python -m z0int.synergy_orchestrator status` shows which are available. Point `SYNERGY_OCTAVE_PATH` / `OCTAVE_REPO` and `SYNERGY_ENGRAM_PATH` / `ENGRAM_REPO` at a checkout if the modules are not installed.

## Usage

```
PYTHONPATH=src python -m z0int.synergy_orchestrator status
PYTHONPATH=src python -m z0int.synergy_orchestrator arena --tasks tasks.jsonl --policies FrontierSolo --hard-cap-usd 5 --dry-run
PYTHONPATH=src python -m z0int.synergy_orchestrator policy-fit --ledger ledger.sqlite --receipts runs.jsonl --out policy.json
```

Tests: `python -m pytest tests/test_synergy_orchestrator.py -q`. `policy-fit` and the optimizer tests need Octave-X (installed, or via `SYNERGY_OCTAVE_PATH` / `OCTAVE_REPO`); without it they skip or exit 2 and everything else runs.
