"""R2: look before you dispatch — the short listing, the remembered look and the gate.

The short listing is derived from ``fleet_view``'s dict, never read a second time from the store
or the endpoints; the look's state and its check are hub side (``hub/look.py``), and the front
passes plain data."""

import asyncio
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from localagents import db, jobs, launch, server
from localagents.hub import boot, core, fleet, look
from localagents.hub import submit as hub_submit
from localagents.registry import Defaults, Registry
from localagents.router import definitions

NOW = time.time()
WINDOW = 86400


def _config(text):
    cfg = Path(os.environ["LOCALAGENTS_CONFIG"])
    cfg.write_text(text)
    return cfg


def _fake_probe(monkeypatch, served):
    async def probe(self, ep):
        return {"up": True, "models": served.get(ep.name, [])}

    monkeypatch.setattr(Registry, "probe", probe)


def _ids(conn, name="e0", served_id="m"):
    eid = db.lookup_id(conn, "endpoints", name=name, base_url=f"http://{name}",
                       backend="vllm", host="h")
    mid = db.lookup_id(conn, "models", served_id=served_id)
    return eid, mid


def _job(conn, jid, eid, mid, *, status="succeeded", created_at=NOW - 200.0,
         started_at=NOW - 100.0, finished_at=NOW - 40.0, result="ok"):
    conn.execute(
        "INSERT INTO jobs (id, endpoint_id, model_id, status, created_at, started_at, finished_at,"
        " updated, compactions, result) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (jid, eid, mid, status, created_at, started_at, finished_at, finished_at or created_at,
         0, result))


@pytest.fixture
def store():
    s = jobs.JobStore()
    yield s
    s.close()


# ---------------------------------------------------------------- step 1: the short listing


def test_brief_lists_served_ids_of_up_endpoints_in_config_order(monkeypatch, store):
    """Two endpoints, one serving two ids: one short entry per served id in config order, each
    with that id's window, free slots, queue count and recent record; `down` is empty."""
    _config("endpoints:\n  first:\n    base_url: http://first:8080\n"
            "  second:\n    base_url: http://second:8080\n")
    probes = {
        "first": {"up": True, "models": ["m0", "m1"],
                  "context": {"m0": 131072, "m1": 65536},
                  "slots": {"total": 4, "busy": 1}},
        "second": {"up": True, "models": ["m2"], "context": {"m2": 262144},
                   "slots": {"total": 1, "busy": 0}},
    }

    async def probe(self, ep):
        return probes[ep.name]

    monkeypatch.setattr(Registry, "probe", probe)
    eid, mid = _ids(store.conn, "first", "m0")
    _job(store.conn, "j1", eid, mid)
    hub = core.Hub(lambda: store, lambda: Registry.load())

    got = fleet.brief(asyncio.run(hub.fleet_view()))
    assert got["down"] == [] and "facts_error" not in got
    assert [(e["endpoint"], e["model"]) for e in got["models"]] == [
        ("first", "m0"), ("first", "m1"), ("second", "m2")]
    assert got["models"][0] == {"endpoint": "first", "model": "m0", "context": 131072,
                                "free": 3, "queued": 0,
                                "record": {"jobs": 1, "succeeded": 1, "median_minutes": 1,
                                           "last_days": 0.0},
                                "calibration": {"state": "none", "at": None}}
    assert got["models"][1] == {"endpoint": "first", "model": "m1", "context": 65536,
                                "free": 3, "queued": 0, "record": {"jobs": 0},
                                "calibration": {"state": "none", "at": None}}
    assert got["models"][2] == {"endpoint": "second", "model": "m2", "context": 262144,
                                "free": 1, "queued": 0, "record": {"jobs": 0},
                                "calibration": {"state": "none", "at": None}}


def test_brief_free_is_clamped_at_zero_when_foreign_exceeds_capacity(monkeypatch, store):
    """Foreign sessions beyond the endpoint's capacity cannot make `free` negative: it reads 0."""
    _config("endpoints:\n  busy:\n    base_url: http://busy:8080\n")

    async def probe(self, ep):
        return {"up": True, "models": ["m"], "slots": {"total": 2, "busy": 5}}

    monkeypatch.setattr(Registry, "probe", probe)
    hub = core.Hub(lambda: store, lambda: Registry.load())

    view = asyncio.run(hub.fleet_view())
    assert view["endpoints"]["busy"]["sessions"] == {"capacity": 2, "ours": 0, "foreign": 5}
    got = fleet.brief(view)
    assert got["models"][0]["free"] == 0


def test_brief_puts_down_endpoints_in_down_and_leaves_routers_out(monkeypatch, store):
    """A down real endpoint appears in `down`, a router entry in neither list, in config order."""
    _config("endpoints:\n  first:\n    base_url: http://first:8080\n"
            "  down:\n    base_url: http://down:8080\n"
            "  auto:\n    backend: router\n    decision_url: http://auto:8765\n")
    probes = {
        "first": {"up": True, "models": ["m"]},
        "down": {"up": False, "models": ["old"]},
        "auto": {"up": True, "models": ["auto"], "router": True},
    }

    async def probe(self, ep):
        return probes[ep.name]

    monkeypatch.setattr(Registry, "probe", probe)
    hub = core.Hub(lambda: store, lambda: Registry.load())

    got = fleet.brief(asyncio.run(hub.fleet_view()))
    assert got["down"] == ["down"]
    assert [(e["endpoint"], e["model"]) for e in got["models"]] == [("first", "m")]
    assert got["models"][0]["record"] == {"jobs": 0}


def test_brief_carries_facts_error_and_leaves_record_and_sessions_out(monkeypatch):
    """A store failure adds `facts_error` to the short form and leaves `record`, `sessions` and
    `queued` out (null), while the probed models still appear."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m1"]})

    class BrokenStore:
        @property
        def conn(self):
            raise sqlite3.OperationalError("no such table: jobs")

    view = asyncio.run(core.Hub(lambda: BrokenStore(), lambda: Registry.load()).fleet_view())
    got = fleet.brief(view)
    assert "OperationalError: no such table: jobs" in got["facts_error"]
    assert got["down"] == []
    assert got["models"] == [{"endpoint": "ai1", "model": "m1", "context": None,
                              "free": None, "queued": None}]
    assert all("record" not in e for e in got["models"])


def test_fleet_brief_derives_from_one_view_and_one_probe_round(monkeypatch, store):
    """One full view per `fleet_brief` call: the short form is derived from that dict, with one
    probe round and no second read of the store or the endpoints."""
    _config("endpoints:\n  first:\n    base_url: http://first:8080\n"
            "  second:\n    base_url: http://second:8080\n")
    _fake_probe(monkeypatch, {"first": ["m"], "second": ["m"]})
    calls = []
    original_probe = Registry.probe

    async def counting_probe(self, ep):
        calls.append(ep.name)
        return await original_probe(self, ep)

    monkeypatch.setattr(Registry, "probe", counting_probe)
    hub = core.Hub(lambda: store, lambda: Registry.load())

    got = asyncio.run(hub.fleet_brief())
    assert calls == ["first", "second"]
    assert got == {"models": [{"endpoint": "first", "model": "m", "context": None,
                               "free": 1, "queued": 0, "record": {"jobs": 0},
                               "calibration": {"state": "none", "at": None}},
                              {"endpoint": "second", "model": "m", "context": None,
                               "free": 1, "queued": 0, "record": {"jobs": 0},
                               "calibration": {"state": "none", "at": None}}],
                   "down": [], "valid_s": look.LOOK_VALID_S}

    # prove the derivation reads the view's dict and nothing else: one canned full view, one call
    canned = {"config": "canned", "default_model": None,
              "endpoints": {"a": {"up": True, "models": ["x"],
                                  "context": {"x": 4096},
                                  "sessions": {"capacity": 3, "ours": 1, "foreign": 1},
                                  "queue": {"count": 2},
                                  "record": {"x": {"jobs": 7}}},
                            "b": {"up": False, "models": ["y"]},
                            "r": {"up": True, "models": ["r"], "router": True}},
              "facts_error": "the store said no"}
    calls.clear()
    monkeypatch.setattr(fleet, "fleet_view", lambda *_a: asyncio.sleep(0, result=canned))
    derived = asyncio.run(hub.fleet_brief())
    assert calls == []
    assert derived == {**fleet.brief(canned), "valid_s": look.LOOK_VALID_S}
    assert derived["models"] == [{"endpoint": "a", "model": "x", "context": 4096,
                                  "free": 1, "queued": 2, "record": {"jobs": 7}}]
    assert derived["down"] == ["b"] and derived["facts_error"] == "the store said no"


def test_list_models_without_brief_keeps_its_exact_reply(monkeypatch, store):
    """`list_models()` with no argument answers exactly the keys it answered before, in the same
    order; `list_models(brief=True)` adds `valid_s` to the short form."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m"]})
    monkeypatch.setattr(boot, "store", store)

    out = asyncio.run(server.list_models())
    assert list(out) == ["config", "server_cwd", "default_model", "endpoints", "guidance"]
    assert out["config"] == str(Path(os.environ["LOCALAGENTS_CONFIG"]))
    assert out["server_cwd"] == os.getcwd()
    assert "record" in out["endpoints"]["ai1"]
    assert "facts_error" not in out

    short = asyncio.run(server.list_models(brief=True))
    assert list(short) == ["models", "down", "valid_s"]
    assert short["valid_s"] == look.LOOK_VALID_S


# ---------------------------------------------------------------- step 2: the remembered look


def test_covers_requires_a_valid_look_a_fresh_clock_and_the_pair():
    """No look, a wrong pair, a bad clock or a malformed look never cover; exactly the validity
    window covers, a hair over does not, and a backwards clock does not."""
    at = 1000.0
    seen = [["first", "m0"], ["second", "m1"]]
    valid = look.Look(at=at, seen=seen)
    assert look.covers(valid, "first", "m0", at) is True
    assert look.covers(valid, "second", "m1", at + look.LOOK_VALID_S) is True
    assert look.covers(valid, "first", "m0", at + look.LOOK_VALID_S + 0.001) is False
    assert look.covers(valid, "first", "m0", at - 1) is False
    assert look.covers(valid, "second", "m0", at) is False
    assert look.covers(None, "first", "m0", at) is False
    for bad in ({}, {"at": at, "seen": seen}, look.Look(at="1000", seen=seen),
                look.Look(at=float("nan"), seen=seen), look.Look(at=at, seen=None),
                look.Look(at=at, seen=[["only-one"]])):
        assert look.covers(bad, "first", "m0", at) is False, bad


def test_seen_in_agrees_with_the_short_listings_models():
    """One walk owns what is real and up: `seen_in` returns exactly the endpoint x model pairs
    that `brief` lists, skipping the down and router entries."""
    view = {"endpoints": {"first": {"up": True, "models": ["m0", "m1"]},
                          "down": {"up": False, "models": ["old"]},
                          "second": {"up": True, "models": ["m2"]},
                          "auto": {"up": True, "models": ["auto"], "router": True}}}
    pairs = [[e["endpoint"], e["model"]] for e in fleet.brief(view)["models"]]
    assert look.seen_in(view) == pairs == [["first", "m0"], ["first", "m1"], ["second", "m2"]]


def test_either_act_records_the_look_and_a_second_look_replaces_it(monkeypatch, store):
    """`fleet_view` and `fleet_brief` both record the pairs their probe showed; a later look
    replaces the earlier one, so a model the second look did not show is no longer covered."""
    _config("endpoints:\n  first:\n    base_url: http://first:8080\n")
    served = {"first": ["m0"]}
    _fake_probe(monkeypatch, served)
    hub = core.Hub(lambda: store, lambda: Registry.load())
    assert hub._look is None

    asyncio.run(hub.fleet_view())
    assert hub._look is not None
    now = time.time()
    assert look.covers(hub._look, "first", "m0", now) is True
    assert look.covers(hub._look, "first", "m1", now) is False

    served["first"] = ["m1"]
    asyncio.run(hub.fleet_brief())
    now = time.time()
    assert look.covers(hub._look, "first", "m1", now) is True
    assert look.covers(hub._look, "first", "m0", now) is False


def test_a_failing_view_keeps_the_earlier_look_and_facts_error_still_records(monkeypatch, store):
    """A view that raises leaves the earlier look alone; a view with `facts_error` still records
    because the endpoints were probed, which is what the look is about."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m"]})
    hub = core.Hub(lambda: store, lambda: Registry.load())
    asyncio.run(hub.fleet_view())
    earlier = hub._look

    real_view = fleet.fleet_view

    def boom(*_a):
        raise RuntimeError("probe failed")

    monkeypatch.setattr(fleet, "fleet_view", boom)
    with pytest.raises(RuntimeError, match="probe failed"):
        asyncio.run(hub.fleet_view())
    assert hub._look is earlier
    with pytest.raises(RuntimeError, match="probe failed"):
        asyncio.run(hub.fleet_brief())
    assert hub._look is earlier

    class BrokenStore:
        @property
        def conn(self):
            raise sqlite3.OperationalError("no such table: jobs")

    monkeypatch.setattr(fleet, "fleet_view", real_view)
    broken = core.Hub(lambda: BrokenStore(), lambda: Registry.load())
    out = asyncio.run(broken.fleet_view())
    assert "facts_error" in out
    assert look.covers(broken._look, "ai1", "m", time.time()) is True


# ---------------------------------------------------------------- step 3: the gate


def _gate(monkeypatch, config="endpoints:\n  first:\n    base_url: http://first:8080\n"):
    """The real `server.run_agent` over a config under tmp_path and a faked probe, with the gate
    on (the autouse fixture turns it off for the rest of the suite). No relay and no session run."""
    monkeypatch.delenv("LOCALAGENTS_REQUIRE_LOOK", raising=False)
    _config(config)
    served = {"first": ["m0"]}
    probes = []

    async def probe(self, ep):
        probes.append(ep.name)
        return {"up": True, "models": served.get(ep.name, [])}

    async def no_start():
        return 0

    async def no_run(grant, acts):
        pass

    monkeypatch.setattr(Registry, "probe", probe)
    monkeypatch.setattr(boot.shim, "start", no_start)
    monkeypatch.setattr(launch, "run_job", no_run)
    monkeypatch.setattr(launch, "keep_alive", lambda: None)
    monkeypatch.setattr(server.hub, "_look", None)
    return SimpleNamespace(served=served, probes=probes)


def _counts():
    conn = boot.store.conn
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("jobs", "queue_entries", "router_tickets")}


def _settled_job(tmp_path, **kw):
    j = boot.store.new(task="earlier brief", model="m0", endpoint="first",
                       base_url="http://first:8080", backend="vllm", host="h",
                       cwd=str(tmp_path), run_cwd=str(tmp_path), isolation="none", **kw)
    j.status, j.session_id = "succeeded", "sess-1"
    j._done.set()
    j.changed()
    return j


def test_no_look_refuses_with_look_first_and_writes_nothing(monkeypatch):
    """With no look, run_agent refuses a named model and writes nothing: zero rows in jobs,
    queue_entries and router_tickets, and the message names the minutes from LOOK_VALID_S."""
    _gate(monkeypatch)
    out = asyncio.run(server.run_agent(task="do the work", model="m0"))
    assert out["error"] == "look_first"
    assert f"{look.LOOK_VALID_S // 60} minutes" in out["message"]
    assert out["guidance"]
    assert _counts() == {"jobs": 0, "queue_entries": 0, "router_tickets": 0}


@pytest.mark.parametrize("short", [False, True])
def test_listing_then_run_agent_is_not_refused(monkeypatch, short):
    """Either `list_models()` or `list_models(brief=True)` gives a look that covers the model the
    next run_agent names."""
    env = _gate(monkeypatch)
    listed = asyncio.run(server.list_models(brief=short))
    assert ("models" in listed) is short
    out = asyncio.run(server.run_agent(task="do the work", model="m0"))
    assert out.get("error") is None, out
    assert out["model"] == "m0" and out["endpoint"] == "first"
    assert _counts()["jobs"] == 1


def test_an_expired_look_is_refused_again(monkeypatch):
    """Moving the look's time back past LOOK_VALID_S (no sleep) refuses the same call again."""
    _gate(monkeypatch)
    asyncio.run(server.list_models(brief=True))
    server.hub._look.at = time.time() - look.LOOK_VALID_S - 1
    out = asyncio.run(server.run_agent(task="do the work", model="m0"))
    assert out["error"] == "look_first"
    assert _counts() == {"jobs": 0, "queue_entries": 0, "router_tickets": 0}

    asyncio.run(server.list_models(brief=True))
    assert asyncio.run(server.run_agent(task="do the work", model="m0")).get("error") is None


def test_a_model_that_came_up_after_the_look_is_refused_until_a_new_look(monkeypatch):
    """A look covers only the pairs it showed: a newly served id is refused until the fleet is
    listed again."""
    env = _gate(monkeypatch)
    asyncio.run(server.list_models(brief=True))
    env.served["first"] = ["m0", "m1"]
    out = asyncio.run(server.run_agent(task="do the work", model="m1"))
    assert out["error"] == "look_first"
    assert _counts()["jobs"] == 0
    # m0 was in the earlier look and still is
    assert asyncio.run(server.run_agent(task="do the work", model="m0")).get("error") is None

    asyncio.run(server.list_models(brief=True))
    assert asyncio.run(server.run_agent(task="do the work", model="m1")).get("error") is None


def test_exempt_resume_with_no_model(monkeypatch, tmp_path):
    """A resume that keeps its earlier model is exempt. (The gated resumes, and the pin this
    test held before the reviews' fold, that a resume naming its own model is gated, are in
    test_a_resume_is_exempt_exactly_when_it_runs_where_its_session_ran.)"""
    _gate(monkeypatch)
    earlier = _settled_job(tmp_path)

    out = asyncio.run(server.run_agent(task="continue", resume_job=earlier.id))
    assert out.get("error") is None, out
    assert _counts()["jobs"] == 2  # the earlier job plus the resumed one


def test_exempt_calibration_and_direct_start_job_without_look_required(monkeypatch):
    """Calibration jobs and direct launch.start_job calls do not set look_required, so the gate
    does not apply to them."""
    _gate(monkeypatch)
    job_id = asyncio.run(launch.start_job("calibrate", model="m0", calibration=True))
    assert boot.store.get(job_id).calibration == 1
    job_id = asyncio.run(launch.start_job("direct", model="m0"))
    assert boot.store.get(job_id).model == "m0"
    # a direct start_job WITH look_required is gated
    with pytest.raises(launch.JobRefused) as exc:
        asyncio.run(launch.start_job("direct", model="m0", look_required=True))
    assert exc.value.reply["error"] == "look_first"
    assert _counts()["jobs"] == 2


def test_exempt_routed_job(monkeypatch):
    """A routed job takes the routing branch, which never reaches the named-model gate: stub d3's
    route at the submit seam (a real d3 scorecard setup is out of scale here) and run_agent with
    the router's name and no look."""
    env = _gate(monkeypatch, config="endpoints:\n  first:\n    base_url: http://first:8080\n"
                "  auto:\n    backend: router\n    decision_url: http://auto:8765\n")
    res = SimpleNamespace(endpoint=Registry.load().endpoints["first"], served_model="m0",
                              context=None)
    facts = SimpleNamespace(capacity=None, pool_cap=None, pool_ids=[])
    ticket = {"defs_version": definitions.load(boot.store.conn).version, "scores": {}, "rows": []}
    routed = SimpleNamespace(resolution=res, facts=facts, ticket=ticket, routed_by="auto",
                             decision=None)

    async def fake_route(*_a, **_kw):
        return routed

    monkeypatch.setattr(hub_submit, "_route", fake_route)
    out = asyncio.run(server.run_agent(task="route this", model="auto"))
    assert out.get("error") is None, out
    assert out["routed_by"] == "auto"
    assert _counts()["router_tickets"] == 1


def test_gate_off_by_config_or_env_and_bad_config_value(monkeypatch, tmp_path, capsys):
    """`defaults: {require_look: false}` and LOCALAGENTS_REQUIRE_LOOK=0 each turn the gate off;
    a bad value is named on stderr and the True default is kept, like the other defaults."""
    _gate(monkeypatch, config="defaults:\n  require_look: false\n"
          "endpoints:\n  first:\n    base_url: http://first:8080\n")
    assert asyncio.run(server.run_agent(task="t", model="m0")).get("error") is None
    assert _counts()["jobs"] == 1

    _gate(monkeypatch)  # config default true, env override off
    monkeypatch.setenv("LOCALAGENTS_REQUIRE_LOOK", "0")
    assert asyncio.run(server.run_agent(task="t", model="m0")).get("error") is None
    assert _counts()["jobs"] == 2

    cfg = tmp_path / "bad.yaml"
    cfg.write_text("defaults: {require_look: 'false'}\nendpoints:\n  e: {base_url: http://e:8080}\n")
    assert Registry.load(cfg).defaults.require_look is True
    assert "defaults: require_look must be true or false" in capsys.readouterr().err


def test_a_submit_without_a_look_callable_fails_closed(monkeypatch):
    """Passed the same way shim_of is: a submit built without look_of sees no look and refuses
    rather than allowing the job when the gate applies."""
    _gate(monkeypatch)
    req = {"task": "t", "model": "m0", "look_required": True, "brief": {"text": "t"}}

    class Shim:
        port = 0

        async def start(self):
            return 0

    reply = asyncio.run(hub_submit.submit(boot.store, lambda: Registry.load(), lambda: Shim(), req))
    assert reply["error"] == "look_first"
    assert _counts() == {"jobs": 0, "queue_entries": 0, "router_tickets": 0}


# ---------------------------------------------------------------- the fold of the reviews

TWO = ("endpoints:\n  first:\n    base_url: http://first:8080\n"
       "  second:\n    base_url: http://second:8080\n"
       "  auto:\n    backend: router\n    decision_url: http://127.0.0.1:9\n")


def test_a_resume_is_exempt_exactly_when_it_runs_where_its_session_ran(monkeypatch, tmp_path):
    """Both reviews of R2: the exemption asked whether the call named a model, which is not the
    question. A resume that passes the router's name keeps its row (design §4) and was gated; a
    resume that passes only another endpoint moves the session to a row nobody looked at and
    was exempt. The rule: a resume is exempt when the endpoint and served id it resolves to are
    the ones its session ran on, and gated otherwise."""
    g = _gate(monkeypatch, TWO)
    g.served["second"] = ["m0"]
    earlier = _settled_job(tmp_path)

    out = asyncio.run(server.run_agent(task="continue", resume_job=earlier.id, model="auto"))
    assert out.get("error") is None, out          # the router's name: same row, no choice made
    assert _counts()["jobs"] == 2

    out = asyncio.run(server.run_agent(task="continue", resume_job=earlier.id, endpoint="second"))
    assert out.get("error") == "look_first", out  # another endpoint: a placement nobody saw
    assert _counts()["jobs"] == 2

    out = asyncio.run(server.run_agent(task="continue", resume_job=earlier.id, model="m0"))
    assert out.get("error") is None, out          # names the model it already ran on: same row


def test_the_public_texts_say_the_window_the_constant_holds():
    """Both reviews of R2: the instructions and the `model` argument spell the window as prose.
    They are held to the constant, so changing it without the texts fails here."""
    from localagents import clients

    minutes = f"{look.LOOK_VALID_S // 60} minutes"
    assert minutes in clients.INSTRUCTIONS
    assert minutes in clients.RUN_AGENT_ARGS["model"]
