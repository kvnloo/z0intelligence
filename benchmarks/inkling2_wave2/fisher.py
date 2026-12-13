"""Prompt next-token empirical Fisher and paired affine round-trip diagnostics."""

import json
import re
from pathlib import Path

import torch


def quant(x, bits):
    if bits == 16:
        return x
    groups = x.float().view(-1, 64)
    low = groups.amin(1, keepdim=True)
    step = ((groups.amax(1, keepdim=True) - low) / (2**bits - 1)).clamp_min(1e-12)
    return (((groups - low) / step).round() * step + low).view_as(x).to(x.dtype)


def policies(cost):
    layers = range(24)
    benefit = sorted(layers, key=lambda i: cost[i][6] - cost[i][8], reverse=True)
    return {
        "uniform8": [8] * 25,
        "protect_gate": [8] * 22 + [16, 16, 8],
        "loop_mixed_6_8": [8] * 6 + [6] * 12 + [8] * 7,
        "loop_mixed_4_8": [8] * 6 + [4] * 12 + [8] * 7,
        "fisher": [8 if i in benefit[:12] else 6 for i in layers] + [8],
    }


def projections(model, grad):
    model.requires_grad_(False)
    weights = []
    for name, mod in model.named_modules():
        match = re.search(
            r"\.layers\.(\d+)\.self_attn\.(?:[qkvo]_proj\.linear|o_proj\.gate_proj)$",
            name,
        )
        if name == "lm_head" or (
            match and "vision" not in name and "visual" not in name
        ):
            i = 24 if name == "lm_head" else int(match[1])
            weights.append(
                (i, mod.weight.requires_grad_(grad), mod.weight.detach().cpu().clone())
            )
    if [sum(i == j for i, _, _ in weights) for j in range(25)] != [5] * 24 + [1]:
        raise ValueError("projection coverage")
    return weights


def apply_bits(weights, bits):
    if len(bits) != 25 or not set(bits) <= {4, 6, 8, 16}:
        raise ValueError("invalid layer bits")
    with torch.no_grad():
        for i, w, orig in weights:
            for dst, src in zip(w.split(2048), orig.split(2048), strict=True):
                dst.copy_(quant(src.to(w.device), bits[i]))


def measure(model, tok, rows, pulse):
    weights = projections(model, True)
    cost = [{b: 0.0 for b in (4, 6, 8, 16)} for _ in range(25)]
    norms = [0.0] * 25

    def examples(bench, start, count):
        group = [r for r in rows if r["bench"] == bench]
        for row in group[start : start + count]:
            yield (
                tok(row["messages"][-1]["content"], return_tensors="pt")
                .input_ids[:, -65:]
                .to(model.get_input_embeddings().weight.device)
            )

    def logits(ids):
        return (
            model(input_ids=ids[:, :-1], use_cache=False, logits_to_keep=16)
            .logits[0]
            .float()
        )

    for bench in ("dev_aime", "dev_lcb", "humaneval", "math500"):
        ids = next(examples(bench, 0, 1))
        z = logits(ids)
        loss = torch.nn.functional.cross_entropy(z, ids[0, -len(z) :].to(z.device))
        loss.backward()
        for i, w, _ in weights:
            for x, g in zip(w.detach().split(2048), w.grad.split(2048), strict=True):
                sq = g.float().square()
                norms[i] += sq.sum().item() / 4
                for b in (4, 6, 8):
                    cost[i][b] += (
                        sq * (quant(x, b).float() - x.float()).square()
                    ).sum().item() / 4
            w.grad = None
        print(bench, loss.item(), flush=True)
        pulse.touch()
    out = Path("/var/lib/w2")
    profiles = policies(cost)
    (out / "sensitivity.json").write_text(
        json.dumps(
            {"cost": cost, "mean_squared_norm": norms, "profiles": profiles},
            allow_nan=False,
        )
    )
    inputs = [
        ids for b in ("dev_aime", "dev_lcb", "ifeval") for ids in examples(b, 1, 8)
    ]
    with torch.no_grad(), (out / "divergence.jsonl").open("x", buffering=1) as f:
        refs = []
        for ids in inputs:
            refs.append(logits(ids).cpu())
            pulse.touch()
        for name, bits in {"aa": [16] * 25, **profiles}.items():
            apply_bits(weights, bits)
            for j, (ids, ref) in enumerate(zip(inputs, refs, strict=True)):
                actual = logits(ids).cpu()
                vals = ref.topk(2).values
                near = vals[:, 0] - vals[:, 1] <= 0.5
                diff = ref.argmax(1) != actual.argmax(1)
                kl = torch.nn.functional.kl_div(
                    actual.log_softmax(1).double(),
                    ref.log_softmax(1).double(),
                    log_target=True,
                    reduction="batchmean",
                )
                rec = {
                    "profile": name,
                    "sample": j,
                    "n": len(ref),
                    "kl": kl.item(),
                    "near": near.sum().item(),
                    "near_flip": (near & diff).sum().item(),
                    "large_flip": (~near & diff).sum().item(),
                }
                print(json.dumps(rec, allow_nan=False), file=f)
                pulse.touch()
            print(name, flush=True)
