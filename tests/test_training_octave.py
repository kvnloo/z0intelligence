import hashlib
import json
import sys
from types import SimpleNamespace

import pytest

from z0int.training.octave_bridge import dispatch, study

o = pytest.importorskip("octave")


def config():
    return {
        "splits": {s.value: {s.value: s.value} for s in o.EvalSplit},
        "accuracy_floor": 1,
    }


def test_overlap_and_cut():
    data = config()
    assert not study(o, data)["cutlist"].check("ple-eval-only").passed
    data["splits"]["sealed"]["sealed"] = "val"
    with pytest.raises(o.SplitPolicyError):
        study(o, data)


def test_engine(tmp_path):
    class Panel(o.InMemoryTargetAdapter):
        def eval_tier_s(self, artifact):
            m = super().eval_tier_s(artifact)
            return o.Measurement(
                True,
                m.value,
                m.descriptor,
                raw=(o.RawObservation("val", "val", {"correct": m.value}),),
            )

        def eval_tier_b(self, artifact, seed):
            return self.eval_tier_s(artifact)

        def eval_split(self, artifact, split, seed):
            return o.Measurement(
                True, 1, raw=(o.RawObservation(split, split, {"correct": 1}),)
            )

    target = Panel(objective=lambda p: p[0], lower_is_better=False)
    with o.OctaveEngine(target, tmp_path, **study(o, config())) as e:
        base = e.start(target.encode([0.0, 0.0]))
        src = target.encode([1.0, 0.0])
        assert e.step(src).promoted
        plan = o.SplitPlan("tier_b", "cert", e.plan.manifests)
        panel = o.CertPanel("cert", plan.manifest_digest)
        assert e.certify(src, panel, plan).verdict == "PASS"
        with pytest.raises(o.CertBudgetExhausted):
            e.certify(src, panel, plan)
        assert e.rollback() == base


def test_command(tmp_path):
    script = tmp_path / "evaluate.py"
    script.write_text("""import sys,json
path,seed,split=sys.argv[1:]
print(json.dumps(dict(value=99,raw=[dict(item_id=split,group_id=split,values=dict(correct=json.load(open(path))[0]))])))
""")
    packet = tmp_path / "packet"
    packet.write_text(json.dumps(dict(config(), command=[sys.executable, str(script)])))
    args = SimpleNamespace(
        prereg=packet,
        sha=hashlib.sha256(packet.read_bytes()).hexdigest(),
        dataset=[],
        file=tmp_path / "recipe",
        execute=False,
        action="init",
        octave_path=None,
    )
    args.file.write_text("[0]")
    assert dispatch(tmp_path, args)["dry_run"] and not (tmp_path / "octave").exists()
    args.execute = True
    base = dispatch(tmp_path, args)["baseline"]
    args.file.write_text("[1]")
    args.action = "run"
    assert dispatch(tmp_path, args)["promoted"]
    args.action = "certify"
    assert dispatch(tmp_path, args)["verdict"] == "PASS"
    args.action = "rollback"
    assert dispatch(tmp_path, args)["champion"] == base
