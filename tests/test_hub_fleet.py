"""Story 7.6: the fleet and config acts, over a real store and a config file under tmp_path.

The tool-side replies stay pinned where they were (tests/test_sampling.py,
tests/test_api_key.py, tests/router/test_exposed.py, tests/test_effort.py): this file pins
what only the ACTS show — what ``Hub.fleet_view`` leaves out and the front adds back, the
lock's serialization and its failure paths, and ``hub.complete`` called as the hub's own act.
Every act runs through the ``data_only`` check on purpose (tests/conftest.py), and the marker
itself is pinned by introspection in tests/test_hub_boundary.py."""

import asyncio
import fcntl
import json
import os
import sqlite3
import threading
import types
from pathlib import Path

import httpx
import pytest
import yaml

from localagents import jobs, registry, server
from localagents.hub import calibration, calibration_state, core, fleet
from localagents.registry import Registry, local_path
from localagents.hub import boot
from test_hub_calibration import LABELS, _open, _row

KEY = "sk-fleet-secret-1"


def _config(text):
    cfg = Path(os.environ["LOCALAGENTS_CONFIG"])
    cfg.write_text(text)
    return cfg


def _fake_probe(monkeypatch, served):
    async def probe(self, ep):
        return {"up": True, "models": served.get(ep.name, [])}

    monkeypatch.setattr(Registry, "probe", probe)


@pytest.fixture
def fleet_store():
    store = jobs.JobStore()
    yield store
    store.close()


# ---------------------------------------------------------------- fleet_view


def test_fleet_view_leaves_out_the_fronts_keys_and_list_models_adds_them_in_todays_order(monkeypatch, fleet_store):
    """The act returns config, default_model, endpoints — the listing without the two keys
    that are the front's own. The front's reply keeps today's exact key order: config,
    server_cwd, default_model, endpoints, guidance."""
    cfg = _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m1"]})
    hub = core.Hub(lambda: fleet_store, lambda: Registry.load())

    view = asyncio.run(hub.fleet_view())
    assert "server_cwd" not in view and "guidance" not in view
    assert view["config"] == str(cfg) and view["default_model"] is None
    assert view["endpoints"]["ai1"]["up"] is True
    assert view["endpoints"]["ai1"]["base_url"] == "http://ai1:8080"

    monkeypatch.setattr(boot, "store", fleet_store)
    out = asyncio.run(server.list_models())
    assert list(out) == ["config", "server_cwd", "default_model", "endpoints", "guidance"]
    assert out["server_cwd"] == os.getcwd() and out["guidance"] == server.GUIDANCE
    assert out["endpoints"] == view["endpoints"]  # the act's view, unaltered, is the reply's


def test_a_failing_store_read_is_named_and_the_listing_stands(monkeypatch):
    """router 14a's guard, pinned at the act that now holds it: a database failure leaves
    the queue and scorecard facts out and names itself as ``facts_error``; the probed
    listing is whole. Through the front the key arrives last, as it did before this moved."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m1"]})

    class BrokenStore:  # the store itself, not a row: every read over it fails
        @property
        def conn(self):
            raise sqlite3.OperationalError("no such table: queue_entries")

    view = asyncio.run(core.Hub(lambda: BrokenStore(), lambda: Registry.load()).fleet_view())
    assert "OperationalError: no such table: queue_entries" in view["facts_error"]
    assert view["endpoints"]["ai1"]["up"] is True and "sessions" not in view["endpoints"]["ai1"]

    monkeypatch.setattr(boot, "store", BrokenStore())
    out = asyncio.run(server.list_models())
    assert list(out)[-1] == "facts_error" and out["guidance"] == server.GUIDANCE


def _calibrate(store, name, served):
    """A completed core run of the pair, through the calibration acts' own bodies; its finish."""
    row = _row(store.conn, name=name, served=served)
    run_id = _open(core.Hub(lambda: store), row, endpoint_name=name, served_id=served)["run_id"]
    calibration.close_run(store, run_id, {"status": "complete", "set_version": "2026.11", "labels": LABELS})
    return store.conn.execute("SELECT finished FROM calibration_runs WHERE id = ?", (run_id,)).fetchone()[0]


def test_fleet_view_carries_each_served_models_calibration(monkeypatch, fleet_store):
    """Per real endpoint that is up, served id: {state, at}; two models on one endpoint each keep
    their own; a down endpoint and a router entry have none."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n  ai2:\n    base_url: http://ai2:8080\n"
            "  auto:\n    backend: router\n    decision_url: http://d3:8766\n")
    at = _calibrate(fleet_store, "ai1", "m1")
    _calibrate(fleet_store, "ai2", "m3")

    async def probe(self, ep):
        if ep.name == "ai2":
            return {"up": False, "models": [], "error": "gone"}
        return {"up": True, "models": ["auto"] if ep.is_router else ["m1", "m2"]}

    monkeypatch.setattr(Registry, "probe", probe)
    monkeypatch.setattr(fleet, "load_set", lambda: types.SimpleNamespace(version="2026.11"))
    endpoints = asyncio.run(core.Hub(lambda: fleet_store, lambda: Registry.load()).fleet_view())["endpoints"]
    assert endpoints["ai1"]["calibration"] == {"m1": {"state": "calibrated", "at": at},
                                               "m2": {"state": "none", "at": None}}
    assert "calibration" not in endpoints["ai2"] and "calibration" not in endpoints["auto"]
    assert endpoints["auto"]["calibrated_rows"][0] == {"endpoint": "ai1", "served_id": "m1"}


def test_the_installed_set_reaches_the_state_and_an_unreadable_one_says_nothing(monkeypatch, fleet_store):
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n"
            "  auto:\n    backend: router\n    decision_url: http://d3:8766\n")
    _calibrate(fleet_store, "ai1", "m1")
    _fake_probe(monkeypatch, {"ai1": ["m1"], "auto": ["auto"]})
    hub = core.Hub(lambda: fleet_store, lambda: Registry.load())
    monkeypatch.setattr(fleet, "load_set", lambda: types.SimpleNamespace(version="2027.1"))
    endpoints = asyncio.run(hub.fleet_view())["endpoints"]
    assert endpoints["ai1"]["calibration"]["m1"]["state"] == "needs_recalibration"
    assert endpoints["auto"]["notices"] == [
        {"endpoint": "ai1", "served_id": "m1", "notices": ["needs recalibration"]}]

    def broken():
        raise ValueError("bad manifest")

    monkeypatch.setattr(fleet, "load_set", broken)
    view = asyncio.run(hub.fleet_view())
    assert view["endpoints"]["ai1"]["calibration"]["m1"]["state"] == "calibrated"
    assert view["endpoints"]["auto"]["probe_set_error"] == "ValueError: bad manifest"
    assert "facts_error" not in view


def test_a_failing_store_leaves_calibration_out_and_names_it(monkeypatch, fleet_store):
    """The state's own read failing takes the guard's one exit: the key is absent, not "none",
    and so are the facts read before it."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m1"]})

    def locked(conn, installed, now):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(calibration_state, "states", locked)
    view = asyncio.run(core.Hub(lambda: fleet_store, lambda: Registry.load()).fleet_view())
    assert view["facts_error"] == "OperationalError: database is locked"
    ai1 = view["endpoints"]["ai1"]
    assert ai1["up"] is True and not {"calibration", "record", "sessions"} & set(ai1)
    assert "calibration" not in fleet.brief(view)["models"][0]


def test_brief_passes_calibration_through(monkeypatch, fleet_store):
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    at = _calibrate(fleet_store, "ai1", "m1")
    _fake_probe(monkeypatch, {"ai1": ["m1", "m2"]})
    monkeypatch.setattr(fleet, "load_set", lambda: types.SimpleNamespace(version="2026.11"))
    monkeypatch.setattr(boot, "store", fleet_store)
    models = asyncio.run(server.list_models(brief=True))["models"]
    assert [(m["model"], m["calibration"]) for m in models] == [
        ("m1", {"state": "calibrated", "at": at}), ("m2", {"state": "none", "at": None})]


# ---------------------------------------------------------------- update_local: the lock


def test_update_local_serializes_two_threads(tmp_path, monkeypatch):
    """Two threads, each adding a different endpoint through ``update_local``, the first
    one's ``mutate`` held on a ``threading.Event`` until the second has started (the spy on
    ``fcntl.flock`` says when the second has attempted the lock, so the interleaving is the
    race's own, not a guess): both endpoints are in the file afterwards.

    The same test's RED form, run 2026-12-27 against a mutate-outside-the-lock version
    (``Registry.load`` moved out of the ``flock`` — today's shape, the file copied to t/,
    edited, run, copied back): FAILED — the sidecar held only ``b``, the second thread's
    endpoint. ``b``'s load had read the file while ``a`` sat inside the lock but before its
    save, ``b`` then edited that stale copy and its save dropped ``a`` — exactly the lost
    update the lock exists to prevent."""
    cfg = _config("endpoints:\n  base:\n    base_url: http://base:8080\n")
    started_a, attempted_b, release_a = threading.Event(), threading.Event(), threading.Event()

    def mut_a(local):
        started_a.set()  # inside the lock now: hold it until B has attempted it
        assert release_a.wait(5), "the first mutate was never released"
        local.setdefault("endpoints", {})["a"] = {"base_url": "http://a:8080"}

    def mut_b(local):
        local.setdefault("endpoints", {})["b"] = {"base_url": "http://b:8080"}

    real_flock = fcntl.flock
    locks = []

    def spy_flock(fd, how, *args):
        if how == fcntl.LOCK_EX:
            locks.append(fd)
            if len(locks) == 2:  # A holds it (1); this attempt (2) is B's, from the other thread
                attempted_b.set()
        return real_flock(fd, how, *args)

    monkeypatch.setattr(registry.fcntl, "flock", spy_flock)
    ta = threading.Thread(target=registry.update_local, args=(cfg, mut_a))
    tb = threading.Thread(target=registry.update_local, args=(cfg, mut_b))
    ta.start()
    assert started_a.wait(5), "the first update_local never reached its mutate"
    tb.start()
    assert attempted_b.wait(5), "the second update_local never attempted the lock"
    release_a.set()
    ta.join(5)
    tb.join(5)
    assert not ta.is_alive() and not tb.is_alive()

    side = yaml.safe_load(local_path(cfg).read_text())
    # the sidecar holds only what the acts wrote (the hand-written file's `base` stays in it)
    assert set(side["endpoints"]) == {"a", "b"}  # neither thread's write was lost


def test_a_save_that_fails_midway_leaves_the_old_bytes_and_frees_the_lock(monkeypatch):
    """``os.replace`` raising inside ``save``: the sidecar keeps its old bytes unchanged
    (the atomic replace never happened), the temp is gone, and the lock is released — a
    second ``update_local`` afterwards succeeds through the same lock file."""
    def add_ep(name):
        def mut(local):
            local.setdefault("endpoints", {})[name] = {"base_url": f"http://{name}:8080"}
        return mut

    cfg = _config("endpoints:\n  base:\n    base_url: http://base:8080\n")
    registry.update_local(cfg, add_ep("a"))
    before = local_path(cfg).read_bytes()

    def boom(src, dst):
        raise OSError("replace refused")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="replace refused"):
        registry.update_local(cfg, add_ep("b"))
    assert local_path(cfg).read_bytes() == before  # not a half-written file, not a truncated one
    leftovers = [p for p in local_path(cfg).parent.iterdir()
                 if p.name.startswith(f".{local_path(cfg).name}.") and p.name.endswith(".tmp")]
    assert leftovers == []  # the failed attempt cleaned its temp up

    monkeypatch.undo()  # os.replace back; the lock — released by the finally — is what this proves
    registry.update_local(cfg, add_ep("c"))
    side = yaml.safe_load(local_path(cfg).read_text())
    assert set(side["endpoints"]) == {"a", "c"}  # a's write of before the failure still stands


# ---------------------------------------------------------------- set_sampling, through the act


def test_set_sampling_through_the_act_removing_the_last_entry_removes_the_block(monkeypatch, fleet_store):
    """Today's behaviour — the sidecar never keeps an empty ``sampling:`` block — pinned on
    the act itself: set, then remove with ``sampling=None``, and the ``sampling`` key is
    gone from the file whole (the other entries' block would stay; here it was the last)."""
    cfg = _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m1"]})
    hub = core.Hub(lambda: fleet_store, lambda: Registry.load())

    asyncio.run(hub.set_sampling("ai1", "m", {"temperature": 0.6}))
    assert yaml.safe_load(local_path(cfg).read_text())["sampling"] == {"ai1": {"m": {"temperature": 0.6}}}

    out = asyncio.run(hub.set_sampling("ai1", "m", None))
    assert out["ok"] is True and out["entry"] is None
    side = yaml.safe_load(local_path(cfg).read_text())
    assert "sampling" not in side  # the block went with its last entry, not an empty shell left


# ---------------------------------------------------------------- complete, as the hub's act


class _Recorder:
    """Patch httpx.AsyncClient.send: record every outgoing request, answer with one body."""

    def __init__(self, monkeypatch, body=None):
        self.requests = []

        async def send(client, request, **kw):
            self.requests.append(request)
            return httpx.Response(200, json=body or {"content": [{"type": "text", "text": "hi"}],
                                                     "stop_reason": "end_turn", "usage": {}},
                                  request=request)

        monkeypatch.setattr(httpx.AsyncClient, "send", send)


def _one_endpoint_config():
    return _config(f"endpoints:\n  ai1:\n    base_url: http://ai1:8080\n    api_key: {KEY}\n")


def test_hub_complete_directly_carries_the_key_and_the_body(fleet_store, monkeypatch):
    """The act called as the hub's own, no front: the fake transport receives the POST at
    the endpoint's /v1/messages with the endpoint's key in both header forms (the key and
    the URL now leave server.py only inside the hub side) and a body carrying the request's
    prompt, cap and system; the reply is today's shape."""
    _one_endpoint_config()
    _fake_probe(monkeypatch, {"ai1": ["m1"]})
    rec = _Recorder(monkeypatch)
    hub = core.Hub(lambda: fleet_store, lambda: Registry.load())

    out = asyncio.run(hub.complete({"prompt": "hi", "model": None, "endpoint": "ai1",
                                    "system": "be brief", "max_tokens": 64, "effort": None,
                                    "sampling": None}))
    assert out["text"] == "hi" and out["model"] == "m1" and out["endpoint"] == "ai1"
    assert out["stop_reason"] == "end_turn"
    req = rec.requests[-1]
    assert req.url.path == "/v1/messages"
    assert req.headers["x-api-key"] == KEY and req.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(req.content)
    assert body["model"] == "m1" and body["max_tokens"] == 64 and body["system"] == "be brief"
    assert body["messages"] == [{"role": "user", "content": "hi"}]


def test_hub_complete_answers_a_model_unavailable_with_its_dict(fleet_store, monkeypatch):
    """Resolve raises ``ModelUnavailable`` inside the act now: the answer stays the
    exception's own ``to_dict()`` — error, message, and the info it carries — with no
    request sent."""
    _one_endpoint_config()
    _fake_probe(monkeypatch, {"ai1": ["m1"]})
    rec = _Recorder(monkeypatch)
    hub = core.Hub(lambda: fleet_store, lambda: Registry.load())

    out = asyncio.run(hub.complete({"prompt": "hi", "model": None, "endpoint": "nowhere",
                                    "system": None, "max_tokens": 64, "effort": None,
                                    "sampling": None}))
    assert out["error"] == "model_unavailable" and "nowhere" in out["message"]
    assert out["known_endpoints"] == ["ai1"]
    assert rec.requests == []


# ---------------------------------------------------------------- the atomic save keeps what the file was
# (review of 7.6, probe 2 e and f: the temp file's mode and name replaced the sidecar's own)


def test_a_save_keeps_the_mode_of_an_existing_sidecar_and_a_new_one_follows_the_umask(tmp_path):
    cfg = tmp_path / "models.yaml"
    cfg.write_text("endpoints: {}\n")
    lp = local_path(cfg)
    old = os.umask(0o022)
    try:
        registry.update_local(cfg, lambda local: local.setdefault("endpoints", {}).update(a={"base_url": "http://a:1"}))
        assert oct(lp.stat().st_mode & 0o7777) == "0o644"  # a new file: what write_text made
        os.chmod(lp, 0o640)
        registry.update_local(cfg, lambda local: local["endpoints"].update(b={"base_url": "http://b:1"}))
        assert oct(lp.stat().st_mode & 0o7777) == "0o640"  # an existing file: its own mode
    finally:
        os.umask(old)
    assert set(yaml.safe_load(lp.read_text())["endpoints"]) == {"a", "b"}


def test_a_save_writes_through_a_symlinked_sidecar(tmp_path):
    cfg = tmp_path / "cfg" / "models.yaml"
    cfg.parent.mkdir()
    cfg.write_text("endpoints: {}\n")
    target = tmp_path / "elsewhere" / "shared.yaml"
    target.parent.mkdir()
    target.write_text("endpoints:\n  kept:\n    base_url: http://kept:1\n")
    lp = local_path(cfg)
    lp.symlink_to(target)
    registry.update_local(cfg, lambda local: local["endpoints"].update(linked={"base_url": "http://l:1"}))
    assert lp.is_symlink()
    assert set(yaml.safe_load(target.read_text())["endpoints"]) == {"kept", "linked"}
    assert [p.name for p in target.parent.iterdir()] == ["shared.yaml"]  # no temp left beside the target
