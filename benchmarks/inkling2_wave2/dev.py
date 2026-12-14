"""Greedy, direct-answer development runs. Only public messages reach workers."""

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from inkling2_worker import checkpoint

os.environ.update(HF_HUB_OFFLINE="1", USE_HUB_KERNELS="NO")
import torch
from transformers import (
    AutoConfig,
    AutoTokenizer,
    StoppingCriteria,
)

pulse = Path(os.environ["HEARTBEAT"])
base = "gs://kraj-gpu-credits-mirror-us-central1/hf/thinkingmachines/"
mini = (
    "Inkling-2-Mini/5703cc202c340ac1bfcaa761345d5fd4cfc1d21c",
    "dc134fe2837a76e21e175246874b2391430436c1bc21b616bf24871b75f665b4",
)
var = (
    "TML-d24-varloop-research/422ff4f8301c1e26ffbc3ec999a16f4bb450e78c",
    "d30c00719f2b7e4ad7aaea824acbc2bbef755a5ad8ecc534de996e34b811b9d3",
)
vol = "gs://kraj-gpu-credits-phase0/mirrors/hf/Akahsizrr/voltron-1.3-mini/e764b6c240fceba808c7e6226441f7cc52b5c047/"


def load(arm):
    if arm == "V0":
        folder = Path("/var/tmp/voltron")
        folder.mkdir()
        raw = subprocess.check_output(
            ["gcloud", "storage", "cat", vol + "manifest.sha256.json"], timeout=30
        )
        if (
            hashlib.sha256(raw).hexdigest()
            != "bb18b0ee16e0bb856f2050051f49403fdc526c6f5ef628b5392b4b6588d21162"
        ):
            raise ValueError("voltron manifest")
        files = json.loads(raw)["files"]
        for key in (
            "model.safetensors",
            "chat_template.jinja",
            "configuration_lfm3.py",
            "modeling_lfm3.py",
            "lfm3_conv.py",
            "config.json",
            "generation_config.json",
            "tokenizer.json",
            "tokenizer_config.json",
        ):
            path = folder / key
            subprocess.run(
                ["gcloud", "storage", "cp", vol + key, str(path)],
                check=True,
                timeout=170,
            )
            with path.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != files[key]["sha256"]:
                    raise ValueError("object mismatch")
            pulse.touch()
        os.environ["VLLM_ENABLE_V1_MULTIPROCESSING"] = "0"
        from vllm import LLM

        engine = LLM(
            model=str(folder),
            trust_remote_code=True,
            dtype="bfloat16",
            max_model_len=4096,
            max_num_seqs=64,
            gpu_memory_utilization=0.85,
            seed=0,
            enforce_eager=True,
        )
        return engine, engine.get_tokenizer()
    else:
        from transformers import Inkling2LoopForConditionalGeneration

        uri, digest = mini if arm == "I0" else var
        folder = checkpoint(base + uri, digest)
        cfg = AutoConfig.from_pretrained(folder)
        del cfg.quantization_config
        cfg.text_config.loop_num_passes = 3 if arm == "I0" else int(arm[-1])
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
    return model.eval(), tok


class Beat(StoppingCriteria):
    def __call__(self, input_ids, scores, **kwargs):
        pulse.touch()
        return False


@torch.inference_mode()
def generate(
    arm, rows, size, cap, loaded=None, *, grouped=False, output="answers.jsonl"
):
    model, tok = loaded or load(arm)
    for row in rows:
        row["prompt"] = tok.apply_chat_template(
            row["messages"],
            tokenize=False,
            add_generation_prompt=True,
            reasoning_effort="none",
            enable_thinking=False,
        )
        if arm != "V0":
            row["prompt"] += "<|message_model|><|content_text|>"
    rows.sort(key=lambda r: len(tok.encode(r["prompt"], add_special_tokens=False)))
    if grouped:
        from experts import install

        install(model)
    elif arm != "V0":
        from experts import install

        check = tok(
            [r["prompt"] for r in rows[:4]],
            padding=True,
            add_special_tokens=False,
            return_tensors="pt",
            return_token_type_ids=False,
        ).to(model.get_input_embeddings().weight.device)
        expected = model.generate(
            **check, max_new_tokens=8, do_sample=False, use_cache=True
        )
        install(model)
        actual = model.generate(
            **check, max_new_tokens=8, do_sample=False, use_cache=True
        )
        if not torch.equal(actual, expected):
            print(
                "grouped mismatch, reverting to eager",
                (actual != expected).sum().item(),
            )
            for mod in model.modules():
                if type(mod).__name__ == "Inkling2LoopExperts":
                    mod.forward = mod.reference
            repeat = model.generate(
                **check, max_new_tokens=8, do_sample=False, use_cache=True
            )
            torch.testing.assert_close(repeat, expected, rtol=0, atol=0)
        else:
            print("decode parity", actual.shape)
    else:
        from vllm import SamplingParams

        params = SamplingParams(
            temperature=0.0,
            max_tokens=cap,
            stop_token_ids=[124900],
            skip_special_tokens=False,
            repetition_penalty=1.0,
        )
        smoke = tok.apply_chat_template(
            [
                {
                    "role": "user",
                    "content": "What is 17 times 23? Answer with the integer only.",
                }
            ],
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        if (
            "391"
            not in model.generate([smoke], params, use_tqdm=False)[0].outputs[0].text
        ):
            raise ValueError("failed arithmetic smoke")

    def batches():
        i = 0
        while i < len(rows):
            group = rows[i : i + size]
            if grouped:
                while (
                    len(group) > 1
                    and len(group) * len(tok.encode(group[-1]["prompt"])) > 11000
                ):
                    group = group[: len(group) // 2]
            yield i, group
            i += len(group)

    with (Path("/var/lib/w2") / output).open("x", buffering=1) as file:
        for i, group in batches():
            if arm == "V0":
                start = time.monotonic()
                outputs = model.generate(
                    [r["prompt"] for r in group], params, use_tqdm=False
                )
                elapsed = time.monotonic() - start
                for row, response in zip(group, outputs, strict=True):
                    result = response.outputs[0]
                    rec = {
                        "arm": arm,
                        "item_id": row["item_id"],
                        "bench": row["bench"],
                        "batch": i,
                        "n": len(group),
                        "batch_s": elapsed,
                        "tokens": len(result.token_ids),
                        "stopped": result.finish_reason == "stop",
                        "raw": result.text,
                    }
                    print(json.dumps(rec), file=file)
                pulse.touch()
                print(i, len(group), elapsed, flush=True)
                continue
            batch = tok(
                [r["prompt"] for r in group],
                return_tensors="pt",
                padding=True,
                add_special_tokens=False,
                return_token_type_ids=False,
            ).to(model.get_input_embeddings().weight.device)
            start = time.monotonic()
            out = model.generate(
                **batch,
                max_new_tokens=cap,
                do_sample=False,
                use_cache=True,
                stopping_criteria=[Beat()],
            )[:, batch.input_ids.shape[1] :].tolist()
            elapsed = time.monotonic() - start
            for row, ids in zip(group, out, strict=True):
                eos = model.generation_config.eos_token_id
                stops = eos if isinstance(eos, list) else [eos]
                end = next((j for j, k in enumerate(ids) if k in stops), len(ids))
                rec = {
                    "arm": arm,
                    "item_id": row["item_id"],
                    "bench": row["bench"],
                    "batch": i,
                    "n": len(group),
                    "batch_s": elapsed,
                    "tokens": end,
                    "stopped": end < len(ids),
                    "raw": tok.decode(ids[:end], skip_special_tokens=False),
                }
                print(json.dumps(rec), file=file)
            print(i, len(group), elapsed, flush=True)


if __name__ == "__main__":
    arm, digest, size, cap = sys.argv[1:]
    raw = Path("items.jsonl").read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("panel pin")
    rows = list(map(json.loads, raw.splitlines()))
    if arm == "Fisher":
        from fisher import measure

        measure(*load("I0"), rows, pulse)
    elif arm in ("AA", "Rest"):
        generate("I0", rows, int(size), int(cap), grouped=True)
    elif arm == "Quant":
        from fisher import apply_bits, policies, projections

        loaded = load("I0")
        weights = projections(loaded[0], False)
        profiles = policies([{6: 0, 8: 0} for _ in range(24)])
        profiles["fisher"] = [6] * 7 + [8] * 12 + [6] * 5 + [8]
        for name, bits in {"bf16": [16] * 25, **profiles, "repeat": [16] * 25}.items():
            apply_bits(weights, bits)
            generate(
                name,
                rows,
                int(size),
                int(cap),
                loaded,
                grouped=True,
                output=name + ".jsonl",
            )
    elif arm in ("T1", "T2"):
        from guard import assert_training_clean

        assert_training_clean(jsonl_files=[Path("train.jsonl")])
        from adapt import train

        loaded = load("I0")
        train(*loaded, arm, pulse)
        generate(arm, rows, int(size), int(cap), loaded, grouped=True)
    elif arm.startswith("Locked"):
        model_arm = arm.removeprefix("Locked")
        loaded = load(model_arm)
        for key, limit in [("long", 1024), ("short", 256)]:
            group = [
                r for r in rows if (r["bench"].endswith("2026")) == (key == "long")
            ]
            generate(
                model_arm,
                group,
                int(size),
                limit,
                loaded,
                grouped=model_arm != "V0",
                output=key + ".jsonl",
            )
    else:
        generate(arm, rows, int(size), int(cap))
