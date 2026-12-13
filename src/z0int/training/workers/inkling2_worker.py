"""Rung 1: qualify Transformers' Inkling2Loop BF16 conversion on SM80."""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

if __package__:
    from ..guard import assert_training_clean
else:
    from guard import assert_training_clean


def lr_scale(name):
    if ".layers." not in name:
        return 1.0
    index = int(name.split(".layers.")[1].split(".")[0])
    if not 0 <= index < 24:
        raise ValueError("unknown layer")
    if index >= 22 or "vision" in name or "visual" in name:
        return 0.0
    return 0.6 if 6 <= index < 18 else 1.0


def checkpoint(uri, manifest_sha):
    assert_training_clean(gcs_uris=[uri])
    folder = Path("/var/tmp/inkling")
    folder.mkdir(exist_ok=False)
    raw = subprocess.check_output(
        ["gcloud", "storage", "cat", uri + "/SHA256.json"], timeout=30
    )
    if hashlib.sha256(raw).hexdigest() != manifest_sha:
        raise ValueError("manifest changed")
    hashes = json.loads(raw)
    if "config.json" not in hashes or not any(
        n.endswith(".safetensors") for n in hashes
    ):
        raise ValueError("incomplete checkpoint")
    pulse = Path(os.environ["HEARTBEAT"])
    for name, digest in hashes.items():
        if not re.fullmatch(r"[\w./-]+", name) or {"", ".", ".."} & set(
            name.split("/")
        ):
            raise ValueError("invalid object name")
        assert_training_clean(gcs_uris=[uri + "/" + name])
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256()
        with (
            path.open("xb") as output,
            subprocess.Popen(
                ["gcloud", "storage", "cat", uri + "/" + name], stdout=subprocess.PIPE
            ) as proc,
        ):
            if proc.stdout is None:
                raise RuntimeError("missing transfer stream")
            while chunk := proc.stdout.read(8388608):
                output.write(chunk)
                sha.update(chunk)
                pulse.touch()
                if output.tell() % (1 << 30) == 0:
                    print(name, output.tell(), flush=True)
            if proc.wait() or sha.hexdigest() != digest:
                raise ValueError("mirror digest mismatch")
    print("verified", len(hashes), flush=True)
    return folder


def smoke(uri, out, manifest_sha):
    os.environ.update(HF_HUB_OFFLINE="1", USE_HUB_KERNELS="NO")
    import torch
    import transformers
    from transformers import (
        AutoConfig,
        AutoTokenizer,
        Inkling2LoopForConditionalGeneration,
    )

    pulse = Path(os.environ["HEARTBEAT"])
    start = time.monotonic()
    assert_training_clean(gcs_uris=[uri, out])
    if torch.cuda.device_count() not in (2, 4) or any(
        torch.cuda.get_device_capability(i) != (8, 0)
        for i in range(torch.cuda.device_count())
    ):
        raise RuntimeError("expected A100 fleet")
    torch.manual_seed(217)
    folder = checkpoint(uri, manifest_sha)
    pulse.touch()
    cfg = AutoConfig.from_pretrained(folder, local_files_only=True)
    if (
        cfg.model_type != "inkling2_loop"
        or cfg.quantization_config["quant_method"] != "modelopt"
    ):
        raise ValueError("unexpected weight format")
    text = cfg.text_config
    if (
        text.num_hidden_layers,
        text.loop_layer_index_start,
        text.loop_layer_index_end,
        text.loop_num_passes,
    ) != (24, 6, 18, 3):
        raise ValueError("unexpected loop layout")
    del cfg.quantization_config
    model, info = Inkling2LoopForConditionalGeneration.from_pretrained(
        folder,
        config=cfg,
        local_files_only=True,
        dtype=torch.bfloat16,
        device_map="balanced",
        attn_implementation="eager",
        experts_implementation="eager",
        output_loading_info=True,
    )
    pulse.touch()
    if (
        info["missing_keys"]
        or info["mismatched_keys"]
        or any(p.device.type != "cuda" for p in model.parameters())
    ):
        raise ValueError("incomplete conversion or CPU offload")
    tok = AutoTokenizer.from_pretrained(folder, local_files_only=True)
    ids = tok(
        "Complete the sequence: one, two, three, four.", return_tensors="pt"
    ).input_ids.to(model.get_input_embeddings().weight.device)
    model.requires_grad_(False).eval()

    def logits():
        return model(input_ids=ids, use_cache=False).logits.float()

    with torch.no_grad():
        reference = logits()
    modules = [
        name
        for name, _ in model.named_modules()
        if "vision" not in name
        and "visual" not in name
        and name.endswith(tuple(f".self_attn.{k}_proj.linear" for k in "qkvo"))
    ]
    if len(modules) != 4 * cfg.text_config.num_hidden_layers:
        raise ValueError("projection coverage")

    class LowRank(torch.nn.Module):
        def __init__(self, base):
            super().__init__()
            self.base = base
            self.down = torch.nn.Linear(base.in_features, 8, bias=False).to(base.weight)
            self.up = torch.nn.Linear(8, base.out_features, bias=False).to(base.weight)
            torch.nn.init.zeros_(self.up.weight)

        def forward(self, x):
            return self.base(x) + 2 * self.up(self.down(x))

    for name in modules:
        if lr_scale(name):
            model.set_submodule(name, LowRank(model.get_submodule(name)))
    for name, p in model.named_parameters():
        if any(
            key in name
            for key in (
                "_message_gate.",
                ".attention_input.",
                ".mlp_input.",
                ".message_input.",
                ".final_input.",
            )
        ):
            p.requires_grad_(bool(lr_scale(name)))
    train = {name: p for name, p in model.named_parameters() if p.requires_grad}
    if any("expert" in n for n in train):
        raise ValueError("unfrozen expert")
    model.eval()
    values = logits()
    torch.testing.assert_close(reference, values, rtol=0, atol=0)
    loss = torch.nn.functional.cross_entropy(
        values[0, :-1], ids[0, 1:].to(values.device)
    )
    loss.backward()
    pulse.touch()
    norms = {
        name: p.grad.float().norm().item()
        for name, p in train.items()
        if p.grad is not None
    }
    groups = [
        ".q_proj.linear.",
        ".k_proj.linear.",
        ".v_proj.linear.",
        ".o_proj.linear.",
        ".forget_gate_proj.",
        ".message_gate_proj.",
        ".attention_input.",
    ]
    if not all(any(k in n and v > 0 for n, v in norms.items()) for k in groups):
        raise ValueError("missing gradient family")
    torch.nn.utils.clip_grad_norm_(list(train.values()), 1, error_if_nonfinite=True)
    rates = {
        scale: [p for n, p in train.items() if lr_scale(n) == scale]
        for scale in (0.6, 1.0)
    }
    if not all(rates.values()) or sum(map(len, rates.values())) != len(train):
        raise ValueError("invalid parameter partition")
    torch.optim.SGD(
        [{"params": params, "lr": 0.001 * scale} for scale, params in rates.items()],
        lr=0.001,
    ).step()
    with torch.no_grad():
        after = logits()
    if not after.isfinite().all() or torch.equal(after, reference):
        raise ValueError("invalid update")
    path = Path("/var/tmp/smoke.pt")
    torch.save({k: p.detach().cpu() for k, p in train.items()}, path)
    remote = out + "/checkpoint/smoke.pt"
    for a, b in [(str(path), remote), (remote, str(path) + ".copy")]:
        subprocess.run(["gcloud", "storage", "cp", a, b], check=True, timeout=90)

    def digest(p):
        with open(p, "rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    if digest(path) != digest(str(path) + ".copy"):
        raise ValueError("checkpoint mismatch")
    return {
        "ok": True,
        "mirror_sha256": manifest_sha,
        "loss": loss.item(),
        "eval_token": after[0, -1].argmax().item(),
        "expert_params_trained": 0,
        "lr_scales": {"6:18": 0.6, "22:24": 0.0, "other": 1.0},
        "norms": norms,
        "sha256": digest(path),
        "transformers": transformers.__version__,
        "peak_allocated_bytes": [
            torch.cuda.max_memory_allocated(i) for i in range(torch.cuda.device_count())
        ],
        "seconds": time.monotonic() - start,
    }


if __name__ == "__main__":
    result = smoke(*sys.argv[1:])
    Path("/var/lib/z0tq/RUNG1_SMOKE_RECEIPT.json").write_text(
        json.dumps(result, allow_nan=False)
    )
