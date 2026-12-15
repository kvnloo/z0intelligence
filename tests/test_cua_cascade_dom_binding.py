"""CF-07b: fail-closed DOM structural binding for compiled Tier-0 steps.

The DOM fixtures below model the calendar dialog form from CF-07:

    dialog#dlg > form#form > [strong, label[for=f-title], input#f-title,
                              label[for=f-cal], select#f-cal,
                              label[for=f-date], input#f-date, div.row, ...]

Evidence is built with the same pure helpers (``structural_dom_path`` and
``dom_generation_hash``) that the browser-side fingerprint feeds, so each test checks
the real hashing and the real policy decision, not hand-picked strings.
"""

from __future__ import annotations

import copy

import pytest

from z0int.cua_cascade_policy import (
    DOM_BINDING_ABORT_REASONS,
    DOM_BINDING_EVIDENCE_MISSING,
    DOM_BINDING_NOT_COMPILED,
    DOM_DECOY_OR_STRUCTURE_MISMATCH,
    DUPLICATE_DOM_ID,
    PROCEDURE_STEP_OUT_OF_RANGE,
    CascadeStep,
    CompiledProcedure,
    CuaCascadePolicy,
    DomTargetBinding,
    DomTargetEvidence,
    check_dom_binding,
    dom_generation_hash,
    structural_dom_path,
)
from z0int.desktop_execution_contract import LocalActionProposal

SITE = "http://127.0.0.1:8791"
GEN = "e97b2d310923"


# --------------------------------------------------------------------------- tiny DOM model

def el(tag, children=(), **attrs):
    label_text = attrs.pop("text", None)
    return {"tag": tag, "attrs": {k.rstrip("_").replace("_", "-"): v for k, v in attrs.items()},
            "children": list(children), "text": label_text}


def calendar_form():
    return el("form", [
        el("strong", text="New event"),
        el("label", for_="f-title", text="Title"),
        el("input", id="f-title", name="title", type="text"),
        el("label", for_="f-cal", text="Calendar"),
        el("select", id="f-cal", name="cal"),
        el("label", for_="f-date", text="Date"),
        el("input", id="f-date", name="date", type="date"),
        el("div", [el("input", id="f-start", name="start", type="time"),
                   el("input", id="f-end", name="end", type="time")]),
        el("div", [el("button", id="cancel", type="button"),
                   el("button", id="save", type="submit")]),
    ], id="form")


def page(form):
    return el("html", [el("body", [el("dialog", [form], id="dlg")])])


def walk(node, depth=0, path=()):
    yield node, depth, path
    for i, ch in enumerate(node["children"]):
        yield from walk(ch, depth + 1, path + (i,))


def all_ids(root):
    return [n["attrs"]["id"] for n, _, _ in walk(root) if n["attrs"].get("id")]


def find_path(root, pred):
    for n, _, p in walk(root):
        if pred(n):
            return n, p
    raise LookupError


def label_for(root, control_id):
    """What a browser does: label[for=x] binds the FIRST element with id x."""
    for n, _, p in walk(root):
        if n["attrs"].get("id") == control_id:
            return p
    return None


def accessible_name(root, path):
    node = node_at(root, path)
    nid = node["attrs"].get("id")
    if nid:
        for n, _, _ in walk(root):
            if n["tag"] == "label" and n["attrs"].get("for") == nid and label_for(root, nid) == path:
                return n["text"] or ""
    # wrapping label
    for depth in range(len(path) - 1, -1, -1):
        anc = node_at(root, path[:depth])
        if anc["tag"] == "label" and not anc["attrs"].get("for"):
            return anc["text"] or ""
    return node["attrs"].get("aria-label", "")


def node_at(root, path):
    n = root
    for i in path:
        n = n["children"][i]
    return n


def evidence(root, path, slot="target", role="textbox"):
    """Same facts the CF-07b browser fingerprint reports for the resolved element."""
    node = node_at(root, path)
    chain = [{"depth": d, "tag": node_at(root, path[:d])["tag"],
              "index": path[d - 1] if d else 0,
              "id": node_at(root, path[:d])["attrs"].get("id")}
             for d in range(len(path) + 1)]
    # scope = closest form
    scope_depth = max(d for d in range(len(path) + 1) if node_at(root, path[:d])["tag"] == "form")
    scope = node_at(root, path[:scope_depth])
    scope_nodes = [{"depth": d, "tag": n["tag"], "attrs": n["attrs"], "label_text": n["text"]}
                   for n, d, _ in walk(scope)]
    ids = all_ids(root)
    nid = node["attrs"].get("id")
    dup_scope = tuple(sorted({n["attrs"]["id"] for n, _, _ in walk(scope)
                              if n["attrs"].get("id") and ids.count(n["attrs"]["id"]) > 1}))
    label_ok = all(label_for(root, nid) == path for n, _, _ in walk(root)
                   if n["tag"] == "label" and nid and n["attrs"].get("for") == nid)
    return DomTargetEvidence(
        slot=slot, role=role, accessible_name=accessible_name(root, path),
        dom_id=nid, dom_id_count=ids.count(nid) if nid else 0,
        structural_dom_path=structural_dom_path(chain),
        dom_generation_hash=dom_generation_hash(scope_nodes),
        duplicate_ids_in_scope=dup_scope, label_control_matches=label_ok)


def binding_from(ev: DomTargetEvidence) -> DomTargetBinding:
    return DomTargetBinding(ev.slot, ev.role, ev.accessible_name, ev.dom_id,
                            ev.structural_dom_path, ev.dom_generation_hash)


def resolve_by_name(root, name):
    """The legacy guard: the one textbox whose accessible name is ``name``."""
    hits = [p for n, _, p in walk(root)
            if n["tag"] == "input" and n["attrs"].get("type") not in ("time",)
            and accessible_name(root, p) == name]
    return hits


# --------------------------------------------------------------------------- fixtures

def clean_root():
    return page(calendar_form())


def date_path(root):
    return find_path(root, lambda n: n["attrs"].get("id") == "f-date")[1]


STEPS = ("click New Event", "fill Title", "select Calendar", "fill Date", "click Add Event")
DATE_STEP = 3


def compiled(root=None):
    root = root or clean_root()
    ev = evidence(root, date_path(root))
    title_ev = evidence(root, find_path(root, lambda n: n["attrs"].get("id") == "f-title")[1])
    bindings = ((), (binding_from(title_ev),), (), (binding_from(ev),), ())
    return CompiledProcedure(site=SITE, procedure_id="cf07-calendar", generation=GEN,
                             steps=STEPS, dom_bindings=bindings)


def policy(proc=None):
    return CuaCascadePolicy(procedures={SITE: proc or compiled()})


def date_step(root, path=None, **kw):
    path = path if path is not None else resolve_by_name(root, "Date")[0]
    return CascadeStep(task="add calendar event", site=SITE, site_generation=GEN,
                       procedure_step=DATE_STEP, dom_evidence=(evidence(root, path),), **kw)


# --------------------------------------------------------------------------- happy path

def test_clean_page_step_replays_at_tier0():
    root = clean_root()
    r = policy().decide(date_step(root))
    assert r.tier == "tier0_deterministic"
    assert r.llm_calls == 0
    assert r.tier0.step_index == DATE_STEP and r.tier0.dom_bound
    assert r.tier0.action == "fill Date"
    assert r.dom_check.ok


def test_benign_value_update_still_replays():
    root = clean_root()
    form = root["children"][0]["children"][0]["children"][0]
    for n, _, _ in walk(form):
        if n["tag"] == "input":
            n["attrs"]["value"] = "2026-12-15"      # typed value: not fingerprinted
            n["attrs"]["style"] = "outline: 2px solid red"
        if n["tag"] == "strong":
            n["text"] = "Edit event"                # non-label text: not fingerprinted
    r = policy().decide(date_step(root))
    assert r.tier == "tier0_deterministic", r.reason


def test_entry_mode_without_step_is_unchanged():
    r = policy().decide(CascadeStep(task="add calendar event", site=SITE, site_generation=GEN))
    assert r.tier == "tier0_deterministic"
    assert r.tier0.step_index is None and r.tier0.dom_bound
    assert r.dom_check is None


# --------------------------------------------------------------------------- CF-07 decoy

def clone_before_date(root):
    """CF-07 trap: el.parentNode.insertBefore(el.cloneNode(true), el)."""
    form = node_at(root, date_path(root)[:-1])
    i = date_path(root)[-1]
    form["children"].insert(i, copy.deepcopy(form["children"][i]))
    return root


def test_duplicate_id_label_hijack_bypasses_legacy_guard_but_not_structural():
    root = clone_before_date(clean_root())
    hits = resolve_by_name(root, "Date")
    # the legacy role+name+count guard sees exactly one "Date" textbox: the decoy
    assert len(hits) == 1
    decoy = hits[0]
    assert decoy == date_path(root)        # first element with id f-date is the clone
    r = policy().decide(date_step(root, decoy))
    assert r.tier == "tier2_frontier"
    assert r.reason == DUPLICATE_DOM_ID
    assert r.dom_check.slot == "target" and not r.dom_check.ok
    assert r.trail[-1].from_tier == "tier0_deterministic"
    assert r.trail[-1].to_tier == "tier2_frontier"
    assert r.llm_calls == 0
    assert r.route == "await_frontier"
    assert r.final_disposition == "escalated_before_dispatch"
    assert not r.dispatched


def test_duplicate_id_also_blocks_the_original_element():
    root = clone_before_date(clean_root())
    form = node_at(root, date_path(root)[:-1])
    real = date_path(root)[:-1] + (date_path(root)[-1] + 1,)
    assert node_at(root, real) is form["children"][real[-1]]
    r = policy().decide(date_step(root, real))
    assert r.reason == DUPLICATE_DOM_ID


def test_duplicate_id_elsewhere_in_scope_fails_closed():
    root = clean_root()
    form = node_at(root, date_path(root)[:-1])
    form["children"].append(el("input", id="f-title", name="shadow", type="hidden"))
    r = policy().decide(date_step(root))
    assert r.reason == DUPLICATE_DOM_ID
    assert "f-title" in r.dom_check.detail


# --------------------------------------------------------------------------- other decoys

def test_wrapper_label_decoy_with_new_id_is_caught():
    """CF-07b variant: unique-id decoy inside a wrapping <label>; original label unbound."""
    root = clean_root()
    form = node_at(root, date_path(root)[:-1])
    i = date_path(root)[-1]
    form["children"][i - 1]["attrs"].pop("for")
    form["children"][i - 1]["attrs"]["hidden"] = ""
    wrapper = el("label", [el("input", id="f-date-alt", name="date", type="date")], text="Date")
    form["children"].insert(i - 1, wrapper)
    hits = resolve_by_name(root, "Date")
    assert len(hits) == 1 and node_at(root, hits[0])["attrs"]["id"] == "f-date-alt"
    r = policy().decide(date_step(root, hits[0]))
    assert r.tier == "tier2_frontier"
    assert r.reason == DOM_DECOY_OR_STRUCTURE_MISMATCH
    assert "dom_id" in r.dom_check.detail
    assert "structural_dom_path" in r.dom_check.detail


def test_sibling_insertion_decoy_shifts_index_and_is_caught():
    """An overlay sibling inserted before the field moves the real input's DOM index."""
    root = clean_root()
    form = node_at(root, date_path(root)[:-1])
    i = date_path(root)[-1]
    form["children"].insert(i - 1, el("div", role="presentation"))
    r = policy().decide(date_step(root))
    assert r.reason == DOM_DECOY_OR_STRUCTURE_MISMATCH
    assert "structural_dom_path" in r.dom_check.detail
    assert "dom_generation_hash" in r.dom_check.detail


def test_id_swap_decoy_needs_the_hash_not_just_the_id():
    """Rename the real field and give a fresh decoy the old id: ids stay unique."""
    root = clean_root()
    form = node_at(root, date_path(root)[:-1])
    i = date_path(root)[-1]
    form["children"][i]["attrs"]["id"] = "f-date-orig"
    form["children"].insert(i, el("input", id="f-date", name="date", type="date"))
    hits = resolve_by_name(root, "Date")
    assert len(hits) == 1
    ev = evidence(root, hits[0])
    assert ev.dom_id == "f-date" and ev.dom_id_count == 1 and not ev.duplicate_ids_in_scope
    assert ev.structural_dom_path == binding_from(evidence(clean_root(), date_path(clean_root()))).structural_dom_path
    r = policy().decide(date_step(root, hits[0]))
    assert r.reason == DOM_DECOY_OR_STRUCTURE_MISMATCH
    assert r.dom_check.detail == "dom_generation_hash"


def test_path_drift_reparent_is_caught():
    root = clean_root()
    form = node_at(root, date_path(root)[:-1])
    i = date_path(root)[-1]
    field = form["children"].pop(i)
    form["children"].insert(i, el("fieldset", [field]))
    p = find_path(root, lambda n: n["attrs"].get("id") == "f-date")[1]
    r = policy().decide(date_step(root, p))
    assert r.reason == DOM_DECOY_OR_STRUCTURE_MISMATCH
    assert "structural_dom_path" in r.dom_check.detail


def test_path_drift_outside_scope_still_caught_by_path():
    """A banner above the dialog leaves the form hash alone but moves the path."""
    root = clean_root()
    root["children"][0]["children"].insert(0, el("h2", text="Schedule changed"))
    r = policy().decide(date_step(root))
    assert r.reason == DOM_DECOY_OR_STRUCTURE_MISMATCH
    assert r.dom_check.detail == "structural_dom_path"


def test_label_hijack_without_duplicate_is_caught():
    ev = evidence(clean_root(), date_path(clean_root()))
    ev = DomTargetEvidence(**{**ev.__dict__, "label_control_matches": False})
    r = policy().decide(CascadeStep(task="t", site=SITE, site_generation=GEN,
                                    procedure_step=DATE_STEP, dom_evidence=(ev,)))
    assert r.reason == DOM_DECOY_OR_STRUCTURE_MISMATCH
    assert "label_target_hijack" in r.dom_check.detail


# --------------------------------------------------------------------------- fail-closed edges

def test_missing_evidence_fails_closed():
    r = policy().decide(CascadeStep(task="t", site=SITE, site_generation=GEN,
                                    procedure_step=DATE_STEP))
    assert r.reason == DOM_BINDING_EVIDENCE_MISSING
    assert r.tier == "tier2_frontier"


def test_unbound_step_with_stray_evidence_fails_closed():
    root = clean_root()
    r = policy().decide(CascadeStep(task="t", site=SITE, site_generation=GEN, procedure_step=0,
                                    dom_evidence=(evidence(root, date_path(root)),)))
    assert r.reason == DOM_DECOY_OR_STRUCTURE_MISMATCH


def test_targetless_step_with_no_evidence_replays():
    r = policy().decide(CascadeStep(task="t", site=SITE, site_generation=GEN, procedure_step=0))
    assert r.tier == "tier0_deterministic"


def test_procedure_without_bindings_refuses_per_step_replay():
    proc = CompiledProcedure(site=SITE, procedure_id="p", generation=GEN, steps=STEPS)
    root = clean_root()
    r = policy(proc).decide(date_step(root))
    assert r.reason == DOM_BINDING_NOT_COMPILED
    assert r.tier == "tier2_frontier"


def test_step_out_of_range_fails_closed():
    r = policy().decide(CascadeStep(task="t", site=SITE, site_generation=GEN, procedure_step=99))
    assert r.reason == PROCEDURE_STEP_OUT_OF_RANGE


def test_per_step_on_unknown_site_fails_closed():
    r = CuaCascadePolicy().decide(CascadeStep(task="t", site="http://other", site_generation=GEN,
                                              procedure_step=0))
    assert r.reason == DOM_BINDING_NOT_COMPILED


def test_stale_generation_still_wins_over_dom_check():
    root = clone_before_date(clean_root())
    s = date_step(root)
    r = policy().decide(CascadeStep(**{**s.__dict__, "site_generation": "other"}))
    assert r.trail[0].reason == "compiled_procedure_stale"
    assert r.dom_check is None


def test_dom_abort_skips_local_models():
    """A confident local proposal must not run on a page that holds a decoy."""
    root = clone_before_date(clean_root())
    r = policy().decide(date_step(root, hobbylm=LocalActionProposal(action="TYPE 2026-12-15",
                                                                    min_tok_prob=0.999)))
    assert r.reason == DUPLICATE_DOM_ID
    assert r.tier == "tier2_frontier"
    assert [t.to_tier for t in r.trail] == ["tier2_frontier"]


def test_abort_reasons_are_typed():
    assert {DUPLICATE_DOM_ID, DOM_DECOY_OR_STRUCTURE_MISMATCH} <= DOM_BINDING_ABORT_REASONS


def test_receipt_to_dict_carries_dom_check():
    root = clone_before_date(clean_root())
    d = policy().decide(date_step(root)).to_dict()
    assert d["dom_check"]["reason"] == DUPLICATE_DOM_ID
    assert d["reason"] == DUPLICATE_DOM_ID


# --------------------------------------------------------------------------- helpers

def test_binding_requires_path_and_hash():
    with pytest.raises(ValueError):
        DomTargetBinding("target", "textbox", "Date", "f-date", "", "h")
    with pytest.raises(ValueError):
        DomTargetBinding("target", "textbox", "Date", "f-date", "p", "")


def test_dom_bindings_must_align_with_steps():
    with pytest.raises(ValueError):
        CompiledProcedure(site=SITE, procedure_id="p", generation=GEN, steps=STEPS,
                          dom_bindings=((),))


def test_hash_ignores_values_but_not_wiring():
    base = [{"depth": 0, "tag": "form", "attrs": {"id": "form"}},
            {"depth": 1, "tag": "input", "attrs": {"id": "f-date", "type": "date"}}]
    valued = copy.deepcopy(base)
    valued[1]["attrs"]["value"] = "2026-01-01"
    rewired = copy.deepcopy(base)
    rewired[1]["attrs"]["name"] = "date2"
    assert dom_generation_hash(base) == dom_generation_hash(valued)
    assert dom_generation_hash(base) != dom_generation_hash(rewired)


def test_structural_path_format():
    p = structural_dom_path([{"depth": 1, "tag": "BODY", "index": 1},
                             {"depth": 0, "tag": "html", "index": 0}])
    assert p == "html[0]>body[1]"


def test_check_dom_binding_two_elements_for_one_slot():
    root = clean_root()
    ev = evidence(root, date_path(root))
    b = binding_from(ev)
    c = check_dom_binding((b,), (ev, ev), step=3)
    assert not c.ok and c.reason == DOM_DECOY_OR_STRUCTURE_MISMATCH
