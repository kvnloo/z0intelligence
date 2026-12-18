"""Model inventory, hard domain exclusions, and the verifier-gated Engram L1-A cache guard."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import _deps
from .schema import MECHANICAL_ORACLES, ModelProfile, SchemaError, SynergyTask

CATALOG_DEFAULT = Path(__file__).resolve().parent / "catalog" / "slm_inventory.json"

# Domains where a 1.7B model must never answer alone (no reliable knowledge, no mechanical oracle).
PHD_DOMAINS = ("phd_physics", "phd_chemistry", "phd_biology")

# Frontier prices. Opus 5.5 is the published list price; Astra/Neon are planning estimates
# (pricing_is_estimate=True) until a signed rate card lands. Override via the catalog.
BUILTIN_PROFILES: tuple[ModelProfile, ...] = (
    ModelProfile("exact-solver", 0, "local://solve_general", 0.0, 0.0, 0.0, 1e6,
                 strong_domains=("math_competition", "unit_check", "spec_translation"),
                 requires_oracle=True),
    ModelProfile("voltron-1.3-armc-q4", 1, "http://127.0.0.1:11531/v1", 1.4, 0.0, 0.0, 180.0,
                 strong_domains=("math_competition", "code_contest", "extraction", "unit_check", "spec_translation"),
                 excluded_domains=PHD_DOMAINS, requires_oracle=True),
    ModelProfile("qwen3.5-4b-local", 1, "http://127.0.0.1:11530/v1", 3.0, 0.0, 0.0, 90.0,
                 strong_domains=("extraction", "code_contest"),
                 excluded_domains=PHD_DOMAINS, requires_oracle=True),
    # Tier 1.5 "A100 Full of Voltrons": warm Spot A100-40GB reached over an SSH/Tailscale tunnel to
    # localhost. Layout & throughput MEASURED on syn-voltron-pack-a100-r1 (vllm 0.35.0, us-west4-b,
    # 2026-12-15, receipt: voltron_a100_packing_microbench,
    # kvnloo/octave-field):
    # Arm C (2x CUDA MPS replicas, gpu-memory-utilization=0.44 each, hybrid APC ON) hit 10,038.7 tok/s
    # aggregate decode at B=256 (87.22 trials/s, 2.935s E2E, +47.4% over 1x trunk) and 3.8-4.1x lower
    # mixed interactive TTFT (29.1/32.9 ms). Spot hourly rate ($1.60/hr; reserve $2.20/hr) stays
    # pricing_is_estimate=True. Never solo on PhD science or repo repair (ban_1.7b_solo_phd_physics).
    ModelProfile("voltron-a100-swarm", 1.5, "http://127.0.0.1:11532/v1", 40.0, 0.0, 0.0, 10038.7,
                 strong_domains=("math_competition", "code_contest", "extraction", "unit_check"),
                 excluded_domains=PHD_DOMAINS + ("swe_repo_repair", "repo_fix"), requires_oracle=True,
                 pricing_is_estimate=True, max_parallel_lanes=256, packing_mode="2x_mps_apc_multilora",
                 usd_per_gpu_hour=1.60, supports_multilora=True, supports_prefix_sharing=True,
                 endpoints=("http://127.0.0.1:11532/v1", "http://127.0.0.1:11533/v1")),
    ModelProfile("zaya1.5-8b-diffusion", 2, "local://zaya1.5-8b-diffusion", 6.0, 0.0, 0.0, 400.0,
                 strong_domains=("code_contest", "repo_fix"), requires_oracle=True),
    ModelProfile("qwen3.8-27b", 2, "local://qwen3.8-27b", 18.0, 0.0, 0.0, 35.0,
                 strong_domains=("repo_fix", "code_contest", "math_competition")),
    ModelProfile("gpt-6.3-astra", 3, "remote://astra", 0.0, 5.0, 25.0, 80.0,
                 strong_domains=("phd_physics", "phd_chemistry", "repo_fix"), pricing_is_estimate=True),
    ModelProfile("claude-opus-5-5", 3, "remote://anthropic/claude-opus-5-5", 0.0, 4.0, 20.0, 70.0,
                 strong_domains=("phd_physics", "phd_chemistry", "phd_biology", "repo_fix")),
    ModelProfile("gemini-4-neon", 3, "remote://neon", 0.0, 2.5, 15.0, 120.0,
                 strong_domains=("phd_physics", "math_competition"), pricing_is_estimate=True),
)


class DomainExclusion(PermissionError):
    """A model was asked to answer alone in a domain it is hard-excluded from."""


class InventoryError(ValueError):
    pass


class ModelInventory:
    def __init__(self, profiles: Iterable[ModelProfile] = BUILTIN_PROFILES):
        self._models: dict[str, ModelProfile] = {}
        for p in profiles:
            self.add(p)

    @classmethod
    def load(cls, catalog: str | Path | None = CATALOG_DEFAULT) -> "ModelInventory":
        inv = cls()
        if catalog is not None and Path(catalog).exists():
            inv.load_specialists(catalog)
        return inv

    def add(self, profile: ModelProfile, *, replace: bool = False) -> None:
        if profile.model_id in self._models and not replace:
            raise InventoryError(f"duplicate model_id {profile.model_id}")
        self._models[profile.model_id] = profile

    def load_specialists(self, catalog: str | Path) -> list[str]:
        """Hot-plug HF specialists from a JSON catalog: {"specialists": [ModelProfile dicts]}.

        Specialists are Tier 2 only and must come from hf:// or a local backend. Reloading the
        same catalog replaces the earlier entries for those ids (hot-plug).
        """
        try:
            data = json.loads(Path(catalog).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise InventoryError(f"cannot read catalog {catalog}: {e}") from None
        specs = data.get("specialists") if isinstance(data, Mapping) else None
        if not isinstance(specs, list):
            raise InventoryError("catalog must be an object with a 'specialists' list")
        added = []
        staged = []
        for raw in specs:
            try:
                p = ModelProfile.from_dict(raw)
            except SchemaError as e:
                raise InventoryError(f"bad specialist entry: {e}") from None
            if p.tier != 2:
                raise InventoryError(f"specialist {p.model_id} must be tier 2, got {p.tier}")
            if not p.is_local:
                raise InventoryError(f"specialist {p.model_id} must be hf:// or local, got {p.backend_url}")
            if p.model_id in self._models and self._models[p.model_id].tier != 2:
                raise InventoryError(f"specialist {p.model_id} would shadow a core model")
            staged.append(p)
        for p in staged:  # all-or-nothing
            self.add(p, replace=True)
            added.append(p.model_id)
        return added

    def get(self, model_id: str) -> ModelProfile:
        try:
            return self._models[model_id]
        except KeyError:
            raise InventoryError(f"unknown model {model_id}") from None

    def __contains__(self, model_id: str) -> bool:
        return model_id in self._models

    def all(self) -> list[ModelProfile]:
        return sorted(self._models.values(), key=lambda p: (p.tier, p.model_id))

    def by_tier(self, tier: int | float) -> list[ModelProfile]:
        return [p for p in self.all() if p.tier == tier]

    def check_route(self, model_id: str, domain: str, *, solo: bool) -> ModelProfile:
        """Hard exclusion: a model may never answer *alone* in an excluded domain.

        Non-solo roles (e.g. an offloaded EXTRACT or unit check under a frontier plan) are allowed,
        because the frontier planner owns the domain knowledge and a mechanical check gates the result.
        """
        p = self.get(model_id)
        if solo and domain in p.excluded_domains:
            raise DomainExclusion(f"{model_id} is hard-excluded from solo {domain}")
        return p

    def specialists_for(self, domain: str) -> list[ModelProfile]:
        return [p for p in self.by_tier(2) if domain in p.strong_domains]

    def to_dict(self) -> list[dict[str, Any]]:
        out = []
        for p in self.all():
            d = dict(p.__dict__)
            d["strong_domains"] = list(p.strong_domains)
            d["excluded_domains"] = list(p.excluded_domains)
            d["endpoints"] = list(p.endpoints)
            out.append(d)
        return out


# ---------------------------------------------------------------------------------------------
# Engram L1-A guard
# ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class CacheDecision:
    admitted: bool
    reason: str


class L1ACacheGuard:
    """Admit answers to the Engram L1-A cache only with mechanical verification.

    Zero-consensus rule: votes, agreement between models, or an LLM judge are *not* evidence.
    An answer is cached only when the task's oracle is mechanical AND the oracle said pass AND
    the request was deterministic (temperature == 0). Everything else is refused.
    """

    def __init__(self, path: str = ":memory:", *, cartridge_id: str = "synergy", use_engram: bool = True):
        self.cartridge_id = cartridge_id
        self._store = None
        self._mem: dict[str, dict] = {}
        self.backend = "dict"
        if use_engram:
            try:
                mod = _deps.engram_cache()
                self._mk = mod.make_keys
                self._cacheable = mod.cacheable
                self._store = mod.CacheStore(path)
                self.backend = "engram"
            except _deps.DependencyUnavailable:
                self._store = None
        self.refusals: list[str] = []

    def _keys(self, model_id: str, prompt: str) -> tuple[str, str]:
        msgs = [{"role": "user", "content": prompt}]
        if self._store is not None:
            return self._mk(model_id, self.cartridge_id, "airgap", msgs, None)
        from .schema import sha256_text
        k = sha256_text(json.dumps([model_id, self.cartridge_id, " ".join(prompt.split())]))
        return k, k

    def decide(self, task: SynergyTask, *, verified_ok: bool | None, evidence: str,
               temperature: float = 0.0) -> CacheDecision:
        if task.oracle_kind not in MECHANICAL_ORACLES:
            return CacheDecision(False, f"oracle {task.oracle_kind!r} is not mechanical")
        if evidence != "mechanical":
            return CacheDecision(False, f"evidence {evidence!r} is not mechanical (zero-consensus rule)")
        if verified_ok is not True:
            return CacheDecision(False, "mechanical verifier did not pass")
        if temperature != 0.0:
            return CacheDecision(False, "non-deterministic request (temperature != 0)")
        return CacheDecision(True, "mechanically verified")

    def admit(self, task: SynergyTask, model_id: str, answer: str, *, verified_ok: bool | None,
              evidence: str, tokens_saved: int = 0, temperature: float = 0.0) -> CacheDecision:
        dec = self.decide(task, verified_ok=verified_ok, evidence=evidence, temperature=temperature)
        if not dec.admitted:
            self.refusals.append(f"{task.task_id}: {dec.reason}")
            return dec
        ek, nk = self._keys(model_id, task.prompt)
        payload = {"answer": answer, "task_id": task.task_id, "oracle_kind": task.oracle_kind}
        if self._store is not None:
            self._store.put(ek, nk, payload, model_id=model_id, cartridge_id=self.cartridge_id,
                            tier="airgap", tokens_saved=int(tokens_saved))
        else:
            self._mem[nk] = payload
        return dec

    def close(self) -> None:
        if self._store is not None and hasattr(self._store, "close"):
            self._store.close()

    def __enter__(self) -> "L1ACacheGuard":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def lookup(self, task: SynergyTask, model_id: str) -> str | None:
        ek, nk = self._keys(model_id, task.prompt)
        if self._store is not None:
            hit = self._store.get(ek, nk)
            return None if hit is None else hit[0].get("answer")
        hit = self._mem.get(nk)
        return None if hit is None else hit.get("answer")
