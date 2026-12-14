# Training queue: local journal and opt-in Spot workers

`z0int train models list` reads packaged JSON (also valid YAML). Both manifest links point to the wheel resource. `register_model_override(spec, state_dir)` replaces a whole entry locally; existing jobs retain their pinned snapshot. Hardware allowlists are plans, not evidence of kernel support.

```sh
z0int train models check --model inkling_2_mini --accelerator a2-highgpu-2g:spot
z0int train queue status --dry-run
z0int train queue add --id example --model inkling_2_mini --prereg PREREG.json --sha "$SHA" --dataset dev.jsonl
z0int train queue step --id example
z0int train receipts record --id example --file receipt.json
z0int train receipts decide --id example
```

Add `--execute` to commit one **local** mutation. Use the same `--state-dir` throughout (default `~/.z0int/training`). The queue journal is authoritative, with a snapshot and separate receipt files for inspection. Use `step` twice for firewall and smoke readiness. A step changes state, never starts a VM. `gc --project PROJECT --execute` only lists prefixed resources.

Receipts require `schema=z0int.train_receipt.v1`, `id`, `stage`, prereg `sha`, model `revision` and boolean `ok`. Failure terminates the job. Probe and Dev also require distinct `seed_a`, `seed_b`, and `arms`. Each arm supplies `recipe`, paired binary maps (`baseline`, `repeat`, `candidate` keyed by item), `cost_usd`, `canary_delta` and `pass8_delta`. The prereg's `policy` fixes `n`, `comparisons` and `remaining_usd`. Decide uses two-sided exact McNemar with family correction and requires gain above A/A flips, no regression, and affordability. Step consumes a follow-up in place. The canary state is a request for independent review, **not** approval. Sealed state requires a previously unused `sealed_sha` in this journal.

## Compare recipes with Octave

Use a separate state directory for each frozen study. Install `kvnloo/octave` or pass its checkout as `--octave-path`. Tested against `9384eba86af0a8fe7c12a58ff8fb9b9be800806b`.

The JSON preregistration specifies `command` (trusted evaluator argv), `accuracy_floor` (fraction), `scheme` (`ABBA` or `ABAB`) and `splits`. Each of `train`, `val`, `cert`, `sealed` maps item IDs to source group IDs. Neither items nor groups may cross splits. Pin the evaluator and data separately: the packet hash covers the command string, not its executable or data. The command gets three final arguments: recipe path, seed, split. Return a JSON line with numeric `value` and `raw` rows of the form `{"item_id":"i","group_id":"g","values":{"correct":1}}`. The host replaces `value` with exact accuracy and rejects missing or duplicate rows.

```sh
z0int train octave init --prereg study.json --sha "$SHA" --file baseline.json --execute
z0int train octave run --prereg study.json --sha "$SHA" --file candidate.json --execute
z0int train octave status
z0int train octave certify --prereg study.json --sha "$SHA" --execute
z0int train octave rollback --prereg study.json --sha "$SHA" --execute
```

`status` reads the last saved snapshot without executing the target. Other actions can invoke the evaluator, including after a restart. Only use commands you trust. A Dev KEEP swaps a local recipe, not deployed weights. Native certification reserves one attempt on `cert`, never on `sealed`. This does not replace the queue's paired A/A decision or authorize training.

## Mini qualification and sensitivity

The SM80 worker uses the official pinned checkpoint, offline Transformers and eager attention and experts. `local_files_only` alone did not prevent optional Hub kernel downloads. Automatic expert selection also failed on the golden image because Torch lacked `memory_clock_rate`.

The one-batch check compares pre-update logits exactly, requires nonzero gradients in each target family and checks the checkpoint after GCS readback. It uses 0.6× learning rate in physical layers 6–17, freezes 22–23, and leaves LoRA alpha unchanged. These are experimental controls, not evidence of better quality. The four hidden-state taps (5, 23, 41, 48) are visits, not layer indices. Compare late taps against visit 5 before relying on them. The Mini precision planner requires whole-loop error measurements and packed byte counts; it rejects plans below Q8 in 22–23. It does not measure Fisher sensitivity or export weights.

## Cloud boundaries

These commands print plans by default. Adding `--execute` to either **starts a billable VM**. Run the smoke only after all manifests have been verified against pinned Hub metadata. Use one state directory for the spend ledger across launches.

```sh
z0int train fleet mirror --project "$PROJECT" --zone us-central1-a --id batch-a
z0int train fleet smoke --project "$PROJECT" --zone us-central1-a --id example --file SHA256.json
```

The mirror uses one Spot CPU VM and concurrent transfers across models. Each object is read back and hashed before publishing the revision's `SHA256.json`. The smoke requires an importable Octave, a queued job advanced twice, and a packet with `splits`, `accuracy_floor`, `mirror_sha256` (digest of the exact manifest bytes), and `worker_sha` (digest of `workers/inkling2_worker.py`). It uses the golden image's `/opt/slm-venv` and checks the model files again on the worker.

The caller must monitor through exit, verify the success marker and inspect inventory. A guest poweroff can leave a stopped instance. Delete only the owned instance after checking its name, zone and labels. Reservations are not invoices. TPU commands are plans only: Spot TPU creation lacks the provider runtime fuse required for unattended jobs. The SM80 smoke worker and routing helpers are not a verified end-to-end training pipeline.
