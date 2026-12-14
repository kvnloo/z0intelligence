# Wave 2: does routing Voltron to Inkling pay for itself?

**Inferred decision: keep official BF16 Mini for quality.** The frozen cascade passed its test against Voltron, but saved little decode time versus Mini and lost 29 correct answers. Do not deploy the adapters or treat the quantization pilot as a release. [Review PR #405](https://github.com/kvnloo/z0intelligence/pull/405), stacked on #403, targeting `live`. No merge.

## Measured — one sealed pass

Freeze `db32567d2545d21bb980dc40040a749a002c3fc9`, protocol SHA-256 `a16ffad27710fe387b8a0aebc73bae677277bce6470b9e8c10a2db584d526a1f`. Three exclusive launch tickets, three successful workers, six answer objects matched GCS SHA-256 before grading. One greedy sample per unique ID, no retry. All references and execution stayed local. Octave `9384eba86af0a8fe7c12a58ff8fb9b9be800806b`, `certify` PASS, zero attempts left. This is certification of saved predictions, not a second inference run.

Correct / at token limit (each pair counts separate properties). Cap 1024 for AIME, 256 elsewhere.

| Panel | Voltron | Mini | Varloop 1 | Cascade |
|---|---:|---:|---:|---:|
| AIME 2026 (30) | 1 / 29 | 1 / 30 | 1 / 30 | 1 / 29 |
| LCB test6 (175) | 29 / 80 | 45 / 113 | 19 / 122 | 45 / 113 |
| GPQA (198) | 3 / 184 | 32 / 156 | 3 / 187 | 3 / 184 |
| All (403) | 33 / 293 | 78 / 299 | 23 / 339 | 49 / 326 |

**Derived:** The cascade used Mini for all code and AIME without a box (204 escalations), Voltron otherwise. All 18 wins and 2 losses versus Voltron came from LCB, whose paired bootstrap 95% interval was +4.57 to +14.29 percentage points. Registered micro test: +3.97 pp [1.99, 6.20], exact two-sided p=0.00040245. No evidence of a general reasoning gain. The repeated IFEval guard reused Voltron's 349/541 by policy; zero change by construction, not a fresh sealed replicate. Severe length censoring limits interpretation, especially GPQA.

**Derived cost:** Measured decode batches totaled 182.84 s Voltron, 3462.98 s Mini and 1446.09 s Varloop 1. Counting each whole Mini batch containing an escalation once adds 3147.48 s to Voltron: 3330.32 s serial replay, 3.83% below Mini. With one GPU reserved for Voltron and two for Mini, allocated decode GPU-seconds fall 6.47%. Neither figure measures live request latency, utilized FLOPs, model loading or end-to-end serving time.

## Measured — development

One greedy answer per ID at cap 256. Seconds below sum each row's batch-time share on 344 core IDs. Mixed batches, different worker sizes, eager parity fallback and missing-only recovery confound speed comparisons. Two Var3 preemptions, two OOM-truncated core runs and a wall-limited Rest shard retained all delivered rows. Full matched IDs were checked locally.

| Arm | AIME /60 | LCB /120 | HumanEval strict /164 | HumanEval incl. unfenced | Seconds |
|---|---:|---:|---:|---:|---:|
| Voltron | 0 | 21 | 11 | 90 | 103.94 |
| Mini | 0 | 40 | 127 | 127 | 2228.88 |
| Varloop 1 | 0 | 18 | 107 | 107 | 668.23 |
| Varloop 2 | 0 | 29 | 129 | 129 | 5515.63 |
| Varloop 3 | 0 | 29 | 145 | 145 | 5083.65 |
| Varloop 4 | 0 | 29 | 143 | 143 | 2904.73 |

**Measured:** LCB both/Voltron only/Mini only/neither = 19/2/21/78. Escalating 46 truncated outputs gave 26 correct; 62 format failures gave 28; all 120 gave 40. Strict HumanEval matrix 8/3/119/34. Local WASI unfenced scoring rescued 79 Voltron answers. Do not promote the pooled dev delta. At 256, 58 Voltron and 60 Mini AIME answers hit cap. At 1024 both scored 5/60 (3 shared, 2 unique each; 50 and 55 at cap). On Math500 Voltron/Mini scored 163/159, on 50 routing cases 30/26, and IFEval 349/349 with 65 exclusive successes each. Chronological routing audit only: 1,086 rows, 952 distinct goals, 316 adjacent tier changes, no timestamp reversals. No private text exported.

## Measured — Fisher and training

Four prompt gradients, one per calibration task, across five attention projections per layer and the head. Fisher assigns twelve layers 8 bits by estimated benefit over 6 bits, not a global optimum. Each profile used 24 divergence prompts, 384 positions, 86 near ties (margin ≤0.5), zero large-margin flips. Affine group-64 round trips simulate weight perturbation, not MLX throughput. Independent generation diagnostic: lowest SHA-256 item IDs within each stratum, cap 256. BF16 repeated exactly on 84 answers. Small cohorts cannot establish full guard safety.

| Profile | Mean KL | Near flips /86 | AIME /12 | LCB /24 | IFEval /48 |
|---|---:|---:|---:|---:|---:|
| BF16 A/A | 0 | 0 | 0 | 10 | 27 |
| uniform8 | .004141 | 12 | 0 | 9 | 31 |
| protect_gate | .004169 | 11 | 0 | 9 | 32 |
| loop_mixed_6_8 | .004750 | 10 | 0 | 10 | 26 |
| loop_mixed_4_8 | .015373 | 25 | 0 | 10 | 30 |
| Fisher | .006472 | 15 | 0 | 9 | 33 |

**Inferred:** uniform8 wins the minimum-KL diagnostic, not every endpoint. `results/inkling2_fisher_layer_bits.json` resolves to 24 eights and head 8 using the actual `resolve_dense_bit_plan` from mlx-dspark `32c994945bf1fb6f3fc758e4b56776b466d0390a`. Use its `layer_bits` and `head_bits` fields on that feature branch. No weights installed. The locked arm remained BF16.

**Measured:** ID admission separated 24 independent format-repair examples from 1,435 dev/guard and 403 held-out IDs. These target observed failure types, not mined benchmark solutions. T1's first CUDA attempt failed before any update. One completed seed per arm, 24 updates each, frozen gate and experts. T1 scaled loop-core LR by 0.6; T2 used uniform LR. Both were dev-only after policy lock. Versus Mini on 180 AIME/LCB items T1 scored 42 vs 40 (3 wins, 1 loss, +1.11 pp, 95% CI −1.11 to +3.33, exact p=.625); T2 39 vs 40 (3/4, −0.56 pp, −3.33 to +2.22, p=1). IFEval fell to 307 (−7.76 pp) and 256 (−17.19 pp), both outside the one-point allowance. Both Octave development decisions FAIL. No sealed retuning.

## Measured — matched-batch development pivot

Repeating untrained Mini on all 721 adapter-panel IDs at batch 36 instead of the original mixed batches moved AIME/LCB from 40 to 41/180 (4 wins, 3 losses) and IFEval from 349 to 344/541 (22 wins, 27 losses). This A/A measures execution drift, not independent training seeds. Routing only coding to T1 held the repeat guard fixed and gave 42 vs 41/180 (3 wins, 2 losses, exact p=1, paired 95% interval −1.67 to +2.78 pp). **Inferred:** the one-answer gain is no larger than the baseline shift. Reject this development pivot. No sealed rerun.

## Derived — budget and cleanup

26 Spot creates: 24 deletions estimated at $37.7666 plus both preemptions charged at full $5.20 each, not their $3.1215 combined span estimate. One stockout and one quota rejection had no allocation. New $48.1666 plus $7.80 carry = **$55.9666 cumulative estimate**, no holds, below $60 soft and $75 hard. Not a billing invoice. Remaining $4.0334 cannot cover another two-GPU Inkling reservation ($61.1666 total). GCP prefix `z0tq-w2-` returned empty instances, disks and TPU inventory after cleanup.

Local evidence: `~/workspace/sandbox/z0int_inkling2_run/{wave2_summary.json,decisions_wave2.tsv,spend_wave2.jsonl,dev.sqlite,octave-cert,octave-dev-T1,octave-dev-T2}`. Aggregate JSON includes per-panel counts, truncations, matrices, paired intervals, KL ranges, projection sensitivities and hashes. Run `summary.py RUN_DIR VOLTRON_DATA_DIR` from the benchmark folder to reduce saved receipts. Do not rerun `certify.py` or launch sealed arms.
