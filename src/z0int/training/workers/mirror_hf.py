"""VM-only mirror. Publish the manifest last, after remote byte verification."""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen

from guard import assert_training_clean


def stream_upload(path, uri, pulse):
    with (
        path.open("rb") as source,
        subprocess.Popen(
            ["gcloud", "storage", "cp", "--if-generation-match=0", "-", uri],
            stdin=subprocess.PIPE,
        ) as upload,
    ):
        if upload.stdin is None:
            raise RuntimeError("missing transfer stream")
        sent = 0
        try:
            with upload.stdin:
                while chunk := source.read(8388608):
                    sent += upload.stdin.write(chunk)
                    pulse.touch()
                    if sent % (1 << 30) == 0:
                        print(uri, sent, flush=True)
        except BrokenPipeError:
            pass
        if upload.wait():
            print("Upload not committed; require exact remote digest:", uri, flush=True)


def mirror(bucket, repo, rev):
    assert_training_clean(gcs_uris=[bucket], dataset_ids=[repo])
    if not (
        re.fullmatch("gs://[a-z0-9.-]+", bucket)
        and re.fullmatch(r"[\w-]+/[\w-][\w.-]*", repo)
        and re.fullmatch("[0-9a-f]{40}", rev)
    ):
        raise ValueError("invalid mirror target")
    with urlopen(
        f"https://huggingface.co/api/models/{repo}/revision/{rev}?blobs=true",
        timeout=30,
    ) as stream:
        info = json.load(stream)
    if info["sha"] != rev or info["gated"] or not info["siblings"]:
        raise ValueError("unverified revision")
    dest = f"{bucket}/hf/{repo}/{rev}"
    files = {}
    pulse = Path(os.environ["HEARTBEAT"])
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "blob"
        for item in info["siblings"]:
            name = item["rfilename"]
            if (
                not re.fullmatch(r"[\w./-]+", name)
                or set(name.split("/")) & {"", ".", ".."}
                or name in files
            ):
                raise ValueError("invalid filename")
            assert_training_clean(dataset_ids=[name])
            sha = hashlib.sha256()
            git = hashlib.sha1(f"blob {item['size']}\0".encode(), usedforsecurity=False)
            with (
                urlopen(
                    f"https://huggingface.co/{repo}/resolve/{rev}/{quote(name)}",
                    timeout=50,
                ) as stream,
                path.open("wb") as out,
            ):
                while chunk := stream.read(8388608):
                    pulse.touch()
                    sha.update(chunk)
                    git.update(chunk)
                    out.write(chunk)
                    if out.tell() % (1 << 30) == 0:
                        print("download", repo, name, out.tell(), flush=True)
            if path.stat().st_size != item["size"] or not (
                sha.hexdigest() == item["lfs"]["sha256"]
                if "lfs" in item
                else git.hexdigest() == item["blobId"]
            ):
                raise ValueError("Hub digest mismatch: " + name)
            uri = dest + "/" + name
            if item["size"] >= 1 << 28:
                stream_upload(path, uri, pulse)
            else:
                subprocess.run(
                    ["gcloud", "storage", "cp", "--no-clobber", str(path), uri],
                    check=True,
                    timeout=120,
                )
            remote = hashlib.sha256()
            with subprocess.Popen(
                ["gcloud", "storage", "cat", uri], stdout=subprocess.PIPE
            ) as proc:
                if proc.stdout is None:
                    raise RuntimeError("missing object stream")
                while chunk := proc.stdout.read(8388608):
                    pulse.touch()
                    remote.update(chunk)
                if proc.wait() or remote.digest() != sha.digest():
                    raise ValueError("mirror digest mismatch: " + name)
            files[name] = sha.hexdigest()
        if not any(k.endswith(".safetensors") for k in files):
            raise ValueError("no model weights")
        path.write_text(json.dumps(files, sort_keys=True))
        subprocess.run(
            [
                "gcloud",
                "storage",
                "cp",
                "--no-clobber",
                str(path),
                dest + "/SHA256.json",
            ],
            check=True,
            timeout=45,
        )
        if (
            subprocess.check_output(
                ["gcloud", "storage", "cat", dest + "/SHA256.json"], timeout=45
            )
            != path.read_bytes()
        ):
            raise ValueError("manifest mismatch")
        return files


if __name__ == "__main__":
    os.environ["CLOUDSDK_STORAGE_PARALLEL_COMPOSITE_UPLOAD_ENABLED"] = "False"
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {
            rev: pool.submit(mirror, sys.argv[1], repo, rev)
            for repo, rev in json.loads(sys.argv[2]).items()
        }
        for rev, job in jobs.items():
            Path("/var/lib/z0tq", rev + ".json").write_text(
                json.dumps(job.result(), sort_keys=True)
            )
