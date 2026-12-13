"""Packaged defaults and process-safe, per-user overrides."""

import fcntl
import json
import os
import re
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path


def root(state_dir=None):
    return Path(state_dir or "~/.z0int/training").expanduser()


@contextmanager
def locked(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data.encode())
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


@dataclass(frozen=True)
class ModelSpec:
    name: str
    repo: str
    revision: str
    family: str
    format: str
    allowed_accelerators: tuple[str, ...]
    weight_gb: float | None = None
    mtp_gb: float | None = None
    max_passes: int = 1

    def __post_init__(self):
        if not re.fullmatch("[a-z][a-z0-9_]{0,61}", self.name):
            raise ValueError("invalid model name")
        if not re.fullmatch(r"[\w-]+/[\w-][\w.-]*", self.repo) or not re.fullmatch(
            "[0-9a-f]{40}", self.revision
        ):
            raise ValueError("expected owner/repo and immutable SHA")
        if self.family not in ("hf_causal", "inkling2", "embedding", "dflash2"):
            raise ValueError("unknown adapter")
        object.__setattr__(
            self, "allowed_accelerators", tuple(self.allowed_accelerators)
        )
        if not self.allowed_accelerators or not all(
            re.fullmatch(
                r"(a2-highgpu-[124]g|g2-standard-(8|24)|v5litepod-[48]):spot", a
            )
            for a in self.allowed_accelerators
        ):
            raise ValueError("unsupported tier")


def _overlay(directory):
    path = directory / "models.local.json"
    return json.loads(path.read_text()) if path.exists() else {}


def load_training_registry(state_dir=None):
    rows = json.loads(Path(__file__).with_name("training_models.json").read_text())
    rows.update(_overlay(root(state_dir)))
    return {k: ModelSpec(k, **v) for k, v in rows.items()}


def get_model_spec(name, state_dir=None):
    return load_training_registry(state_dir)[name]


def register_model_override(spec: ModelSpec, state_dir=None):
    directory = root(state_dir)
    with locked(directory):
        rows = _overlay(directory)
        data = asdict(spec)
        rows[data.pop("name")] = data
        atomic(directory / "models.local.json", json.dumps(rows, allow_nan=False))


def validate_accelerator_for_model(spec, accelerator):
    if accelerator not in spec.allowed_accelerators:
        raise ValueError(f"{accelerator} incompatible with {spec.name}")
    return True
