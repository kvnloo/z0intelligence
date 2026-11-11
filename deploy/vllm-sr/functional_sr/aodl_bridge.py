"""AODL topology executor and vllm-sr v0.5 compiler.

Input is a native topology (below), a HOTL/AODL 0.2 IR document (`intentGraph` + `policies`), or a hermes-aodl `pattern`.
`plan()` resolves every node to concrete endpoints and runs the T0-T4 gate on every one BEFORE any network call, so a
topology with one forbidden node runs nothing. `run()` executes it; `compile_v05()` turns the eligible T0 free-pool
subgraphs into vllm-sr v0.5 `fusion` / `workflows` recipe fragments.

Native topology:
  {"id": "x", "tier": "T0", "allow_paid": false, "sanitized": null, "prompt": "...",
   "root": {"op": "race|fanout|quorum|reducer|council|sequence|call", ...}}

  call      {"select": SEL, "prompt"?, "messages"?, "system"?, "params"?: {max_tokens, temperature}, "tier"?}
  race      {"branches": [node...] | "select": SEL, "accept"?: {"min_chars", "contains", "regex"}}   first passing wins, losers cancelled
  fanout    {"branches" | "select", "min_ok"?: 1}                                                    all branches, per-provider concurrency
  quorum    {"branches" | "select", "k": 2, "agree"?: "normalized"|"exact"|"completion"}            k of n agree (or complete)
  reducer   {"inputs": node | [node...], "reducer": call-node, "prompt"?: template with {inputs} {prompt}}
  council   {"members": [node...] | "select", "chair": call-node}                                    fanout + reducer
  sequence  {"steps": [node...]}                                                                     each step sees {prev}
  SEL       {"endpoint"|"endpoints": ids, "models": [keys] | K, "lanes": N, "family": f, "pinned": bool, "tier": T}
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import re
import threading
import time
from dataclasses import dataclass, field

from . import security, tokenomics, upstream
from .config import Config
from .registry import Endpoint, Registry, join
from .tokenomics import Live

MAX_NODES, MAX_WIDTH, MAX_DEPTH, MAX_CALLS = 64, 32, 8, 128   # bounded by construction (HOTL: no unbounded spawn); 32 = router modelRefs cap
OPS = ("call", "race", "fanout", "quorum", "reducer", "council", "sequence")
PATTERN_OPS = {"council": "council", "fanout": "fanout", "best_of_n": "fanout", "pipeline": "sequence", "auction": "race",
               "solo": "call", "critic_loop": "sequence", "supervisor": "council", "mesh": "fanout"}
REDUCER_ROLES = ("reducer", "synth", "chair", "judge", "aggregator")


class TopologyError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400, details: list | None = None):
        super().__init__(message)
        self.code, self.status, self.details = code, status, details or []

    def payload(self) -> dict:
        return {"error": {"type": "topology_error", "code": self.code, "message": str(self), "details": self.details}}


# --- normalize: HOTL / hermes-aodl / native -> native ----------------------------------------------------------------
def _node_sel(n: dict) -> dict:
    sel = {k: n[k] for k in ("endpoint", "endpoints", "models", "family", "pinned", "lanes") if k in n}
    if not sel and n.get("model"):
        sel = {"models": [n["model"]]}
    return sel


def from_hotl(doc: dict) -> dict:
    g = doc.get("intentGraph") or {}
    pol = doc.get("policies") or {}
    nodes = [n for n in g.get("nodes", []) if isinstance(n, dict)]
    kinds = {str(k).lower() for k in pol.get("kinds") or []}
    members, reducer = [], None
    for n in nodes:
        t = str(n.get("type", "")).lower()
        if t not in ("executor", "model", "task"):
            continue
        if str(n.get("role", "")).lower() in REDUCER_ROLES or str(n.get("id", "")).lower().startswith("reduc"):
            reducer = {"op": "call", "id": n.get("id"), "select": _node_sel(n), "prompt": n.get("prompt")}
        elif _node_sel(n):
            members.append({"op": "call", "id": n.get("id"), "select": _node_sel(n), "prompt": n.get("prompt")})
    fan = str(pol.get("fanIn", "")).lower()
    if not members:
        raise TopologyError("empty_topology", "HOTL document names no executor/model node with an endpoint, model or lanes selector")
    if "sequence" in kinds and not ({"race", "quorum", "fanout", "parallel", "council"} & kinds):
        root = {"op": "sequence", "steps": members}
    elif "race" in kinds:
        root = {"op": "race", "branches": members}
    elif fan == "quorum" or "quorum" in kinds:
        root = {"op": "quorum", "branches": members, "k": int((pol.get("quorum") or {}).get("k", len(members) // 2 + 1))}
    elif ("council" in kinds or "debate" in kinds) and reducer:
        root = {"op": "council", "members": members, "chair": reducer}
    elif (fan == "reducer" or reducer) and reducer:
        root = {"op": "reducer", "inputs": {"op": "fanout", "branches": members}, "reducer": reducer}
    elif len(members) == 1:
        root = members[0]
    else:
        root = {"op": "fanout", "branches": members}
    c = doc.get("constraints") or {}
    return {"id": doc.get("id") or doc.get("name") or "hotl", "tier": doc.get("tier") or c.get("tier") or (c.get("privacy") or {}).get("tier"),
            "allow_paid": bool(doc.get("allow_paid", c.get("allow_paid", False))), "sanitized": doc.get("sanitized"),
            "prompt": doc.get("prompt") or c.get("objective") or g.get("objective") or "", "root": root}


def normalize(doc: dict) -> dict:
    if not isinstance(doc, dict):
        raise TopologyError("bad_topology", "topology must be a JSON object")
    if "root" in doc:
        return doc
    if "intentGraph" in doc:
        return from_hotl(doc)
    if "pattern" in doc:
        op = PATTERN_OPS.get(doc["pattern"])
        if not op:
            raise TopologyError("unsupported_pattern", f"pattern {doc['pattern']!r} has no executable mapping")
        lanes = doc.get("lanes") or []
        branches = [{"op": "call", "id": l.get("role", f"l{i}"), "select": _node_sel(l)} for i, l in enumerate(lanes) if _node_sel(l)]
        hub = next((b for b, l in zip(branches, lanes) if l.get("role") in REDUCER_ROLES), None)
        rest = [b for b in branches if b is not hub]
        sel = {k: doc[k] for k in ("models", "family", "pinned", "lanes") if k in doc and not branches}
        if op == "call":
            root = (branches or [{"op": "call", "select": sel}])[0]
        elif op == "sequence":
            root = {"op": "sequence", "steps": branches}
        elif op in ("council",) and hub:
            root = {"op": "council", "members": rest, "chair": hub}
        elif op == "fanout" and hub:
            root = {"op": "reducer", "inputs": {"op": "fanout", "branches": rest}, "reducer": hub}
        else:
            root = {"op": op, "branches": branches} if branches else {"op": op, "select": sel}
        return {"id": doc.get("id", doc["pattern"]), "tier": doc.get("tier"), "allow_paid": bool(doc.get("allow_paid")),
                "sanitized": doc.get("sanitized"), "prompt": doc.get("prompt", ""), "root": root}
    raise TopologyError("bad_topology", "expected `root` (native), `intentGraph` (HOTL/AODL 0.2) or `pattern` (hermes-aodl)")


# --- plan: resolve + authorize every node before any call ------------------------------------------------------------
@dataclass
class PNode:
    id: str
    op: str
    spec: dict
    children: list = field(default_factory=list)       # branches / inputs / members / steps
    eps: list = field(default_factory=list)            # call: ordered candidates (first is primary)
    reducer: "PNode | None" = None
    cls: security.Classification | None = None
    depth: int = 0

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()
        if self.reducer:
            yield from self.reducer.walk()


@dataclass
class Plan:
    id: str
    prompt: str
    cls: security.Classification
    allow_paid: bool
    root: PNode
    denials: list = field(default_factory=list)

    def calls(self) -> int:
        return sum(len(n.eps[:1]) for n in self.root.walk() if n.op == "call")

    def public(self) -> dict:
        def node(n: PNode) -> dict:
            d = {"id": n.id, "op": n.op}
            if n.op == "call":
                d["endpoint"] = [e.id for e in n.eps]
            if n.children:
                d["children"] = [node(c) for c in n.children]
            if n.reducer:
                d["reducer"] = node(n.reducer)
            return d
        return {"id": self.id, "tier": self.cls.effective, "allow_paid": self.allow_paid, "calls": self.calls(),
                "classification": self.cls.public(), "root": node(self.root)}


class Planner:
    def __init__(self, reg: Registry, live: Live, cfg: Config, topo: dict):
        self.reg, self.live, self.cfg, self.topo = reg, live, cfg, topo
        self.allow_paid = bool(topo.get("allow_paid", False))
        self.prompt = str(topo.get("prompt") or "")
        try:
            declared = security.parse_tier(topo.get("tier"))
        except ValueError as e:
            raise TopologyError("invalid_privacy_tier", str(e), 400)
        text = "\n".join([self.prompt] + [str(n.get(k, "")) for n in self._raw_nodes(topo["root"]) for k in ("prompt", "system")])
        self.cls = security.classify(declared, text, topo.get("sanitized"))
        self.denials: list = []
        self.count = 0
        self.nodes = 0

    @staticmethod
    def _raw_nodes(n):
        if isinstance(n, list):
            for x in n:
                yield from Planner._raw_nodes(x)
        elif isinstance(n, dict):
            yield n
            for k in ("branches", "members", "steps", "inputs"):
                if k in n:
                    yield from Planner._raw_nodes(n[k])
            for k in ("reducer", "chair"):
                if isinstance(n.get(k), dict):
                    yield from Planner._raw_nodes(n[k])

    def _deny(self, node_id, ep_id, d: security.Decision):
        self.denials.append({"node": node_id, "endpoint": ep_id, "code": d.code, "reason": d.reason, "status": d.status})

    def _node_cls(self, spec: dict) -> security.Classification:
        if not spec.get("tier"):
            return self.cls
        try:
            t = security.parse_tier(spec["tier"])
        except ValueError as e:
            raise TopologyError("invalid_privacy_tier", str(e))
        declared = join(self.cls.declared or "T1", t)  # a node may raise the tier, never lower it
        return security.classify(declared, self.prompt, self.topo.get("sanitized"))

    def _resolve(self, nid: str, sel: dict, cls: security.Classification, n_default: int = 1) -> list:
        reg, sr_urls = self.reg, (self.cfg.sr_url, self.cfg.sr_shadow_url)
        sel = dict(sel or {})
        pool: list[list[Endpoint]] = []   # one candidate list per branch
        ids = sel.get("endpoints") or ([sel["endpoint"]] if sel.get("endpoint") else [])
        models = sel.get("models")
        if ids:
            for i in ids:
                e = reg.get(i) or (tokenomics._sr_endpoint(reg, i, i.split("/", 2)[-1]) if i.startswith(("vllm-sr/m/", "vllm-sr/b/")) else None)
                if not e:
                    raise TopologyError("unknown_endpoint", f"node {nid}: unknown endpoint {i!r}", 404)
                pool.append([e])
        elif isinstance(models, list):
            for key in models:
                cands = reg.models_for(key) or [tokenomics._sr_endpoint(reg, f"vllm-sr/m/{key}", key)]
                ok = []
                for e in cands:
                    d = security.authorize(e, cls, self.allow_paid, sr_urls)
                    (ok.append(e) if d.allow else self._deny(nid, e.id, d))
                ok = [s.ep for s in tokenomics.rank(ok, self.live, self.cfg) if s.burn["eligible"]]
                pool.append(ok[:1])
        elif any(k in sel for k in ("lanes", "models", "family", "pinned")):
            lanes = int(sel.get("lanes") or (models if isinstance(models, int) else 0) or n_default)
            p = tokenomics.plan_lanes(reg, self.live, self.cfg, lanes, models if isinstance(models, int) else None, sel.get("family"),
                                      cls.effective if not cls.sanitized_by else "T1", bool(sel.get("pinned")), self.allow_paid, cls.sanitized_by)
            for l in p["lanes"]:
                pool.append([reg.get(l["endpoint"]) or tokenomics._sr_endpoint(reg, l["endpoint"], l["model"])])
            if not p["lanes"]:
                self._deny(nid, None, security.Decision(False, 403, "no_eligible_endpoint", f"no endpoint for tier {cls.effective}: {p.get('warnings')}"))
        else:
            cands, refused = tokenomics.select_candidates(security.Route("auto"), cls, self.allow_paid, reg, self.live, self.cfg)
            for eid, d in refused:
                if d.code != "tier_exceeds_lane":
                    self._deny(nid, eid, d)
            if not cands:
                self._deny(nid, None, security.Decision(False, 403, "no_eligible_endpoint", f"no endpoint may receive {cls.effective} data"))
            pool.append(cands[: self.cfg.fallback_attempts])
        out = []
        for cands in pool:
            ok = []
            for e in cands:
                d = security.authorize(e, cls, self.allow_paid, sr_urls)
                (ok.append(e) if d.allow else self._deny(nid, e.id, d))
            out.append(ok)
        return out

    def node(self, spec, path: str, depth: int) -> PNode:
        if not isinstance(spec, dict):
            raise TopologyError("bad_node", f"{path}: node must be an object")
        op = spec.get("op", "call")
        if op not in OPS:
            raise TopologyError("unknown_op", f"{path}: unknown op {op!r}; expected one of {', '.join(OPS)}")
        if depth > MAX_DEPTH:
            raise TopologyError("too_deep", f"{path}: topology deeper than {MAX_DEPTH}")
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise TopologyError("too_many_nodes", f"topology has more than {MAX_NODES} nodes")
        nid = str(spec.get("id") or path)
        cls = self._node_cls(spec)
        n = PNode(nid, op, spec, cls=cls, depth=depth)
        if op == "call":
            cands = self._resolve(nid, spec.get("select") or _node_sel(spec), cls)
            flat = [e for c in cands for e in c]
            n.eps = flat
            self.count += 1
            return n
        # fan-style ops: explicit branches, or a selector that expands to N call branches
        key = {"sequence": "steps", "council": "members", "reducer": "inputs"}.get(op, "branches")
        raw = spec.get(key)
        if isinstance(raw, dict):
            raw = [raw]
        if raw:
            n.children = [self.node(b, f"{nid}.{i}", depth + 1) for i, b in enumerate(raw)]
        elif spec.get("select"):
            per_branch = self._resolve(nid, spec["select"], cls, n_default=int(spec.get("n") or 2))
            for i, cands in enumerate(per_branch):
                child = PNode(f"{nid}.{i}", "call", {"op": "call", "prompt": spec.get("prompt")}, eps=cands, cls=cls, depth=depth + 1)
                n.children.append(child)
                self.count += 1
        else:
            raise TopologyError("empty_node", f"{nid}: {op} needs `{key}` or `select`")
        if not n.children:
            self._refuse(f"{nid}: selector matched no permitted endpoint")
        if len(n.children) > MAX_WIDTH:
            raise TopologyError("too_wide", f"{nid}: {len(n.children)} branches exceeds {MAX_WIDTH}")
        if op in ("reducer", "council"):
            red = spec.get("reducer") if op == "reducer" else spec.get("chair")
            if not isinstance(red, dict):
                raise TopologyError("empty_node", f"{nid}: {op} needs a `{'reducer' if op == 'reducer' else 'chair'}` call node")
            # the reducer sees every branch's output, so it is judged on the join of the request tier and its own
            n.reducer = self.node({**red, "op": "call"}, f"{nid}.reduce", depth + 1)
        if op == "quorum":
            k = int(spec.get("k", len(n.children) // 2 + 1))
            if not 1 <= k <= len(n.children):
                raise TopologyError("bad_quorum", f"{nid}: k={k} outside 1..{len(n.children)}")
        return n

    def build(self) -> Plan:
        root = self.node(self.topo["root"], "root", 0)
        if self.count > MAX_CALLS:
            raise TopologyError("too_many_calls", f"topology makes {self.count} calls; limit {MAX_CALLS}")
        if self.cls.effective == "T4":
            raise TopologyError("secret_refused", "T4 (secret) content is never sent to any model", 403, [self.cls.public()])
        empty = [n.id for n in root.walk() if n.op == "call" and not n.eps]
        if empty:
            # a call left with no permitted endpoint fails the whole plan; refused fallback candidates alone do not
            self._refuse(f"no permitted endpoint for node(s) {', '.join(empty)}")
        return Plan(str(self.topo.get("id") or "topology"), self.prompt, self.cls, self.allow_paid, root, self.denials)

    def _refuse(self, why: str):
        d = self.denials
        raise TopologyError(d[0]["code"] if d else "no_eligible_endpoint",
                            f"{why}; refused by the privacy/spend gate: " + "; ".join(f"{x['node']}→{x['endpoint']}: {x['code']}" for x in d[:6]),
                            max((x["status"] for x in d), default=403), d)


def plan(doc: dict, reg: Registry, live: Live, cfg: Config) -> Plan:
    return Planner(reg, live, cfg, normalize(doc)).build()


# --- execute -------------------------------------------------------------------------------------------------------
@dataclass
class Result:
    ok: bool
    text: str = ""
    outputs: list = field(default_factory=list)     # [{endpoint, text, ok, status, elapsed}]
    error: str | None = None
    meta: dict = field(default_factory=dict)


class Runner:
    def __init__(self, plan_: Plan, cfg: Config, chat=upstream.chat):
        self.plan, self.cfg, self.chat = plan_, cfg, chat
        self.trace: list = []
        self._lock = threading.Lock()
        self._sems: dict = {}
        self.cancel = upstream.Cancel()

    # per-provider concurrency (Groq 30 rpm, local llama-server 1 slot, ...)
    def _sem(self, ep: Endpoint):
        with self._lock:
            return self._sems.setdefault(ep.provider, threading.BoundedSemaphore(max(ep.max_concurrency, 1)))

    def _log(self, **kw):
        with self._lock:
            self.trace.append({"t": round(time.monotonic() - self.t0, 3), **kw})

    def _messages(self, n: PNode, prev: str, inputs: str = "") -> list:
        spec = n.spec
        if spec.get("messages"):
            return spec["messages"]
        tpl = spec.get("prompt") or self.plan.prompt
        fill = {"prev": prev, "prompt": self.plan.prompt, "inputs": inputs}
        text = re.sub(r"\{(prev|prompt|inputs)\}", lambda m: fill[m.group(1)], tpl)
        msgs = [{"role": "system", "content": spec["system"]}] if spec.get("system") else []
        return msgs + [{"role": "user", "content": text}]

    def call(self, n: PNode, cancel: upstream.Cancel, prev: str = "", inputs: str = "") -> Result:
        body = {"messages": self._messages(n, prev, inputs), **(n.spec.get("params") or {})}
        last = None
        for ep in n.eps[: self.cfg.fallback_attempts]:
            sem = self._sem(ep)
            while not sem.acquire(timeout=0.05):
                if cancel.cancelled:
                    return Result(False, error="cancelled", meta={"cancelled": True})
            try:
                r = self.chat(ep, body, self.cfg.request_timeout, cancel, {"X-Functional-SR-Node": n.id})
            finally:
                sem.release()
            ok = r.ok and bool(r.text.strip())
            self._log(node=n.id, endpoint=ep.id, status=r.status, ok=ok, elapsed=round(r.elapsed, 3), error=r.error, chars=len(r.text))
            out = {"endpoint": ep.id, "text": r.text, "ok": ok, "status": r.status, "elapsed": round(r.elapsed, 3)}
            last = Result(ok, r.text if ok else "", [out], None if ok else (r.error or f"HTTP {r.status}" if not r.ok else "empty reply"),
                          {"cancelled": r.error == "cancelled"})
            if ok or cancel.cancelled or not (r.retryable or (r.ok and not r.text.strip())):
                break
        return last or Result(False, error="no endpoint")

    def _accept(self, n: PNode, text: str) -> bool:
        a = n.spec.get("accept") or {}
        t = text.strip()
        return bool(t) and len(t) >= int(a.get("min_chars", 1)) and (not a.get("contains") or a["contains"] in t) \
            and (not a.get("regex") or re.search(a["regex"], t) is not None)

    def _kids(self, n: PNode, cancel, prev: str):
        """Run children concurrently; yields (child, Result, token) as they finish. Caller cancels the rest."""
        pool = cf.ThreadPoolExecutor(max_workers=max(len(n.children), 1), thread_name_prefix=f"fsr-{n.id}")
        toks = {c.id + str(i): cancel.child() for i, c in enumerate(n.children)}
        futs = {}
        for i, c in enumerate(n.children):
            tok = toks[c.id + str(i)]
            futs[pool.submit(self.exec, c, tok, prev)] = (c, tok)
        return pool, futs

    def exec(self, n: PNode, cancel: upstream.Cancel, prev: str = "") -> Result:
        if cancel.cancelled:
            return Result(False, error="cancelled", meta={"cancelled": True})
        if n.op == "call":
            return self.call(n, cancel, prev)
        if n.op == "sequence":
            text, outs = prev, []
            for c in n.children:
                r = self.exec(c, cancel, text)
                outs += r.outputs
                if not r.ok:
                    return Result(False, text, outs, f"step {c.id} failed: {r.error}")
                text = r.text
            return Result(True, text, outs)
        if n.op in ("race", "fanout", "quorum", "reducer", "council"):
            return self._fan(n, cancel, prev)
        return Result(False, error=f"unsupported op {n.op}")

    def _fan(self, n: PNode, cancel, prev: str) -> Result:
        pool, futs = self._kids(n, cancel, prev)
        pending, done_res = set(futs), []
        winner, groups = None, {}
        k = int(n.spec.get("k", len(n.children) // 2 + 1)) if n.op == "quorum" else 0
        agree = n.spec.get("agree", "normalized")
        norm = (lambda s: s.strip()) if agree == "exact" else (lambda s: re.sub(r"\W+", " ", s.lower()).strip())
        try:
            while pending:
                done, pending = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
                for f in done:
                    c, tok = futs[f]
                    r = f.result()
                    done_res.append((c, r))
                    if n.op == "race" and r.ok and self._accept(n, r.text) and winner is None:
                        winner = (c, r)
                    elif n.op == "quorum" and r.ok:
                        key = "any" if agree == "completion" else norm(r.text)
                        groups.setdefault(key, []).append((c, r))
                        if len(groups[key]) >= k and winner is None:
                            winner = (c, groups[key][0][1])
                if winner is not None:
                    break
        finally:
            for f in pending:
                futs[f][1].cancel()
            pool.shutdown(wait=False, cancel_futures=True)
        cancelled = sorted(futs[f][0].id for f in pending)
        outs = [o for _, r in done_res for o in r.outputs]
        if n.op == "race":
            if winner is None:
                return Result(False, "", outs, "race_no_winner: " + "; ".join(f"{c.id}: {r.error}" for c, r in done_res))
            c, r = winner
            return Result(True, r.text, outs, meta={"winner": r.outputs[0]["endpoint"] if r.outputs else c.id, "cancelled": cancelled})
        if n.op == "quorum":
            if winner is None:
                return Result(False, "", outs, f"quorum_not_reached: need {k} of {len(n.children)}, "
                              f"best agreement {max((len(v) for v in groups.values()), default=0)}", {"votes": {g: len(v) for g, v in groups.items()}})
            return Result(True, winner[1].text, outs, meta={"k": k, "n": len(n.children), "agreement": max(len(v) for v in groups.values()),
                                                           "cancelled": cancelled})
        # fanout / reducer / council: wait for all children (the loop above ran to completion)
        good = [(c, r) for c, r in done_res if r.ok]
        min_ok = int(n.spec.get("min_ok", 1))
        if len(good) < min_ok:
            return Result(False, "", outs, f"fanout_below_min_ok: {len(good)} of {len(n.children)} answered (min_ok={min_ok})")
        order = {c.id: i for i, c in enumerate(n.children)}
        good.sort(key=lambda x: order[x[0].id])
        joined = "\n\n".join(f"[{i + 1}] ({r.outputs[0]['endpoint'] if r.outputs else c.id})\n{r.text}" for i, (c, r) in enumerate(good))
        if n.op == "fanout":
            return Result(True, joined, outs, meta={"answered": len(good), "of": len(n.children)})
        rr = self.call(n.reducer, cancel, prev, inputs=joined) if n.reducer else Result(False, error="no reducer")
        return Result(rr.ok, rr.text, outs + rr.outputs, rr.error, {"answered": len(good), "of": len(n.children), "reduced_by": rr.outputs[0]["endpoint"] if rr.outputs else None})

    def run(self) -> dict:
        self.t0 = time.monotonic()
        root = self.plan.root
        # reducer/council nodes without an explicit reducer prompt use a default template
        for n in root.walk():
            if n.op in ("reducer", "council") and n.reducer and not n.reducer.spec.get("prompt"):
                n.reducer.spec = {**n.reducer.spec, "prompt": n.spec.get("prompt") or DEFAULT_REDUCE}
        r = self.exec(root, self.cancel)
        return {"ok": r.ok, "output": r.text, "error": r.error, "elapsed": round(time.monotonic() - self.t0, 3), "meta": r.meta,
                "outputs": r.outputs, "trace": sorted(self.trace, key=lambda t: t["t"]), "tier": self.plan.cls.effective}


DEFAULT_REDUCE = ("You are given several candidate answers to the same request. Produce the single best final answer.\n\n"
                  "Request:\n{prompt}\n\nCandidates:\n{inputs}")


def run(doc: dict, reg: Registry, live: Live, cfg: Config, chat=upstream.chat) -> dict:
    p = plan(doc, reg, live, cfg)
    out = Runner(p, cfg, chat).run()
    out["plan"] = p.public()
    return out


# --- vllm-sr v0.5 compiler -------------------------------------------------------------------------------------------
_PLAIN = re.compile(r"^[A-Za-z_./][A-Za-z0-9_./-]*$")
_RESERVED = {"true", "false", "null", "yes", "no", "on", "off", "y", "n", "~"}


def _scalar(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    if isinstance(v, (int, float)):
        return json.dumps(v)
    s = str(v)
    return s if _PLAIN.match(s) and s.lower() not in _RESERVED else json.dumps(s)


def to_yaml(obj, indent: int = 0) -> str:
    """Block-style YAML for plain dict/list/scalar trees (no PyYAML on Studio)."""
    pad = "  " * indent
    lines = []
    if isinstance(obj, dict):
        if not obj:
            return pad + "{}"
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{_scalar(k)}:")
                lines.append(to_yaml(v, indent + 1))
            else:
                lines.append(f"{pad}{_scalar(k)}: " + ("{}" if v == {} else "[]" if v == [] else _scalar(v)))
    elif isinstance(obj, list):
        if not obj:
            return pad + "[]"
        for v in obj:
            if isinstance(v, dict) and v:
                inner = to_yaml(v, indent + 1).split("\n")
                lines.append(f"{pad}- " + inner[0].lstrip())
                lines += inner[1:]
            elif isinstance(v, list) and v:
                lines.append(f"{pad}-")
                lines.append(to_yaml(v, indent + 1))
            else:
                lines.append(f"{pad}- " + ("{}" if v == {} else "[]" if v == [] else _scalar(v)))
    else:
        return pad + _scalar(obj)
    return "\n".join(lines)


def _router_models(n: PNode) -> tuple[list, list]:
    """(router backend names, reasons this subtree cannot run inside the router)."""
    names, why = [], []
    for c in n.walk():
        if c.op != "call":
            continue
        for e in c.eps[:1]:
            if e.kind != "sr_free":
                why.append(f"{c.id}: {e.id} is {e.kind}, not a router free-pool backend")
            elif not e.router_name:
                why.append(f"{c.id}: {e.id} is a cascade/group, not a named router backend")
            elif e.router_name not in names:
                names.append(e.router_name)
        if c.cls and c.cls.free_tier != "T0":
            why.append(f"{c.id}: tier {c.cls.effective} is not T0 (free lanes are T0 only)")
        if not c.eps:
            why.append(f"{c.id}: no endpoint")
    return names, why


def _fusion(judge: str, models: list, min_ok: int, conc: int, policy: str = "fail") -> dict:
    return {"type": "fusion", "minimum_candidates": 2 if len(models) > 1 else 1, "on_error": "skip",
            "fusion": {"model": judge, "analysis_models": models, "analysis_mode": "separate", "max_concurrent": conc,
                       "max_completion_tokens": 512, "round_timeout_seconds": 90, "min_successful_responses": min_ok,
                       "temperature": 0.2, "include_analysis": True, "include_intermediate_responses": True,
                       "quorum_failure_policy": policy, "judge_prompt_version": "fusion-v1"}}


def _workflows(planner: str, parallel: int, steps: int, min_ok: int = 1) -> dict:
    return {"type": "workflows", "minimum_candidates": 1, "on_error": "skip",
            "workflows": {"mode": "dynamic", "planner": {"model": planner}, "max_steps": steps, "max_parallel": parallel,
                          "round_timeout_seconds": 90, "min_successful_responses": min_ok, "include_intermediate_responses": True}}


def _algo(n: PNode, models: list) -> tuple[dict, bool, str]:
    """-> (algorithm block, exact?, note). exact=False: the router runs the closest v0.5 looper, not the same semantics."""
    conc = max(1, min(len(models), 8))
    if n.op == "quorum":
        k = int(n.spec.get("k", len(n.children) // 2 + 1))
        return _fusion(models[0], models, k, conc), n.spec.get("agree") == "completion", \
            "fusion min_successful_responses=k: k completions, judged; exact k-way text agreement stays Studio-side"
    if n.op == "fanout":
        return _fusion(models[0], models, int(n.spec.get("min_ok", 1)), conc), True, "fusion panel returning intermediate responses"
    if n.op in ("reducer", "council"):
        judge = (n.reducer.eps[0].router_name if n.reducer and n.reducer.eps else models[0])
        return _fusion(judge, [m for m in models if m != judge] or models, int(n.spec.get("min_ok", 1)), conc), True, "fusion panel + judge = reducer/chair"
    if n.op == "race":
        return _workflows(models[0], len(models), 1), False, "no first-wins looper in v0.5: parallel workflow, min_successful_responses=1; loser cancellation stays Studio-side"
    if n.op == "sequence":
        return _workflows(models[0], 1, max(len(n.children), 1)), False, "planner-driven workflow, one step at a time; prompt chaining ({prev}) stays Studio-side"
    return {}, False, ""


def compile_v05(p: Plan) -> dict:
    """Eligible T0 free-pool subgraphs -> vllm-sr v0.5 recipes + entrypoints. Everything else is listed in <private:host-name> (executed here)."""
    recipes, entry, compiled, studio, required = [], [], [], [], []

    def visit(n: PNode):
        if n.op == "call":
            studio.append({"node": n.id, "op": "call", "reasons": ["single calls go through vllm-sr/m|b/<model> directly"]})
            return
        names, why = _router_models(n)
        if not why and names:
            algo, exact, note = _algo(n, names)
            if algo:
                rname = re.sub(r"[^a-z0-9-]+", "-", f"fsr-{p.id}-{n.id}".lower()).strip("-")
                ep_name = f"vllm-sr/fsr/{rname[4:]}"
                recipes.append({"name": rname, "description": f"Functional SR {n.op} {n.id} (T0 free pool, compiled from topology {p.id})",
                                "routing": {"decisions": [{"name": rname, "description": f"{n.op}: {note}", "priority": 100,
                                                           "rules": {"operator": "AND", "conditions": []},
                                                           "modelRefs": [{"model": m, "use_reasoning": False} for m in names],
                                                           "algorithm": algo}]}})
                entry.append({"model_names": [ep_name], "recipe": rname})
                compiled.append({"node": n.id, "op": n.op, "recipe": rname, "entrypoint": ep_name, "algorithm": algo["type"],
                                 "exact": exact, "models": names, "note": note})
                required.extend(m for m in names if m not in required)
                return
            why = why or [f"{n.id}: op {n.op} has no v0.5 mapping"]
        studio.append({"node": n.id, "op": n.op, "reasons": why or ["no router-backed models"]})
        for c in n.children:
            visit(c)
        if n.reducer:
            studio.append({"node": n.reducer.id, "op": "call", "reasons": ["reducer runs on its own endpoint (Studio)"]})

    visit(p.root)
    frag = {"recipes": recipes, "entrypoints": entry} if recipes else {}
    header = (f"# Functional SR -> vllm-sr v0.5 fragment, topology {p.id}. Generated; merge `recipes:`/`entrypoints:` into the\n"
              f"# router config AFTER `free_pool.py render` (render rewrites config.yaml). Requires v0.5 looper support (mbp runs v0.3).\n"
              f"# Models must already exist under providers.models / routing.modelCards: {', '.join(required) or 'none'}\n")
    return {"version": "0.5", "topology": p.id, "tier": p.cls.effective, "compiled": compiled, "studio": studio, "requires_models": required,
            "fragment": frag, "yaml": header + to_yaml(frag) + "\n" if frag else ""}
