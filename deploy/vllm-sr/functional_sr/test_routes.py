"""Per-route switch (routes.py): independent disable, fail-closed, rollback, persistence across a fresh Registry/process."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from functional_sr import cli, routes, security as sec, tokenomics as tk  # noqa: E402
from functional_sr.config import Config  # noqa: E402
from functional_sr.registry import Endpoint, Registry  # noqa: E402


def _cfg(tmp_path, **kw):
    c = Config()
    for k in ("limits_json", "pool_json", "pace_json", "boat_best", "live_json", "sr_config_yaml"):
        setattr(c, k, tmp_path / "absent" / k)
    c.local_models = ("voltron-1.3-armc-q4",)
    c.routes_dir = tmp_path / "routes"
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _eps():
    mk = lambda i, kind: Endpoint(id=i, kind=kind, base_url="http://x/v1", model=i, pinned=True)  # noqa: E731
    return {e.id: e for e in (mk("local/voltron-1.3-armc-q4", "local"), mk("vllm-sr/b/nim-inkling-2-small", "sr_free"),
                              mk("vllm-sr/b/nim-step-5-preview", "sr_free"), mk("boat/vendor/zaya-1b", "boat"))}


def test_absent_files_change_nothing(tmp_path):
    eps = _eps()
    assert routes.apply(eps, tmp_path / "routes") == []
    assert not any(e.blocked for e in eps.values())


def test_disable_is_independent_and_scoped(tmp_path):
    d = tmp_path / "routes"
    routes.set_enabled(d, "voltron-local", False, actor="t", reason="drill")
    eps = _eps()
    assert routes.apply(eps, d) == ["voltron-local"]
    assert "route disabled: voltron-local" in eps["local/voltron-1.3-armc-q4"].blocked
    assert eps["vllm-sr/b/nim-inkling-2-small"].blocked is None and eps["vllm-sr/b/nim-step-5-preview"].blocked is None


@pytest.mark.parametrize("rid,blocked_id", [("inkling-small-public", "vllm-sr/b/nim-inkling-2-small"), ("zaya", "boat/vendor/zaya-1b")])
def test_other_routes_block_only_their_endpoints(tmp_path, rid, blocked_id):
    d = tmp_path / "routes"
    routes.set_enabled(d, rid, False, actor="t", reason="x")
    eps = _eps()
    routes.apply(eps, d)
    assert [i for i, e in eps.items() if e.blocked] == [blocked_id]


def test_future_route_preblocks_endpoint_that_appears_later(tmp_path):
    d = tmp_path / "routes"
    routes.set_enabled(d, "inkling-mini-4a", False, actor="t", reason="not promoted")
    eps = _eps()
    eps["vllm-sr/b/nim-inkling-mini-4a"] = Endpoint(id="vllm-sr/b/nim-inkling-mini-4a", kind="sr_free", base_url="u", model="m")
    routes.apply(eps, d)
    assert eps["vllm-sr/b/nim-inkling-mini-4a"].blocked and not eps["vllm-sr/b/nim-inkling-2-small"].blocked


def test_invalid_file_fails_closed(tmp_path):
    d = tmp_path / "routes"
    d.mkdir()
    (d / "voltron-local.toml").write_text("enabled = \"yes\"\n")
    assert routes.read_route(d, "voltron-local")["enabled"] is False
    (d / "zaya.toml").write_text("this is [not toml")
    r = routes.read_route(d, "zaya")
    assert r["enabled"] is False and r["source"] == "invalid-file"


def test_bad_route_id_rejected(tmp_path):
    with pytest.raises(ValueError):
        routes.set_enabled(tmp_path, "../evil", False, actor="t", reason="x")


def test_rollback_including_first_change_and_event_log(tmp_path):
    d = tmp_path / "routes"
    routes.set_enabled(d, "voltron-local", False, actor="t", reason="a")
    routes.set_enabled(d, "voltron-local", True, actor="t", reason="b")
    routes.set_enabled(d, "voltron-local", False, actor="t", reason="c")
    assert routes.rollback(d, "voltron-local", actor="t")["enabled"] is True      # undo c
    assert routes.rollback(d, "voltron-local", actor="t")["enabled"] is False     # undo b
    assert routes.rollback(d, "voltron-local", actor="t")["enabled"] is True      # undo a: back to the implicit default
    with pytest.raises(LookupError):
        routes.rollback(d, "voltron-local", actor="t")
    ev = [__import__("json").loads(x) for x in (d / "route_events.jsonl").read_text().splitlines()]
    assert [(e["from_state"], e["to_state"]) for e in ev] == [("enabled", "disabled"), ("disabled", "enabled"), ("enabled", "disabled"),
                                                              ("disabled", "enabled"), ("enabled", "disabled"), ("disabled", "enabled")]


def test_registry_and_selection_honor_switch_and_survive_new_instance(tmp_path):
    cfg = _cfg(tmp_path)
    assert not Registry(cfg).endpoints["local/voltron-1.3-armc-q4"].blocked
    routes.set_enabled(cfg.routes_dir, "voltron-local", False, actor="t", reason="drill")
    for _ in range(2):  # a brand-new Registry (what a restarted process builds) sees the same state
        reg = Registry(cfg)
        assert reg.endpoints["local/voltron-1.3-armc-q4"].blocked
        assert any("voltron-local disabled" in n for n in reg.notes)
    route = sec.parse_model("vllm-sr/local")
    cls = sec.classify("T3", "private text", None, route.floor)
    live = tk.load_live(cfg, 0.0)
    cands, refused = tk.select_candidates(route, cls, False, Registry(cfg), live, cfg)
    assert cands == [] and refused  # private work abstains; it is not rerouted to any other endpoint
    routes.set_enabled(cfg.routes_dir, "voltron-local", True, actor="t", reason="done")
    cands, _ = tk.select_candidates(route, cls, False, Registry(cfg), live, cfg)
    assert [e.id for e in cands] == ["local/voltron-1.3-armc-q4"]


def test_cli_roundtrip(tmp_path, capsys):
    d = str(tmp_path / "r")
    assert cli.main(["route", "disable", "zaya", "--reason", "held", "--dir", d]) == 0
    assert cli.main(["route", "list", "--dir", d]) == 0
    out = capsys.readouterr().out
    assert '"id": "zaya"' in out and '"enabled": false' in out
    assert cli.main(["route", "rollback", "zaya", "--dir", d]) == 0
    assert cli.main(["route", "rollback", "zaya", "--dir", d]) == 1
