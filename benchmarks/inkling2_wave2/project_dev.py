"""Project the pinned public panels to prompt-only shards."""

import hashlib
import json
import sys
from pathlib import Path

from panels import admit

PINS = {
    "dev_aime": "43c80d329f99453a7b0d5c79fbc20cd363c45814f691530b83e183104c1ca8d4",
    "dev_lcb": "83c0d86898b77674a897bda63a348a4eed638f6c51f83e980eeb60177225c803",
    "humaneval": "65068322fd454740ca2f74ffa95ce2877b2ec17bb06be976dc94e4aa0f992d48",
    "math500": "956870e7d39aecb3f3dde21652bfe80b392fa41c24f63c589c4088a2db63d06e",
    "ifeval": "3210d6e5e95ba628d223dc6e583a68bb045d5252d8f0c5f60876c2897eb273d6",
}


def project(items):
    admit(items)
    if items.name != "items":
        raise ValueError("not the public items directory")
    for bench, pin in PINS.items():
        raw = (items / (bench + ".jsonl")).read_bytes()
        if hashlib.sha256(raw).hexdigest() != pin:
            raise ValueError(bench)
        for row in map(json.loads, raw.splitlines()):
            yield {
                "bench": bench,
                "item_id": row["item_id"],
                "messages": row["messages"],
            }
    routing = Path(__file__).parents[1] / "orchestrator_slm/cases_heldout_50.jsonl"
    for r in map(json.loads, routing.read_bytes().splitlines()):
        yield {
            "bench": "routing",
            "item_id": r["id"],
            "messages": [
                {
                    "role": "user",
                    "content": r["prompt"]
                    + "\nReply with one decision only: ACT, BLOCK_BUG, CLARIFY, or ESCALATE.",
                }
            ],
        }


if __name__ == "__main__":
    items, dest = map(Path, sys.argv[1:])
    rows = list(project(items))
    for tag, group in [("rest", rows[344:]), ("core", rows[:344]), ("all", rows)]:
        raw = b"".join((json.dumps(r, sort_keys=True) + "\n").encode() for r in group)
        digest = hashlib.sha256(raw).hexdigest()
        with (dest / (digest + ".jsonl")).open("xb") as f:
            f.write(raw)
        print(tag, len(group), digest)
