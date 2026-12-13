"""Matched attention-only rank-eight updates with a frozen gate and experts."""

import hashlib
import json
import re
from pathlib import Path

import torch
from guard import assert_training_clean


class Residual(torch.nn.Module):
    def __init__(self, base):
        super().__init__()
        self.base = base
        self.down = torch.nn.Linear(
            base.in_features, 8, bias=False, device=base.weight.device
        )
        self.up = torch.nn.Linear(
            8, base.out_features, bias=False, device=base.weight.device
        )
        torch.nn.init.zeros_(self.up.weight)

    def forward(self, x):
        return self.base(x) + 2 * self.up(self.down(x.float())).to(x.dtype)


def train(model, tok, arm, pulse):
    path = Path("train.jsonl")
    assert_training_clean(jsonl_files=[path])
    raw = path.read_bytes()
    if (
        hashlib.sha256(raw).hexdigest()
        != "61f41671bc3a0b5acda44f94e80f6b15aed9e9d41a956e4282102d303dc35e9f"
    ):
        raise ValueError("training pin")
    rows = list(map(json.loads, raw.splitlines()))
    model.requires_grad_(False)
    torch.manual_seed(217)
    groups = [[], []]
    for name, mod in list(model.named_modules()):
        match = re.search(r"\.layers\.(\d+)\.self_attn\.[qkvo]_proj\.linear$", name)
        if not match or "visual" in name or "vision" in name or int(match[1]) >= 22:
            continue
        layer = int(match[1])
        adapter = Residual(mod)
        model.set_submodule(name, adapter)
        groups[int(6 <= layer < 18)].extend([adapter.down.weight, adapter.up.weight])
    if list(map(len, groups)) != [80, 96]:
        raise ValueError("adapter coverage")
    opt = torch.optim.AdamW(
        [
            {"params": groups[0], "lr": 1e-4},
            {"params": groups[1], "lr": 6e-5 if arm == "T1" else 1e-4},
        ],
        weight_decay=0.0,
    )
    params = {k: v for k, v in model.named_parameters() if v.requires_grad}
    out = Path("/var/lib/w2")
    for j, row in enumerate(rows, 1):
        prompt = (
            tok.apply_chat_template(
                [{"role": "user", "content": row["prompt"]}],
                tokenize=False,
                add_generation_prompt=True,
                reasoning_effort="none",
                enable_thinking=False,
            )
            + "<|message_model|><|content_text|>"
        )
        context = tok.encode(prompt, add_special_tokens=False)
        labels = tok.encode(row["answer"], add_special_tokens=False) + [200006]
        ids = torch.tensor(
            [context + labels], device=model.get_input_embeddings().weight.device
        )
        opt.zero_grad(set_to_none=True)
        logits = (
            model(input_ids=ids[:, :-1], use_cache=False, logits_to_keep=len(labels))
            .logits[0]
            .float()
        )
        loss = torch.nn.functional.cross_entropy(
            logits, ids[0, -len(labels) :].to(logits.device)
        )
        loss.backward()
        norm = torch.nn.utils.clip_grad_norm_(
            list(params.values()), 1.0, error_if_nonfinite=True
        )
        opt.step()
        pulse.touch()
        print(arm, j, loss.item(), norm.item(), flush=True)
        if j % 4 == 0:
            tmp = out / ".weights.tmp"
            torch.save({k: v.detach().cpu() for k, v in params.items()}, tmp)
            tmp.replace(out / "weights.pt")
            print(
                "checkpoint",
                j,
                hashlib.sha256((out / "weights.pt").read_bytes()).hexdigest(),
                flush=True,
            )
    model.requires_grad_(False).eval()
