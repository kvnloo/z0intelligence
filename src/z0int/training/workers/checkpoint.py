"""Stream a pinned mirror into a fresh worker directory."""

import hashlib
import json
import os
import re
import subprocess
from importlib import import_module
from pathlib import Path

if __package__:
    from ..guard import assert_training_clean
else:
    assert_training_clean = import_module("guard").assert_training_clean


def checkpoint(uri, manifest_sha, folder=Path("/var/tmp/inkling")):
    assert_training_clean(gcs_uris=[uri])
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
