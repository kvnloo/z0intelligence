"""One batch per trial. No labels, previous KV state or prior outputs enter generation."""

import gc
import json
import os
import sys
import time
from importlib import import_module
from pathlib import Path


def schedule():
    control = [(arm, 3, 0.0, seed) for arm, seed in zip("ABBA", (631, 739, 757, 647))]
    grid = [("var", p, e, 811) for p in (1, 2, 3, 5) for e in (None, 0.0)]
    return control, grid + grid[::-1]


def trim(tokens, eos):
    for i, token in enumerate(tokens):
        if token in eos:
            return tokens[: i + 1]
    return tokens


def run(source, digest, prompts, trials, stream):
    torch = import_module("torch")
    hf = import_module("transformers")
    pulse = Path(os.environ["HEARTBEAT"])
    if torch.cuda.device_count() != 2 or any(
        torch.cuda.get_device_capability(i) != (8, 0) for i in range(2)
    ):
        raise RuntimeError("expected two SM80 GPUs")
    folder = import_module("checkpoint").checkpoint(
        source, digest, Path("/var/tmp") / digest
    )
    cfg = hf.AutoConfig.from_pretrained(folder)
    if (
        cfg.model_type != "inkling2_loop"
        or cfg.quantization_config["quant_method"] != "modelopt"
    ):
        raise ValueError("unexpected checkpoint")
    del cfg.quantization_config
    model, info = hf.Inkling2LoopForConditionalGeneration.from_pretrained(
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
    model.eval()
    tok = hf.AutoTokenizer.from_pretrained(folder, padding_side="left")
    if tok.pad_token_id is None:
        tok.pad_token = tok.eos_token
    eos = model.generation_config.eos_token_id
    if isinstance(eos, int):
        eos = [eos]
    pulse.touch()
    (core,) = [
        m
        for m in model.modules()
        if hasattr(m, "layers") and hasattr(m, "message_input")
    ]
    print(hf.__version__, source, type(core).__name__, flush=True)
    with torch.inference_mode():
        for i, (arm, passes, effort, seed) in enumerate([trials[0], *trials], -1):
            core.config.loop_num_passes = passes
            torch.manual_seed(seed)
            texts = [
                tok.apply_chat_template(
                    [{"role": "user", "content": q}],
                    tokenize=False,
                    add_generation_prompt=True,
                    **({} if effort is None else {"reasoning_effort": effort}),
                )
                for q in prompts.values()
            ]
            batch = tok(
                texts,
                padding=True,
                return_tensors="pt",
                add_special_tokens=False,
                return_token_type_ids=False,
            ).to(model.get_input_embeddings().weight.device)
            for d in range(2):
                torch.cuda.synchronize(d)
            start = time.monotonic()
            out = model.generate(
                **batch,
                do_sample=True,
                temperature=0.6,
                top_p=0.95,
                max_new_tokens=48,
                use_cache=True,
                past_key_values=None,
            )
            for d in range(2):
                torch.cuda.synchronize(d)
            seconds = time.monotonic() - start
            pulse.touch()
            if i < 0:
                continue
            answers = {}
            for key, tokens in zip(
                prompts, out[:, batch.input_ids.shape[1] :].tolist(), strict=True
            ):
                ids = trim(tokens, eos)
                answers[key] = {
                    "tokens": len(ids),
                    "stopped": ids[-1] in eos,
                    "raw": tok.decode(ids),
                }
            print(
                json.dumps(
                    {
                        "index": i,
                        "arm": arm,
                        "passes": passes,
                        "effort": effort,
                        "seed": seed,
                        "seconds": seconds,
                        "answers": answers,
                    },
                    allow_nan=False,
                ),
                file=stream,
                flush=True,
            )
            print(arm, i, passes, effort, seconds, flush=True)


if __name__ == "__main__":
    os.environ.update(HF_HUB_OFFLINE="1", USE_HUB_KERNELS="NO")
    inputs, models = map(json.loads, sys.argv[1:])
    with Path("/var/lib/z0tq/trials.jsonl").open("x") as output:
        for pair, arm_trials in zip(models, schedule(), strict=True):
            source, digest = pair
            run(source, digest, inputs, arm_trials, output)
            gc.collect()
            import_module("torch").cuda.empty_cache()
