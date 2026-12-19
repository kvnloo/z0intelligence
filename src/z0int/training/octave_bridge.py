"""One frozen command and split family per local Octave study."""

import hashlib
import importlib
import json
import sys
from dataclasses import asdict, replace
from pathlib import Path

from .guard import RESTRICTED_URI_PATTERNS, assert_training_clean, verify_packet
from .registry import atomic, locked


def load(path=None):
    if path:
        path = Path(path).resolve(strict=True)
        if not (path / "octave/__init__.py").is_file():
            raise ValueError("expected an octave checkout")
        sys.path.insert(0, str(path))
    try:
        o = importlib.import_module("octave")
    except ImportError as exc:
        raise RuntimeError("install kvnloo/octave or supply --octave-path") from exc
    finally:
        if path:
            sys.path.pop(0)
    if path and Path(o.__file__ or "").resolve().parent != path / "octave":
        raise ValueError("different Octave already loaded")
    return o


def accuracy(rows):
    bits = [r.values["correct"] for r in rows]
    if not set(bits) <= {0, 1}:
        raise ValueError("nonbinary observation")
    return {"accuracy": sum(bits) / len(bits)}


def study(o, config):
    splits = config["splits"]
    if set(splits) != {s.value for s in o.EvalSplit}:
        raise ValueError("expected train, val, cert and sealed")
    manifests = tuple(
        o.SplitManifest(s, tuple(items), tuple(items.values()))
        for s, items in splits.items()
        if items
    )
    o.verify_disjoint(manifests, required=tuple(o.EvalSplit))
    cuts = o.cutlist.introspection_rules()
    for name, rx in RESTRICTED_URI_PATTERNS:
        cuts.add(name, "(?i)" + rx.pattern, "restricted input", "training.guard")
    bound = config["accuracy_floor"]
    if type(bound) not in (int, float) or not 0 < bound <= 1:
        raise ValueError("invalid accuracy floor")
    return {
        "split_plan": o.SplitPlan("tier_b", "val", manifests),
        "cutlist": cuts,
        "reducer": o.ReducerSpec(
            "exact-v1", frozenset({"accuracy"}), accuracy, "accuracy"
        ),
        "constraints": [o.floor("quality", "accuracy", bound)],
        "funnel": o.FunnelConfig(scheme=config.get("scheme", "ABBA"), relative=False),
    }


def target(o, command, plan, reducer):
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(x, str) and x for x in command)
    ):
        raise ValueError("expected trusted evaluator argv")

    class PanelCommand(o.CommandTargetAdapter):
        def _measure(self, argv, artifact, seed, **extra):
            result = super()._measure(argv, artifact, seed, **extra)
            expected = plan.manifest(extra.get("split", "val")).pairs()
            if not result.ok or sorted(
                (r.item_id, r.group_id) for r in result.raw or ()
            ) != list(expected):
                return o.Measurement(False, detail="failed or incomplete panel")
            metrics = o.reduce_metrics(result.raw, reducer)
            return replace(result, value=metrics["accuracy"], metrics=metrics)

    args = [*command, "{artifact}", "{seed}"]
    return PanelCommand(
        tier_s=args + ["val"],
        tier_b=args + ["val"],
        split_cmd=args + ["{split}"],
        metric="accuracy",
        lower_is_better=False,
    )


def dispatch(directory, args):
    work = directory / "octave"
    snapshot = work / "status.json"
    if args.action == "status":
        return json.loads(snapshot.read_text())
    if not args.prereg or not args.sha:
        raise ValueError("--prereg and --sha required")
    config = verify_packet(args.prereg, args.sha, args.dataset)
    o = load(args.octave_path)
    options = study(o, config)
    plan = options["split_plan"]
    adapter = target(o, config["command"], plan, options["reducer"])
    source = b""
    if args.action in ("init", "run"):
        if not args.file:
            raise ValueError("--file recipe required")
        assert_training_clean(paths=[args.file])
        source = args.file.read_bytes()
        recipe = json.dumps(json.loads(source), ensure_ascii=False)
        assert_training_clean(dataset_ids=[recipe])
        if not options["cutlist"].check(recipe).passed:
            raise ValueError("recipe rejected by cut-list")
    if not args.execute:
        return {"dry_run": True, "action": args.action, "val": plan.manifest_digest}
    with locked(work):
        pin = work / "study.sha256"
        if not pin.exists() and args.action == "init":
            atomic(pin, args.sha)
        if pin.read_text() != args.sha:
            raise ValueError("study changed")
        with o.OctaveEngine(adapter, work, **options) as engine:
            if args.action == "init":
                result = {"baseline": engine.start(source)}
            elif args.action == "run":
                step = engine.step(source)
                result = asdict(step)
                if step.promoted and step.verdict == o.KEEP:
                    atomic(work / "keep.sha256", engine.champion_sha())
            elif args.action == "rollback":
                result = {"champion": engine.rollback()}
            else:
                source = engine.champion_source()
                if (work / "keep.sha256").read_text() != hashlib.sha256(
                    source
                ).hexdigest():
                    raise ValueError("requires a Dev KEEP")
                cert = o.SplitPlan("tier_b", "cert", plan.manifests)
                panel = o.CertPanel("cert", cert.manifest_digest)
                result = asdict(engine.certify(source, panel, cert))
            atomic(snapshot, json.dumps(engine.status(), allow_nan=False))
            return result
