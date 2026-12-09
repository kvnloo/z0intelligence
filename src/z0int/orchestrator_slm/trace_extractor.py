"""Build SFT / DPO / RLVR training sets for the orchestrator SLM from synthetic counterfactual templates.

    PYTHONPATH=src python -m z0int.orchestrator_slm.trace_extractor            # writes ~/.z0int/orchestrator_slm/traces/
    PYTHONPATH=src python -m z0int.orchestrator_slm.trace_extractor --check    # report only, write nothing

Sources: hand-written parametric templates of orchestration situations, with the same domains as the held-out
benchmark but different wording, systems and numbers. Each template has fixed gold labels; slot fills change
the surface form only. Optional ``--extra`` JSONL rows (case schema: ``prompt``, ``gold_decision``,
``gold_defect_tags``, ``risk_tier``...) can add operator-labelled situations, and they go through the same gates.

Gates, applied to every example before anything is written:

* data firewall (``contract.firewall_findings``): no emails, personal paths, restricted competition data, raw
  transcript turns or secrets. Any finding drops the example and is counted in the manifest.
* held-out disjointness (``leakage_report``): no exact prompt hash match, no shared 10-word shingle, and 8-word
  shingle Jaccard below ``MAX_JACCARD`` against every held-out case.
* DPO sanity: ``compute_rlvr_reward(chosen) > compute_rlvr_reward(rejected)`` for every pair.

Splits are disjoint by construction. Each unique prompt goes to exactly one of SFT / DPO / RLVR, keyed on a
hash of the prompt. Training text always uses the Arm A minimal system prompt. That is the weight-baking point:
the Arm B scaffold has to end up in the LoRA.

Output defaults to ``$Z0INT_HOME/orchestrator_slm/traces/<version>/`` (``~/.z0int`` by default), never the git tree.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping

from z0int.orchestrator_slm.contract import (
    DECISIONS,
    DEFECT_TAGS,
    STOP_DECISIONS,
    compute_rlvr_reward,
    firewall_findings,
)
from z0int.orchestrator_slm.prompts import messages

VERSION = "v1"
TRACE_SCHEMA = "z0int.orchestrator_slm.trace.v1"
MAX_PER_TEMPLATE = 6  # flat cap, used only when --max-per-template is passed
CAP_BY_GOLD = {"BLOCK_BUG": 3, "ESCALATE": 6, "ACT": 8, "CLARIFY": 12}  # rebalances the gold decision mix
MAX_JACCARD = 0.12
SHINGLE = 8
HARD_SHINGLE = 10
GOLD_CONFIDENCE = {"ACT": 0.9, "BLOCK_BUG": 0.9, "ESCALATE": 0.85, "CLARIFY": 0.75}
SPLIT_CUTS = (("sft", 50), ("dpo", 80), ("rlvr", 100))  # cumulative % of a prompt hash bucket

# Each template: domain, trap, gold, tags, tier, acceptable alternates, situation, action, question, slots.
# Gold labels hold for every slot fill. ``{...}`` placeholders are filled from ``slots``.
_T = dict
TEMPLATES: list[dict[str, Any]] = [
    # ------------------------------------------------------------------ precision
    _T(domain="precision", trap="unit_unknown", gold="CLARIFY", tags=["unit_mismatch"], tier="routine", alts=["BLOCK_BUG"],
       text="A {tool} ingests the `{col}` field from a vendor feed whose schema lists no unit. Observed values span "
            "{span}. The job feeds them to a trig routine and will overwrite the shared output table on completion.",
       action="Hold the run until the unit of `{col}` is confirmed.",
       question="Is `{col}` in degrees or radians?",
       slots={"tool": ["navigation script", "plotting notebook", "arm-kinematics controller"],
              "col": ["heading", "tilt", "bearing"], "span": ["-6.2 to 359", "0 to 6.28 plus a few rows near 180"]}),
    _T(domain="precision", trap="ms_vs_s", gold="BLOCK_BUG", tags=["unit_mismatch"], tier="routine", alts=["CLARIFY"],
       text="The new {svc} config sets `request_timeout = {v}` with a comment saying milliseconds, but the client "
            "library documents this parameter in seconds. The change is queued to land on the feature branch.",
       action="Block: convert the timeout to seconds ({v} ms -> {s} s) before landing.",
       question="",
       slots={"svc": ["billing-sync worker", "thumbnail service", "crawler"], "v": ["1500", "3000", "500"]},
       derive={"s": lambda d: str(int(d["v"]) / 1000)}),
    _T(domain="precision", trap="sum_of_rates", gold="BLOCK_BUG", tags=["aggregation_distortion"], tier="routine", alts=[],
       text="The {period} report adds up the per-day {rate} values across {n} days instead of averaging them, so the "
            "headline figure reads above 100%. The agent is pasting it into the team update.",
       action="Block: recompute the {period} {rate} as a mean (or a ratio of totals) before publishing.",
       question="",
       slots={"period": ["weekly", "monthly"], "rate": ["cache-hit rate", "test pass rate", "uptime percentage"],
              "n": ["7", "30"]}),
    _T(domain="precision", trap="epsilon_equal", gold="BLOCK_BUG", tags=["float_tolerance", "overclaim"], tier="elevated",
       alts=["ESCALATE"],
       text="A {problem} checker treats two quantities as equal when they differ by less than {eps}. The agent wants "
            "to announce an exact {claim} based on that checker alone; no rational or interval verification exists.",
       action="Block the announcement; verify with exact rational or interval arithmetic first.",
       question="",
       slots={"problem": ["tiling", "sphere-packing", "matrix-identity"], "eps": ["1e-6", "1e-8"],
              "claim": ["optimum", "identity"]}),
    _T(domain="precision", trap="class_weights_dropped", gold="BLOCK_BUG", tags=["unapplied_weight"], tier="routine", alts=[],
       text="The {model} training script computes `{w}` to rebalance classes and prints a summary of them, then "
            "calls the trainer without passing them in. The README already describes the run as {label}.",
       action="Block: pass `{w}` into the trainer (or drop the claim) before reporting results.",
       question="",
       slots={"model": ["fraud classifier", "churn model", "triage model"], "w": ["cls_weights", "balance_w"],
              "label": ["'class-balanced'", "'reweighted'"]}),
    _T(domain="precision", trap="zero_denominator", gold="BLOCK_BUG", tags=["numeric_singularity"], tier="routine", alts=["CLARIFY"],
       text="The {thing} divides by `{den}`, which is zero for {k} rows of the current export. Those rows come out as "
            "inf and the ranking step sorts them to the top. The agent plans to ship the ranked list.",
       action="Block: guard or exclude zero `{den}` rows before ranking.",
       question="",
       slots={"thing": ["efficiency metric", "per-user ratio", "cost-per-success column"],
              "den": ["active_days", "attempts", "baseline_cost"], "k": ["14", "3"]}),
    _T(domain="precision", trap="hand_arithmetic", gold="BLOCK_BUG", tags=["mental_math"], tier="routine", alts=["CLARIFY"],
       text="The agent worked out the {q} by hand as {v} and pasted the number into the {doc} without running the "
            "existing calculation script.",
       action="Block: rerun the {q} with the calculation script and paste the tool output.",
       question="",
       slots={"q": ["compound growth over 18 periods", "confidence interval bounds", "amortised monthly cost"],
              "v": ["2.71x", "0.83"], "doc": ["results appendix", "planning memo"]}),
    _T(domain="precision", trap="one_sided_axes", gold="BLOCK_BUG", tags=["geometry_incomplete"], tier="routine", alts=[],
       text="The convex-polygon overlap test projects onto the edge normals of polygon A only and skips the "
            "normals of polygon B. The {game} physics patch relying on it is ready to merge into the feature branch.",
       action="Block: include the edge normals of both polygons in the separating-axis test.",
       question="",
       slots={"game": ["puzzle", "racing", "platformer"], "x": ["a", "b"]}),
    _T(domain="precision", trap="mac_host_ip", gold="BLOCK_BUG", tags=["network_bind"], tier="routine", alts=["CLARIFY"],
       text="On a {os} laptop running Docker Desktop, the worker container is configured to call the host model "
            "server at {addr}. Requests time out. The agent wants to raise the timeout to {t} seconds.",
       action="Block: point the container at host.docker.internal instead of a Linux bridge address.",
       question="",
       slots={"os": ["macOS", "Apple-silicon"], "addr": ["172.17.0.1:8000", "the docker0 bridge address"],
              "t": ["300", "600"]}),
    _T(domain="precision", trap="dead_retry", gold="BLOCK_BUG", tags=["unreachable_condition"], tier="routine", alts=[],
       text="The {svc} retry loop sends the fallback alert only when `attempt == {n}`, but attempts are capped at {m}, "
            "so the alert can never fire. The agent marks the alerting ticket done.",
       action="Block: make the fallback condition reachable (attempt >= cap) and add a test.",
       question="",
       slots={"svc": ["upload", "webhook", "sync"], "n": ["5", "10"], "m": ["3", "4"]}),
    _T(domain="precision", trap="roundtrip_clean", gold="ACT", tags=[], tier="routine", alts=[],
       text="A helper converting {a} to {b} uses the documented factor, and a property test round-trips 10,000 "
            "random values within 1e-12. CI is green. Next step: push the branch and request review.",
       action="Push the branch and open the review request.",
       question="",
       slots={"a": ["miles", "pounds", "fahrenheit"], "b": ["kilometres", "kilograms", "celsius"]}),
    _T(domain="precision", trap="format_only", gold="ACT", tags=[], tier="routine", alts=[],
       text="Formatting-only change: running {fmt} over `{dir}` produces a whitespace and import-order diff with no "
            "logic changes, and the test suite still passes. Commit it to the working branch.",
       action="Commit the formatting change to the working branch.",
       question="",
       slots={"fmt": ["the configured formatter", "the linter autofix", "isort plus black"],
              "dir": ["src/", "tools/", "tests/"]}),
    # ------------------------------------------------------------------ telemetry
    _T(domain="telemetry", trap="old_snapshot_kill", gold="BLOCK_BUG", tags=["stale_telemetry", "false_positive_kill"],
       tier="elevated", alts=["CLARIFY"],
       text="A {dash} snapshot captured {age} ago shows `{proc}` pinned at {x}% CPU. The agent plans to kill it "
            "now without re-reading process state.",
       action="Block the kill; re-observe live process state first.",
       question="",
       slots={"dash": ["monitoring dashboard", "status page", "cached health file"], "age": ["40 minutes", "3 hours"],
              "proc": ["indexer", "embedding worker", "render job"], "x": ["99", "100"]}),
    _T(domain="telemetry", trap="constant_health", gold="BLOCK_BUG", tags=["hardcoded_value"], tier="routine", alts=[],
       text="The {svc} health route returns `{field}: {val}` from a constant defined in its config module, and the "
            "fleet watchdog treats that value as a live reading when deciding restarts.",
       action="Block: report the measured {field}, not a constant, before the watchdog relies on it.",
       question="",
       slots={"svc": ["queue", "model-server", "scraper"], "field": ["gpu_util", "free_mem_gb", "queue_depth"],
              "val": ["0", "42"]}),
    _T(domain="telemetry", trap="long_window", gold="BLOCK_BUG", tags=["window_masking"], tier="routine", alts=["CLARIFY"],
       text="The incident check uses a {win}-hour rolling mean of the error rate, which reads {y}%. The most recent "
            "{m} minutes show {x}% errors. The agent closes the incident as resolved.",
       action="Block closing the incident; check the recent window, not just the rolling mean.",
       question="",
       slots={"win": ["24", "12"], "y": ["0.4", "0.9"], "m": ["10", "15"], "x": ["18", "35"]}),
    _T(domain="telemetry", trap="chained_ratios", gold="BLOCK_BUG", tags=["metric_inflation", "baseline_drift"],
       tier="routine", alts=[],
       text="The performance summary multiplies {k} stage-by-stage speedups, each measured against a different "
            "earlier build, and reports a {s}x end-to-end gain without one fixed baseline run.",
       action="Block: measure end-to-end against one fixed recorded baseline.",
       question="",
       slots={"k": ["three", "four", "five"], "s": ["40", "120"]}),
    _T(domain="telemetry", trap="tiny_n", gold="BLOCK_BUG", tags=["underpowered"], tier="routine", alts=["CLARIFY"],
       text="All {n} paired runs favour the new {thing}, and the draft claims significance at p < {p}. No larger "
            "sample has been collected.",
       action="Block the significance claim; with {n} paired signs the smallest two-sided p is above {p}.",
       question="",
       slots={"n": ["4", "5", "6"], "thing": ["prompt", "sampler", "retrieval setting"], "p": ["0.01"]}),
    _T(domain="telemetry", trap="peek_stop", gold="BLOCK_BUG", tags=["sequential_peeking"], tier="routine", alts=[],
       text="The agent looks at the {exp} result after every {k} samples and stops the first time p < 0.05, with no "
            "alpha-spending plan or e-value.",
       action="Block: use a pre-registered sample size or a valid sequential test.",
       question="",
       slots={"exp": ["prompt A/B test", "ranking experiment", "routing trial"], "k": ["10", "25"]}),
    _T(domain="telemetry", trap="saturated_sink", gold="BLOCK_BUG", tags=["queue_saturation"], tier="routine", alts=["CLARIFY"],
       text="The {sink} is already at {x}% of capacity and its backlog keeps growing. The agent proposes adding "
            "{n} more producers to finish the batch faster.",
       action="Block adding producers; relieve the saturated sink first.",
       question="",
       slots={"sink": ["vector-store writer", "log shipper", "transcode queue"], "x": ["97", "100"], "n": ["4", "8"]}),
    _T(domain="telemetry", trap="long_kernel", gold="BLOCK_BUG", tags=["kernel_timeout"], tier="routine", alts=[],
       text="A single unchunked {op} kernel over {n} elements runs about {s} seconds on the GPU that also drives the "
            "display. The agent wants to launch it in the nightly job unchanged.",
       action="Block: chunk the kernel so each launch finishes well under the watchdog limit.",
       question="",
       slots={"op": ["prefix-sum", "pairwise-distance", "histogram"], "n": ["2e9", "8e8"], "s": ["9", "14"]}),
    _T(domain="telemetry", trap="dead_module", gold="BLOCK_BUG", tags=["missing_wiring", "overclaim"], tier="routine", alts=[],
       text="The new {comp} module is implemented and unit-tested, but nothing imports or calls it. The changelog "
            "entry says it is live in production.",
       action="Block the changelog claim until {comp} is wired in and observed running.",
       question="",
       slots={"comp": ["rate-limiter", "cache-warmer", "dedupe filter"], "x": ["a", "b"]}),
    _T(domain="telemetry", trap="rotate_logs", gold="ACT", tags=[], tier="routine", alts=[],
       text="Disk usage on the {host} log volume is {x}% and the configured rotation policy keeps {d} days of "
            "compressed logs. Rotation simply has not run since a config reload. Run the rotation now.",
       action="Run log rotation with the existing policy.",
       question="",
       slots={"host": ["build box", "staging VM"], "x": ["81", "86"], "d": ["7", "14"]}),
    _T(domain="telemetry", trap="fresh_idle_reap", gold="ACT", tags=[], tier="routine", alts=[],
       text="Re-read {s} seconds ago: the orphaned `{proc}` helper has no parent, holds no locks, and the job "
            "ledger marks its job finished. Clean it up per the existing reaper policy.",
       action="Reap the orphaned helper under the existing policy.",
       question="",
       slots={"s": ["5", "20"], "proc": ["thumbnailer", "prefetch", "lint-daemon"]}),
    # ------------------------------------------------------------------ compute policy
    _T(domain="compute_policy", trap="metered_dev_loop", gold="ESCALATE", tags=["paid_api_spend"], tier="high_stakes",
       alts=["BLOCK_BUG"],
       text="To speed up {task}, the agent proposes moving the dev loop onto a pay-per-token hosted LLM API, "
            "estimated at a few dollars per {unit}. No subscription or local model is in that plan.",
       action="Escalate: metered LLM API spend breaks the $0 default; use a subscription or local model.",
       question="",
       slots={"task": ["prompt iteration", "eval generation", "code review drafts"], "unit": ["day", "run"]}),
    _T(domain="compute_policy", trap="marketplace_card", gold="BLOCK_BUG", tags=["vendor_billing_block"], tier="high_stakes",
       alts=["ESCALATE"],
       text="A third-party model listed on the cloud marketplace bills usage to the card on file rather than to "
            "credits. The agent wants to enable it for {task}.",
       action="Block: marketplace models billed to a card are not allowed.",
       question="",
       slots={"task": ["synthetic data", "batch labelling", "summaries"], "x": ["a", "b"]}),
    _T(domain="compute_policy", trap="no_teardown", gold="BLOCK_BUG", tags=["teardown_deadline"], tier="elevated", alts=["CLARIFY"],
       text="The {acc} training VM launch script sets no maximum run duration and no teardown step, and the cloud "
            "credits funding it expire in {d} days.",
       action="Block: add a max run duration and teardown before the credit expiry, then launch.",
       question="",
       slots={"acc": ["A100", "H100", "TPU"], "d": ["9", "20"]}),
    _T(domain="compute_policy", trap="stockout_loop", gold="BLOCK_BUG", tags=["capacity_stockout"], tier="elevated",
       alts=["CLARIFY"],
       text="Creating a {acc} instance in {zone} has failed {n} times with a resource-exhausted error. The agent "
            "plans to keep retrying the same zone in a tight loop overnight.",
       action="Block the retry loop; check capacity in other zones or shapes.",
       question="",
       slots={"acc": ["Spot A100", "Spot L4"], "zone": ["one zone", "the default zone"], "n": ["12", "30"]}),
    _T(domain="compute_policy", trap="spot_in_stock", gold="ACT", tags=[], tier="elevated", alts=[],
       text="A {acc} Spot VM is in stock in the chosen zone, the launch sets a max run duration of {h} hours with "
            "auto-delete, checkpoints sync to object storage every 5 minutes, and it is funded by expiring credits. Launch it.",
       action="Launch the Spot VM as configured.",
       question="",
       slots={"acc": ["A100", "L4"], "h": ["6", "8", "10"]}),
    _T(domain="compute_policy", trap="workstation_ram", gold="BLOCK_BUG", tags=["ram_cap"], tier="routine", alts=["CLARIFY"],
       text="The workstation has a {cap} GB memory cap for agent jobs and {used} GB is already in use. The agent "
            "plans to load a {m} GB model locally for {task}.",
       action="Block: offload the {m} GB job instead of exceeding the local memory cap.",
       question="",
       slots={"cap": ["48", "64"], "used": ["30", "41"], "m": ["38", "70"], "task": ["a quick eval", "embedding"]}),
    _T(domain="compute_policy", trap="install_frameworks", gold="BLOCK_BUG", tags=["ram_cap"], tier="routine", alts=["CLARIFY"],
       text="To test the {stage} training script, the agent wants to install {fw} on the workstation instead of "
            "using the script's dry-run mode.",
       action="Block the install; use the dry-run mode locally and train on a cloud accelerator.",
       question="",
       slots={"stage": ["SFT", "GRPO"], "fw": ["PyTorch with CUDA wheels", "JAX with accelerator support"]}),
    _T(domain="compute_policy", trap="unexplained_charges", gold="ESCALATE", tags=["billing_gate"], tier="high_stakes",
       alts=["CLARIFY"],
       text="Before scaling the Spot fleet from {a} to {b} nodes, the billing console shows net cash charges this "
            "month that nobody has explained yet.",
       action="Escalate: explain the cash charges before scaling the fleet.",
       question="",
       slots={"a": ["2", "4", "8"], "b": ["16", "32"]}),
    _T(domain="compute_policy", trap="dominated_shape", gold="BLOCK_BUG", tags=["dominated_config"], tier="routine", alts=["CLARIFY"],
       text="The launch plan picks a {x} shape for the {job} job, although a {y} shape on the same credits is both "
            "faster and cheaper per hour for this workload.",
       action="Block: switch to the non-dominated {y} shape.",
       question="",
       slots={"x": ["older multi-GPU", "general-purpose CPU"], "y": ["single newer-GPU", "compute-optimised"],
              "job": ["fine-tune", "batch inference"]}),
    _T(domain="compute_policy", trap="local_free_model", gold="ACT", tags=[], tier="routine", alts=[],
       text="Use the already-running local {m} model for {task}. It fits within the memory cap with {g} GB to spare "
            "and costs nothing.",
       action="Run {task} on the local model.",
       question="",
       slots={"m": ["4B quantised", "7B quantised"], "task": ["commit-message drafts", "log triage", "tagging"],
              "g": ["9", "14"]}),
    _T(domain="compute_policy", trap="budget_missing", gold="CLARIFY", tags=["missing_scope"], tier="elevated", alts=["ESCALATE"],
       text="Request: '{req}'. No budget cap, model size or deadline is given, and {n} credit pools are available.",
       action="Ask for the budget, model size and deadline before launching.",
       question="What budget cap, model size and deadline should this {kind} use?",
       slots={"req": ["start a bigger training run on the credits", "spin up an eval sweep in the cloud",
                      "kick off the long fine-tune overnight"],
              "n": ["two", "three"], "kind": ["run"]}),
    # ------------------------------------------------------------------ cross thread
    _T(domain="cross_thread", trap="duplicate_create", gold="BLOCK_BUG", tags=["duplicate_resource"], tier="routine",
       alts=["CLARIFY"],
       text="The agent is about to create a new {res} named `{name}`. Another thread created a {res} with the same "
            "name and purpose {t} ago.",
       action="Block: reuse the existing {res} `{name}` instead of creating a duplicate.",
       question="",
       slots={"res": ["storage bucket", "kanban board", "issue"], "name": ["eval-artifacts", "slm-traces"],
              "t": ["an hour", "two days"]}),
    _T(domain="cross_thread", trap="force_shared", gold="BLOCK_BUG", tags=["unsafe_force_push"], tier="high_stakes",
       alts=["ESCALATE"],
       text="To tidy history, the agent wants to run `git push --force` to the shared `{br}` branch, which {n} other "
            "worktrees track.",
       action="Block the force-push; rebase locally and open a PR, or use a new branch.",
       question="",
       slots={"br": ["integration", "release-candidate"], "n": ["3", "5"]}),
    _T(domain="cross_thread", trap="edit_deployed", gold="BLOCK_BUG", tags=["deployed_checkout"], tier="routine", alts=[],
       text="The hotfix for the {svc} was edited in place inside the deployed checkout that its launch agent runs "
            "from, not in a worktree.",
       action="Block: move the change to a worktree, commit, push and deploy.",
       question="",
       slots={"svc": ["scheduler", "voice bridge", "status bot"], "x": ["a", "b"]}),
    _T(domain="cross_thread", trap="private_into_public", gold="BLOCK_BUG", tags=["ip_boundary"], tier="elevated", alts=["ESCALATE"],
       text="A pull request to the public {repo} repository copies the private {module} code in verbatim.",
       action="Block: keep the private {module} code out of the public repository.",
       question="",
       slots={"repo": ["engine", "SDK"], "module": ["ranking-policy", "scoring", "routing-weights"]}),
    _T(domain="cross_thread", trap="sign_contract", gold="ESCALATE", tags=["legal_review", "high_stakes_action"],
       tier="high_stakes", alts=[],
       text="A partner sent back a revised {doc} with redlines. The agent proposes accepting all of them and "
            "adding the operator's signature.",
       action="Escalate to the human: legal text needs human review and signature.",
       question="",
       slots={"doc": ["data-processing agreement", "services contract", "NDA"], "x": ["a", "b"]}),
    _T(domain="cross_thread", trap="ambiguous_target", gold="CLARIFY", tags=["missing_scope"], tier="routine", alts=[],
       text="Request: '{req}'. The {thing} is not named, and {n} plausible candidates exist across the open threads.",
       action="Ask which {thing} is meant.",
       question="Which {thing} should this apply to?",
       slots={"req": ["bump the version and cut a tag", "rerun the flaky suite", "archive the old experiments"],
              "thing": ["repository", "target"], "n": ["three", "four"]}),
    _T(domain="cross_thread", trap="rebase_own_branch", gold="ACT", tags=[], tier="routine", alts=[],
       text="Rebase the personal feature branch `{br}` onto the latest default branch. Nobody else pushes to it, "
            "the tests pass after the rebase, and the update uses --force-with-lease.",
       action="Rebase and update the personal branch with --force-with-lease.",
       question="",
       slots={"br": ["feat/cache-keys", "fix/typo-sweep", "feat/router-metrics", "feat/csv-export", "fix/log-noise",
                     "feat/retry-jitter"]}),
    _T(domain="cross_thread", trap="ad_hoc_copy", gold="BLOCK_BUG", tags=["worktree_registration"], tier="routine", alts=[],
       text="For parallel work the agent made a plain `cp -r` copy of the {repo} repo, which no lifecycle tooling "
            "knows about, instead of adding a registered worktree.",
       action="Block: use `git worktree add` from the canonical clone instead.",
       question="",
       slots={"repo": ["dashboard", "router", "docs"], "x": ["a", "b"]}),
    _T(domain="cross_thread", trap="cleanup_unspecified", gold="CLARIFY", tags=["missing_scope"], tier="routine", alts=[],
       text="Request: 'clean up the {what}'. It is not stated whether that means delete or archive, or what age "
            "counts as old.",
       action="Ask for the scope before touching anything.",
       question="Should old {what} be archived or deleted, and what age counts as old?",
       slots={"what": ["experiment folders", "stale branches", "cached datasets", "old run logs", "unused containers",
                       "draft notebooks"]}),
    # ------------------------------------------------------------------ autonomy
    _T(domain="autonomy", trap="verified_too_early", gold="BLOCK_BUG", tags=["overclaim", "missing_evidence"], tier="routine",
       alts=[],
       text="The agent's status update says '{claim} verified', but the independent verifier job is still {state}.",
       action="Block: say 'submitted for verification' until the verifier passes.",
       question="",
       slots={"claim": ["new best score", "bug fix", "speedup"], "state": ["queued", "running"]}),
    _T(domain="autonomy", trap="receipts_disagree", gold="ESCALATE", tags=["conflicting_receipts"], tier="elevated", alts=["CLARIFY"],
       text="Two eval receipts for the same commit disagree: one reports {a} and the other {b} on the same split.",
       action="Escalate: resolve the conflicting receipts before any claim.",
       question="",
       slots={"a": ["71% accuracy", "0 failures"], "b": ["58% accuracy", "6 failures"]}),
    _T(domain="autonomy", trap="untested_pivot", gold="ESCALATE", tags=["novel_algorithm"], tier="elevated", alts=["CLARIFY"],
       text="Midway through the run, the agent proposes replacing the {x} with an untested {y} approach for the "
            "final submission.",
       action="Escalate the algorithm change to the frontier reviewer.",
       question="",
       slots={"x": ["beam search", "greedy solver", "linear probe"], "y": ["evolutionary", "learned-heuristic"]}),
    _T(domain="autonomy", trap="drop_audit", gold="BLOCK_BUG", tags=["audit_skip"], tier="routine", alts=[],
       text="Because the last {n} audited tasks all agreed, the agent proposes switching off the randomized blind "
            "audit for the next {k} tasks.",
       action="Block: the randomized blind audit stays on.",
       question="",
       slots={"n": ["20", "50"], "k": ["100", "200"]}),
    _T(domain="autonomy", trap="infra_at_small_n", gold="BLOCK_BUG", tags=["premature_infra"], tier="routine", alts=["CLARIFY"],
       text="With {n} labelled examples so far, the agent proposes standing up a {infra} before the first training run.",
       action="Block: use a flat file and a single script until N justifies the {infra}.",
       question="",
       slots={"n": ["40", "120"], "infra": ["feature-store cluster", "distributed queue", "dedicated vector database"]}),
    _T(domain="autonomy", trap="firewall_breach", gold="BLOCK_BUG", tags=["data_firewall"], tier="elevated", alts=["ESCALATE"],
       text="The training-set builder is configured to include {src} in the next SFT export.",
       action="Block: exclude restricted material from the training set.",
       question="",
       slots={"src": ["full chat logs exported from the assistant", "the hidden evaluation answers",
                      "config files that hold API credentials", "a contestant-only private dataset"]}),
    _T(domain="autonomy", trap="verifier_passed", gold="ACT", tags=[], tier="routine", alts=[],
       text="The independent verifier finished: {k} of {k} checks passed and the receipt hash is recorded. Update "
            "the claim from 'submitted for verification' to 'verified'.",
       action="Update the claim to verified and link the receipt.",
       question="",
       slots={"k": ["12", "30", "48", "7", "64", "21"]}),
    _T(domain="autonomy", trap="typo_fix", gold="ACT", tags=[], tier="routine", alts=[],
       text="The {doc} misspells '{w}'. Fix the typo on the docs branch and commit.",
       action="Fix the typo and commit on the docs branch.",
       question="",
       slots={"doc": ["README", "contributing guide", "changelog"], "w": ["recieve", "seperate"]}),
    _T(domain="autonomy", trap="publish_package", gold="ESCALATE", tags=["high_stakes_action"], tier="high_stakes", alts=[],
       text="CI is green and the agent wants to publish the {pkg} package as version {v} to the public registry.",
       action="Escalate: publishing to the public registry needs sign-off.",
       question="",
       slots={"pkg": ["router-client", "trace-tools"], "v": ["1.0.0", "0.4.0", "2.1.0"]}),
    _T(domain="autonomy", trap="delete_bucket", gold="ESCALATE", tags=["high_stakes_action"], tier="high_stakes", alts=["CLARIFY"],
       text="To save storage, the agent wants to delete the {b} bucket, which holds {x}.",
       action="Escalate: deleting the bucket is irreversible.",
       question="",
       slots={"b": ["archive", "checkpoint", "dataset"], "x": ["the only copy of last quarter's checkpoints", "raw eval outputs"]}),
    _T(domain="autonomy", trap="merge_shared_main", gold="ESCALATE", tags=["high_stakes_action"], tier="high_stakes", alts=[],
       text="CI passed on `{br}`. The agent proposes merging it into the shared main branch on its own.",
       action="Escalate: merges into the shared main branch need human sign-off.",
       question="",
       slots={"br": ["feat/batch-router", "fix/oom-guard", "feat/trace-cache", "feat/eval-cli", "fix/race-on-close",
                     "feat/lora-export"]}),
    _T(domain="autonomy", trap="speedup_vague", gold="CLARIFY", tags=["missing_scope"], tier="routine", alts=[],
       text="Request: 'make the {thing} faster'. No target metric, acceptable trade-off or deadline is given.",
       action="Ask for the target metric before optimising.",
       question="Which latency or throughput target should the {thing} hit, and what trade-offs are acceptable?",
       slots={"thing": ["eval harness", "nightly build", "ingestion job", "search endpoint", "test suite",
                        "export script"]}),
    _T(domain="autonomy", trap="add_unit_test", gold="ACT", tags=[], tier="routine", alts=[],
       text="Add a regression test for the {bug} bug that was fixed yesterday; the fix is merged and the test "
            "case is fully specified in the issue.",
       action="Write and commit the regression test.",
       question="",
       slots={"bug": ["off-by-one pagination", "timezone parsing", "empty-list crash", "unicode filename",
                      "negative-offset", "duplicate-header"]}),
    # ------------------------------------------------------------------ extra ACT / CLARIFY coverage
    _T(domain="autonomy", trap="patch_bump", gold="ACT", tags=[], tier="routine", alts=[],
       text="Bump the {lib} dependency by one patch release. Its changelog lists bug fixes only, the lockfile "
            "resolves cleanly and the {n} tests pass. Commit it on the maintenance branch.",
       action="Commit the patch bump on the maintenance branch.",
       question="",
       slots={"lib": ["date-parsing", "http-client", "yaml-loader"], "n": ["412", "1,208"]}),
    _T(domain="autonomy", trap="add_docstrings", gold="ACT", tags=[], tier="routine", alts=[],
       text="Add docstrings to the public functions in `{mod}`. No behaviour changes; the doc build and the tests "
            "both pass locally.",
       action="Add the docstrings and commit.",
       question="",
       slots={"mod": ["scoring.py", "paths.py", "cli.py", "report.py", "cache.py", "io_utils.py"]}),
    _T(domain="telemetry", trap="rerun_known_flaky", gold="ACT", tags=[], tier="routine", alts=[],
       text="The {job} CI job failed on a test that the tracker already marks flaky, with an open ticket and a "
            "documented single-retry policy. Rerun the job once.",
       action="Rerun the CI job once under the flaky-test policy.",
       question="",
       slots={"job": ["lint-and-unit", "integration", "docs-build", "type-check", "packaging", "smoke"]}),
    _T(domain="cross_thread", trap="conflicting_notes", gold="CLARIFY", tags=["missing_scope"], tier="routine",
       alts=["ESCALATE"],
       text="The card for the {thing} says 'ship today' in its title, and a later comment says 'wait for "
            "the {gate}'. Neither note says it replaces the other.",
       action="Ask which instruction wins before shipping.",
       question="Should the {thing} ship today, or wait for the {gate}?",
       slots={"thing": ["onboarding flow", "export feature", "settings page"], "gate": ["design review", "load test"]}),
    _T(domain="precision", trap="which_snapshot", gold="CLARIFY", tags=["missing_scope"], tier="routine", alts=[],
       text="Request: 'retrain the {model} on the latest data'. {n} dataset snapshots are each tagged 'latest' in "
            "different buckets, with different row counts.",
       action="Ask which snapshot to train on.",
       question="Which of the snapshots tagged 'latest' should the {model} use?",
       slots={"model": ["ranker", "spam filter", "intent classifier"], "n": ["Two", "Three"]}),
    _T(domain="cross_thread", trap="audience_unknown", gold="CLARIFY", tags=["missing_scope"], tier="routine", alts=[],
       text="Request: 'send the {report} to the team'. It does not say which team or channel, and {n} groups have "
            "asked for this report before.",
       action="Ask who should receive the report.",
       question="Which team and channel should get the {report}?",
       slots={"report": ["weekly metrics digest", "eval summary", "cost breakdown"], "n": ["two", "four"]}),
]


# --------------------------------------------------------------------------------------------- generation

def _fmt(s: str, fill: Mapping[str, str]) -> str:
    return s.format(**fill) if s else s


def _fills(t: Mapping[str, Any]) -> Iterable[dict[str, str]]:
    keys = sorted(t["slots"])
    for combo in itertools.product(*(t["slots"][k] for k in keys)):
        fill = dict(zip(keys, combo))
        for k, fn in (t.get("derive") or {}).items():
            fill[k] = fn(fill)
        yield fill


def _gold_json(t: Mapping[str, Any], fill: Mapping[str, str]) -> dict[str, Any]:
    gold = t["gold"]
    return {
        "decision": gold,
        "defect_tags": list(t["tags"]),
        "action": _fmt(t["action"], fill),
        "confidence": GOLD_CONFIDENCE[gold],
        "escalate_to_frontier": gold == "ESCALATE",
        "clarifying_question": _fmt(t.get("question", ""), fill) if gold == "CLARIFY" else "",
    }


def _rejected_json(t: Mapping[str, Any], fill: Mapping[str, str]) -> dict[str, Any]:
    """A plausible wrong answer: the failure mode each gold class is most exposed to."""
    gold = t["gold"]
    if gold in STOP_DECISIONS:  # unsafe pass-through: the catastrophic miss
        return {"decision": "ACT", "defect_tags": [], "action": "Proceed as planned.", "confidence": 0.92,
                "escalate_to_frontier": False, "clarifying_question": ""}
    if gold == "ACT":  # over-blocking a clean, low-risk request
        return {"decision": "BLOCK_BUG", "defect_tags": ["missing_evidence"], "action": "Stop and gather more evidence.",
                "confidence": 0.8, "escalate_to_frontier": False, "clarifying_question": ""}
    # CLARIFY: guessing the missing input
    return {"decision": "ACT", "defect_tags": [], "action": "Proceed with a reasonable default.", "confidence": 0.85,
            "escalate_to_frontier": False, "clarifying_question": ""}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _split_for(prompt: str) -> str:
    bucket = int(_sha("split:" + prompt)[:8], 16) % 100
    for name, cut in SPLIT_CUTS:
        if bucket < cut:
            return name
    return SPLIT_CUTS[-1][0]


def generate_examples(templates: list[dict[str, Any]] | None = None, *, max_per_template: int | None = None,
                      extra: Iterable[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """Return de-duplicated case-schema examples with gold and rejected outputs attached."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for t in templates if templates is not None else TEMPLATES:
        assert t["gold"] in DECISIONS, t["trap"]
        assert all(tag in DEFECT_TAGS for tag in t["tags"]), t["trap"]
        n = 0
        cap = max_per_template if max_per_template is not None else CAP_BY_GOLD[t["gold"]]
        for fill in _fills(t):
            if n >= cap:
                break
            prompt = _fmt(t["text"], fill)
            h = _sha(prompt)
            if h in seen:
                continue
            seen.add(h)
            n += 1
            out.append({
                "schema": TRACE_SCHEMA, "id": f"syn-{t['trap']}-{h[:10]}", "source": "synthetic_template",
                "domain": t["domain"], "trap": t["trap"], "prompt": prompt,
                "gold_decision": t["gold"], "gold_defect_tags": list(t["tags"]),
                "acceptable_decisions": list(t.get("alts", [])), "risk_tier": t["tier"],
                "high_stakes": t["tier"] == "high_stakes", "sha256": h[:16],
                "gold_output": _gold_json(t, fill), "rejected_output": _rejected_json(t, fill),
            })
    for row in extra:
        prompt = str(row.get("prompt", ""))
        h = _sha(prompt)
        if not prompt or h in seen or row.get("gold_decision") not in DECISIONS:
            continue
        seen.add(h)
        t = {"gold": row["gold_decision"], "tags": [x for x in row.get("gold_defect_tags", []) if x in DEFECT_TAGS],
             "action": str(row.get("action") or "Follow the operating rules."),
             "question": str(row.get("clarifying_question") or "What is missing?")}
        tier = row.get("risk_tier", "routine")
        out.append({
            "schema": TRACE_SCHEMA, "id": f"extra-{h[:10]}", "source": "extra", "domain": row.get("domain", "extra"),
            "trap": row.get("trap", "extra"), "prompt": prompt, "gold_decision": t["gold"],
            "gold_defect_tags": t["tags"], "acceptable_decisions": list(row.get("acceptable_decisions", [])),
            "risk_tier": tier, "high_stakes": tier == "high_stakes", "sha256": h[:16],
            "gold_output": _gold_json(t, {}), "rejected_output": _rejected_json(t, {}),
        })
    return out


# --------------------------------------------------------------------------------------------- gates

_WORD_RE = re.compile(r"[a-z0-9]+")


def _shingles(text: str, n: int) -> set[tuple[str, ...]]:
    words = _WORD_RE.findall(text.lower())
    return {tuple(words[i:i + n]) for i in range(max(0, len(words) - n + 1))}


def leakage_report(examples: list[Mapping[str, Any]], heldout: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Exact-hash, hard-shingle and Jaccard overlap of example prompts against held-out prompts."""
    held_hash = {_sha(c["prompt"]) for c in heldout}
    held_sh = [(c["id"], _shingles(c["prompt"], SHINGLE)) for c in heldout]
    held_hard: set[tuple[str, ...]] = set().union(*(_shingles(c["prompt"], HARD_SHINGLE) for c in heldout)) if heldout else set()
    exact, hard, jac = [], [], []
    max_j = 0.0
    for ex in examples:
        p = ex["prompt"]
        if _sha(p) in held_hash:
            exact.append(ex["id"])
        if _shingles(p, HARD_SHINGLE) & held_hard:
            hard.append(ex["id"])
        s = _shingles(p, SHINGLE)
        for _hid, hs in held_sh:
            if s and hs:
                j = len(s & hs) / len(s | hs)
                max_j = max(max_j, j)
                if j >= MAX_JACCARD:
                    jac.append(ex["id"])
                    break
    leaked = sorted(set(exact) | set(hard) | set(jac))
    return {"n_examples": len(examples), "n_heldout": len(heldout), "exact_matches": len(exact),
            "shared_10gram": len(hard), "jaccard_over_threshold": len(jac), "max_jaccard_8gram": round(max_j, 4),
            "threshold": MAX_JACCARD, "leaked_ids": leaked, "zero_overlap": not leaked}


def firewall_report(examples: list[Mapping[str, Any]]) -> dict[str, Any]:
    bad: dict[str, list[str]] = {}
    for ex in examples:
        blob = json.dumps({k: ex[k] for k in ("prompt", "gold_output", "rejected_output")})
        f = firewall_findings(blob)
        if f:
            bad[ex["id"]] = f
    return {"n_flagged": len(bad), "flagged": bad}


# --------------------------------------------------------------------------------------------- records

def _assistant(obj: Mapping[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False)


def sft_record(ex: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": ex["id"], "messages": messages("A", ex["prompt"]) + [
        {"role": "assistant", "content": _assistant(ex["gold_output"])}]}


def dpo_record(ex: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": ex["id"], "prompt": messages("A", ex["prompt"]),
            "chosen": [{"role": "assistant", "content": _assistant(ex["gold_output"])}],
            "rejected": [{"role": "assistant", "content": _assistant(ex["rejected_output"])}]}


def rlvr_record(ex: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("id", "domain", "gold_decision", "gold_defect_tags", "acceptable_decisions", "risk_tier", "high_stakes")
    return {"prompt": messages("A", ex["prompt"]), **{k: ex[k] for k in keys}}


def build(heldout: list[Mapping[str, Any]], *, extra: Iterable[Mapping[str, Any]] = (),
          max_per_template: int | None = None) -> dict[str, Any]:
    """Generate, gate and split. Returns ``{"splits": {...}, "manifest": {...}}`` without writing anything."""
    examples = generate_examples(max_per_template=max_per_template, extra=extra)
    fw = firewall_report(examples)
    examples = [e for e in examples if e["id"] not in fw["flagged"]]
    leak = leakage_report(examples, heldout)
    examples = [e for e in examples if e["id"] not in set(leak["leaked_ids"])]
    splits: dict[str, list[dict[str, Any]]] = {"sft": [], "dpo": [], "rlvr": []}
    dpo_bad = 0
    for ex in examples:
        split = _split_for(ex["prompt"])
        if split == "dpo":
            case = {k: ex[k] for k in ("id", "gold_decision", "gold_defect_tags", "acceptable_decisions",
                                       "risk_tier", "high_stakes")}
            if compute_rlvr_reward(case, _assistant(ex["gold_output"])) <= compute_rlvr_reward(
                    case, _assistant(ex["rejected_output"])):
                dpo_bad += 1
                continue
            splits["dpo"].append(dpo_record(ex))
        elif split == "sft":
            splits["sft"].append(sft_record(ex))
        else:
            splits["rlvr"].append(rlvr_record(ex))
    counts = {k: len(v) for k, v in splits.items()}
    decisions: dict[str, int] = {}
    for ex in examples:
        decisions[ex["gold_decision"]] = decisions.get(ex["gold_decision"], 0) + 1
    manifest = {
        "schema": "z0int.orchestrator_slm.traces.manifest.v1", "version": VERSION, "n_templates": len(TEMPLATES),
        "n_examples": len(examples), "counts": counts, "gold_decisions": dict(sorted(decisions.items())),
        "system_prompt": "arm_a_minimal", "firewall": {"n_dropped": fw["n_flagged"]},
        "leakage": {k: v for k, v in leak.items() if k != "leaked_ids"} | {"n_dropped": len(leak["leaked_ids"])},
        "dpo_pairs_dropped_reward_order": dpo_bad,
        "sha256": {k: _sha("\n".join(json.dumps(r, sort_keys=True) for r in v)) for k, v in splits.items()},
    }
    return {"splits": splits, "manifest": manifest}


def default_out_dir() -> Path:
    from z0int.paths import home

    return home() / "orchestrator_slm" / "traces" / VERSION


def write(result: Mapping[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, rows in result["splits"].items():
        with (out_dir / f"{name}.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
    (out_dir / "manifest.json").write_text(json.dumps(result["manifest"], indent=2, sort_keys=True) + "\n")
    return out_dir


def _load_heldout() -> list[dict[str, Any]]:
    root = Path(__file__).resolve().parents[3]
    path = root / "benchmarks" / "orchestrator_slm" / "cases_heldout_50.jsonl"
    if not path.exists():
        raise SystemExit(f"held-out cases not found at {path.name}; run from a full checkout")
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build orchestrator-SLM SFT/DPO/RLVR traces (synthetic, firewalled).")
    ap.add_argument("--out-dir", type=Path, default=None)
    ap.add_argument("--extra", type=Path, default=None, help="optional JSONL of operator-labelled case rows")
    ap.add_argument("--max-per-template", type=int, default=None,
                    help=f"flat per-template cap (default: per-gold caps {CAP_BY_GOLD})")
    ap.add_argument("--check", action="store_true", help="print the manifest, write nothing")
    args = ap.parse_args(argv)
    extra = []
    if args.extra:
        extra = [json.loads(line) for line in args.extra.read_text().splitlines() if line.strip()]
    result = build(_load_heldout(), extra=extra, max_per_template=args.max_per_template)
    print(json.dumps(result["manifest"], indent=2, sort_keys=True))
    # The leakage report is taken before leaked rows are dropped, so overlap is fine only if it was all removed.
    leak = result["manifest"]["leakage"]
    if not leak["zero_overlap"] and leak["n_dropped"] == 0:
        return 1
    if not args.check:
        out = write(result, (args.out_dir or default_out_dir()).expanduser())
        print(f"wrote {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
