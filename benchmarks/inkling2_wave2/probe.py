"""Measure real cached generation before sizing the paired sweep."""

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from inkling2_worker import checkpoint

os.environ.update(HF_HUB_OFFLINE="1", USE_HUB_KERNELS="NO")
import torch
from transformers import AutoConfig, AutoTokenizer, Inkling2LoopForConditionalGeneration

uri = "gs://kraj-gpu-credits-mirror-us-central1/hf/thinkingmachines/Inkling-2-Mini/5703cc202c340ac1bfcaa761345d5fd4cfc1d21c"
raw = subprocess.check_output(
    [
        "gcloud",
        "storage",
        "cat",
        "gs://kraj-gpu-credits-phase0/voltron-13/items/dev_aime.jsonl",
    ],
    timeout=40,
)
if (
    hashlib.sha256(raw).hexdigest()
    != "43c80d329f99453a7b0d5c79fbc20cd363c45814f691530b83e183104c1ca8d4"
):
    raise ValueError("dev pin")
rows = list(map(json.loads, raw.splitlines()))
pulse = Path(os.environ["HEARTBEAT"])
folder = checkpoint(
    uri, "dc134fe2837a76e21e175246874b2391430436c1bc21b616bf24871b75f665b4"
)
cfg = AutoConfig.from_pretrained(folder)
del cfg.quantization_config
model, info = Inkling2LoopForConditionalGeneration.from_pretrained(
    folder,
    config=cfg,
    dtype=torch.bfloat16,
    device_map="balanced",
    attn_implementation="eager",
    experts_implementation="eager",
    output_loading_info=True,
)
if (
    info["missing_keys"]
    or info["mismatched_keys"]
    or any(not p.is_cuda for p in model.parameters())
):
    raise ValueError("incomplete model")
pulse.touch()
tok = AutoTokenizer.from_pretrained(folder, padding_side="left")
if tok.pad_token_id is None:
    tok.pad_token = tok.eos_token
for n in (1, 4, 8, 16):
    texts = [
        tok.apply_chat_template(
            r["messages"],
            tokenize=False,
            add_generation_prompt=True,
            reasoning_effort="none",
        )
        for r in rows[:n]
    ]
    batch = tok(
        texts,
        return_tensors="pt",
        padding=True,
        add_special_tokens=False,
        return_token_type_ids=False,
    ).to(model.get_input_embeddings().weight.device)
    for dev in range(2):
        torch.cuda.synchronize(dev)
        torch.cuda.reset_peak_memory_stats(dev)
    start = time.monotonic()
    out = model.generate(**batch, max_new_tokens=16, do_sample=False, use_cache=True)
    for dev in range(2):
        torch.cuda.synchronize(dev)
    pulse.touch()
    print(
        json.dumps(
            {
                "n": n,
                "seconds": time.monotonic() - start,
                "padded": batch.input_ids.shape[1],
                "new": out.shape[1] - batch.input_ids.shape[1],
                "peak": [torch.cuda.max_memory_allocated(i) for i in range(2)],
                "first_ids": out[0, batch.input_ids.shape[1] :].tolist(),
            }
        )
    )
