"""Story 7.10e build 1: the five config-free calibration acts over a real store (spec point
19's 7.10e bullet).

Each act is called the way the runner will call it — ``await`` on the process hub's method,
request and reply as plain JSON data — and its rows are read back with SQL: the run row and
the fresh scorecard row an open writes, the result rows and their replace semantics, the
facts column, and close's terminal writes, pass and fresh speed factor. The store setup is
``tests/test_hub_boundary.py``'s and the row helper ``tests/router/test_calibrate.py``'s.
Behavioural equivalence for the runner as a whole is pinned there: after the loop rewire the
same rows land in the same order, and every ``tests/router/test_calibrate.py`` read-back
passes unchanged (its ``conn`` fixture and the hub's store open the one file)."""

import asyncio
import json

import pytest

from localagents import db, jobs
from localagents.hub import calibration, core
from localagents.registry import Defaults, Endpoint
from localagents.router import capacity, scorecard

PLAN_DOC = {"probes": ["alpha"], "skipped": []}


@pytest.fixture
def hub_store():
    """A real store on this test's redirected database (conftest), as tests/test_hub_boundary.py
    builds one; the acts work on it through a Hub the way the runner works on the process hub."""
    store = jobs.JobStore()
    yield store
    store.close()


def _row(conn, name="ep", served="served"):
    """The pair's scorecard row, the way tests/router/test_calibrate.py's helpers open one."""
    eid = db.lookup_id(conn, "endpoints", name=name, base_url=f"http://{name}:1/v1",
                       backend="llama.cpp", host="local")
    mid = db.lookup_id(conn, "models", served_id=served)
    return scorecard.get_or_create_row(conn, name, served, eid, mid)


def _open_request(row, **kw):
    req = {"endpoint_name": "ep", "served_id": "served",
           "endpoint_id": row.endpoint_id, "model_id": row.model_id,
           "reset": False, "tier": "core", "set_version": "2026.11",
           "plan_doc": PLAN_DOC, "estimate_s": 60.0, "row_id": row.id}
    req.update(kw)
    return req


def _open(hub, row, **kw):
    return asyncio.run(hub.calibration_open(_open_request(row, **kw)))


def test_open_writes_one_run_row_and_answers_its_id(hub_store):
    hub = core.Hub(lambda: hub_store)
    row = _row(hub_store.conn)
    out = _open(hub, row)
    assert out["resumed"] is False and out["row_id"] == row.id
    assert json.loads(json.dumps(out)) == out  # the act promises plain data
    rows = hub_store.conn.execute("SELECT * FROM calibration_runs").fetchall()
    assert len(rows) == 1  # open writes its one row, nothing else
    r = rows[0]
    assert r["id"] == out["run_id"] and r["row_id"] == row.id
    assert r["tier"] == "core" and r["set_version"] == "2026.11"
    assert r["status"] == "running" and r["estimate_s"] == 60.0
    assert json.loads(r["plan"]) == PLAN_DOC  # the same stored document the runner wrote today
    assert out["started"] == pytest.approx(r["started"])


def test_open_again_for_the_same_row_resumes_it(hub_store):
    hub = core.Hub(lambda: hub_store)
    row = _row(hub_store.conn)
    first = _open(hub, row)
    second = _open(hub, row)
    assert second["run_id"] == first["run_id"]  # the newest unfinished run, taken over
    assert second["resumed"] is True
    assert second["started"] == first["started"]  # the actual is the run's whole life
    assert hub_store.conn.execute("SELECT COUNT(*) FROM calibration_runs").fetchone()[0] == 1
    # a complete run is not resumed: the next open writes a new row
    hub_store.conn.execute("UPDATE calibration_runs SET status = 'complete'")
    third = _open(hub, row)
    assert third["run_id"] != first["run_id"] and third["resumed"] is False
    assert third["row_id"] == row.id


def test_open_with_reset_archives_the_live_row_and_opens_fresh(hub_store):
    hub = core.Hub(lambda: hub_store)
    old = _row(hub_store.conn)
    out = _open(hub, old, reset=True, row_id=None)
    archived = hub_store.conn.execute("SELECT archived, archive_reason FROM scorecard_rows"
                                      " WHERE id = ?", (old.id,)).fetchone()
    assert archived["archived"] is not None
    assert archived["archive_reason"] == "calibrate --reset"
    live = scorecard.rows(hub_store.conn)
    assert len(live) == 1 and live[0].id != old.id
    assert out["row_id"] == live[0].id  # the act answers the fresh row's id
    assert out["resumed"] is False
    r = hub_store.conn.execute("SELECT row_id FROM calibration_runs WHERE id = ?",
                               (out["run_id"],)).fetchone()
    assert r["row_id"] == live[0].id  # and the run opens on it
    assert json.loads(json.dumps(out)) == out


def test_result_then_state_answers_the_row(hub_store):
    hub = core.Hub(lambda: hub_store)
    row = _row(hub_store.conn)
    run_id = _open(hub, row)["run_id"]
    assert asyncio.run(hub.calibration_result(
        run_id, {"probe_id": "alpha", "job_id": None, "status": "pass",
                 "seconds": 12.5, "reason": None})) is None
    state = asyncio.run(hub.calibration_state(run_id))
    assert state == {"results": [{"probe_id": "alpha", "status": "pass", "seconds": 12.5}]}
    assert json.loads(json.dumps(state)) == state


def test_result_twice_for_one_probe_replaces(hub_store):
    hub = core.Hub(lambda: hub_store)
    row = _row(hub_store.conn)
    run_id = _open(hub, row)["run_id"]
    for status, seconds in (("pass", 12.5), ("unreliable", 9.0)):
        asyncio.run(hub.calibration_result(
            run_id, {"probe_id": "alpha", "job_id": None, "status": status,
                     "seconds": seconds, "reason": None if status == "pass" else "foreign load"}))
    state = asyncio.run(hub.calibration_state(run_id))
    assert state == {"results": [{"probe_id": "alpha", "status": "unreliable", "seconds": 9.0}]}
    assert hub_store.conn.execute(
        "SELECT COUNT(*) FROM calibration_results").fetchone()[0] == 1


def test_facts_lands_on_the_runs_row(hub_store):
    hub = core.Hub(lambda: hub_store)
    row = _row(hub_store.conn)
    run_id = _open(hub, row)["run_id"]
    facts = {"default_thinking": "on", "thinking_switch": "honoured", "effort": "inert"}
    assert asyncio.run(hub.calibration_facts(run_id, facts)) is None
    fresh = hub_store.conn.execute("SELECT facts FROM scorecard_rows WHERE id = ?",
                                   (row.id,)).fetchone()
    assert json.loads(fresh["facts"]) == facts


LABELS = {"alpha": {"labels": {"software_dev": 2, "complexity": 2}, "nominal_s": 60.0}}


def test_close_complete_runs_the_pass_and_answers_the_speed_factor(hub_store):
    hub = core.Hub(lambda: hub_store)
    row = _row(hub_store.conn)
    opened = _open(hub, row)
    asyncio.run(hub.calibration_result(
        opened["run_id"], {"probe_id": "alpha", "job_id": None, "status": "pass",
                           "seconds": 120.0, "reason": None}))
    out = asyncio.run(hub.calibration_close(
        opened["run_id"], {"status": "complete", "set_version": "2026.11", "labels": LABELS}))
    assert out == {"status": "complete", "speed_factor": pytest.approx(2.0)}  # 120 / 60
    assert json.loads(json.dumps(out)) == out
    r = hub_store.conn.execute("SELECT * FROM calibration_runs WHERE id = ?",
                               (opened["run_id"],)).fetchone()
    assert r["status"] == "complete"
    assert r["finished"] is not None  # stamped by the act from its one clock reading
    assert r["actual_s"] == pytest.approx(r["finished"] - r["started"])
    fresh = hub_store.conn.execute("SELECT set_version FROM scorecard_rows WHERE id = ?",
                                   (row.id,)).fetchone()
    assert fresh["set_version"] == "2026.11"
    assert hub_store.conn.execute("SELECT COUNT(*) FROM scorecard_passes WHERE row_id = ?",
                                  (row.id,)).fetchone()[0] == 1


def test_close_stopped_and_incomplete_run_no_pass(hub_store):
    hub = core.Hub(lambda: hub_store)
    row = _row(hub_store.conn)
    for tier, status in (("core", "stopped"), ("medium", "incomplete")):
        opened = _open(hub, row, tier=tier)
        out = asyncio.run(hub.calibration_close(
            opened["run_id"], {"status": status, "set_version": "2026.11", "labels": LABELS}))
        assert out == {"status": status, "speed_factor": None}
        assert json.loads(json.dumps(out)) == out
        r = hub_store.conn.execute("SELECT status FROM calibration_runs WHERE id = ?",
                                   (opened["run_id"],)).fetchone()
        assert r["status"] == status
    fresh = hub_store.conn.execute("SELECT set_version FROM scorecard_rows WHERE id = ?",
                                   (row.id,)).fetchone()
    assert fresh["set_version"] is None  # the version rides the pass, and no pass ran
    assert hub_store.conn.execute(
        "SELECT COUNT(*) FROM scorecard_passes").fetchone()[0] == 0


def test_an_unknown_run_id_is_nothings_update_and_select_never_a_refusal(hub_store):
    """What today's statements do with a run id that names no row — the UPDATE of nothing,
    the SELECT of nothing — is what the acts do; no refusal is added."""
    hub = core.Hub(lambda: hub_store)
    row = _row(hub_store.conn)
    assert asyncio.run(hub.calibration_state("nosuchrun")) == {"results": []}
    assert asyncio.run(hub.calibration_facts(
        "nosuchrun", {"default_thinking": "off", "thinking_switch": "inert",
                      "effort": "inert"})) is None
    out = asyncio.run(hub.calibration_close(
        "nosuchrun", {"status": "incomplete", "set_version": "2026.11", "labels": LABELS}))
    assert out == {"status": "incomplete", "speed_factor": None}
    fresh = hub_store.conn.execute("SELECT facts, set_version FROM scorecard_rows WHERE id = ?",
                                   (row.id,)).fetchone()
    assert fresh["facts"] is None and fresh["set_version"] is None
    assert hub_store.conn.execute(
        "SELECT COUNT(*) FROM calibration_runs").fetchone()[0] == 0


# --- story 7.10e build 2's two small acts -------------------------------------------------------


class _Reg:
    """The config's stand-in for the acts that read it: the endpoint by name and one canned
    probe (``Registry``'s own two the acts touch), with the real ``Defaults``."""

    def __init__(self, endpoints, probe):
        self.endpoints = endpoints
        self.defaults = Defaults()
        self._probe = probe

    async def probe(self, ep):
        return self._probe


def _endpoint(name="ep", **kw):
    return Endpoint(name=name, base_url=f"http://{name}:1/v1", backend="llama.cpp", host="local",
                    **kw)


def _counts(conn):
    """Row counts of every table: a refusal writes nothing (the brief's step 2 pin), and
    ``endpoint_busy`` is the named exception (it has written the scorecard row, as today)."""
    tables = sorted(r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"))
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


def test_endpoint_load_answers_the_fields_the_guard_reads(hub_store):
    """The foreign-load guard reads ``load`` and ``slots`` under the probe dict's own key
    names; the act answers them (and ``up``) for the one endpoint named — one probe, no
    fleet (design review E9)."""
    reg = _Reg({"ep": _endpoint()},
               {"up": True, "models": ["served"],
                "load": {"requests_running": 1},
                "slots": {"total": 2, "busy": 1, "free": 1}})
    hub = core.Hub(lambda: hub_store, lambda: reg)
    out = asyncio.run(hub.endpoint_load("ep"))
    assert out == {"up": True, "load": {"requests_running": 1},
                   "slots": {"total": 2, "busy": 1, "free": 1}, "router": False}
    assert json.loads(json.dumps(out)) == out  # the act promises plain data
    unknown = asyncio.run(hub.endpoint_load("nosuch"))
    assert unknown["error"] == "unknown_endpoint" and "nosuch" in unknown["message"]


def test_endpoint_load_a_config_that_cannot_be_read_answers_config_error(hub_store):
    def bad():
        raise ValueError("core.yaml: missing field 'version'")

    hub = core.Hub(lambda: hub_store, bad)
    out = asyncio.run(hub.endpoint_load("ep"))
    assert out == {"error": "config_error",
                   "message": "ValueError: core.yaml: missing field 'version'"}


def test_calibration_running_answers_the_rows_run_and_writes_nothing(hub_store):
    """``_open_run_of``'s SQL whole: the endpoint's running run's id, or None — a complete run
    is not an open one, and another endpoint's run is not this one's. The lock half stays with
    the caller; the act writes nothing."""
    hub = core.Hub(lambda: hub_store)
    row = _row(hub_store.conn)
    assert asyncio.run(hub.calibration_running("ep")) == {"run_id": None}
    hub_store.conn.execute(
        "INSERT INTO calibration_runs (id, row_id, tier, set_version, plan, started, status)"
        " VALUES ('run-1', ?, 'core', '2026.11', '{}', 1.0, 'running')", (row.id,))
    assert asyncio.run(hub.calibration_running("ep")) == {"run_id": "run-1"}
    assert asyncio.run(hub.calibration_running("other")) == {"run_id": None}
    hub_store.conn.execute("UPDATE calibration_runs SET status = 'complete'")
    assert asyncio.run(hub.calibration_running("ep")) == {"run_id": None}
    before = _counts(hub_store.conn)
    asyncio.run(hub.calibration_running("ep"))
    assert _counts(hub_store.conn) == before  # the act writes nothing


# --- calibration_plan (story 7.10e build 2) -------------------------------------------------------

PLAN_REQ = {"endpoint": "ep", "tier": "core", "reset": False, "set_version": "2026.11",
            "probes": [{"id": "alpha", "nominal_s": 60.0, "kind": "probe"}],
            "skipped": []}


def _plan_request(**kw):
    req = dict(PLAN_REQ)
    req.update(kw)
    return req


def _plan_hub(hub_store, probe=None, endpoints=None):
    """A Hub over the real store and a fake config: the plan act's reads."""
    reg = _Reg(endpoints if endpoints is not None else {"ep": _endpoint()},
               probe if probe is not None else {"up": True, "models": ["served"]})
    return core.Hub(lambda: hub_store, lambda: reg)


def _canned_completions(monkeypatch, answers=None):
    """The throughput probe's completions canned over the moved ``_completion`` (the four of
    tests/router/test_calibrate.py's ``_probe_answers``: the warm-up, the single at 1000 t/s,
    a pair at 800 — point 2 = 0.8, tps_single = 1000)."""
    answers = answers if answers is not None else [(32, 0.5), (2000, 2.0), (2000, 2.5), (2000, 2.5)]

    async def completion(ep_, served_id, max_tokens):
        return answers.pop(0)

    monkeypatch.setattr(calibration, "_completion", completion)


def _plan_refuses_writing_nothing(hub_store, request, reg):
    """A refusal with nothing written: the count of every table before and after."""
    hub = core.Hub(lambda: hub_store, lambda: reg)
    before = _counts(hub_store.conn)
    out = asyncio.run(hub.calibration_plan(request))
    after = _counts(hub_store.conn)
    assert out.get("error"), out
    assert after == before, {t: (before[t], after[t]) for t in before if before[t] != after[t]}
    return out


def test_plan_each_refusal_writes_nothing_and_answers_today_s_words(hub_store):
    """The refusals as replies ``{"error": <name>, "detail": <today's words after the name>}``
    (``config_error`` the tool's ``message`` wording), each with nothing written — the count of
    every table before and after."""
    reg = _Reg({"ep": _endpoint()}, {"up": True, "models": ["served"]})
    out = _plan_refuses_writing_nothing(hub_store, _plan_request(endpoint="nosuch"), reg)
    assert out == {"error": "unknown_endpoint", "detail": "no endpoint named 'nosuch'"}

    router_reg = _Reg({"auto": Endpoint(name="auto", base_url="", backend="router",
                                        decision_url="http://d3.test:1")},
                      {"up": True, "models": ["auto"]})
    out = _plan_refuses_writing_nothing(hub_store, _plan_request(endpoint="auto"), router_reg)
    assert out == {"error": "not_calibratable", "detail": "endpoint 'auto' is a router"}

    down = _Reg({"ep": _endpoint()}, {"up": False, "models": []})
    out = _plan_refuses_writing_nothing(hub_store, _plan_request(), down)
    assert out == {"error": "model_unavailable",
                   "detail": "endpoint 'ep' is down or serves nothing"}

    # no_probes at the point in the order where run refuses it today — before any write —
    # from the plan the request carries (final review M6), skips included in the detail
    out = _plan_refuses_writing_nothing(
        hub_store, _plan_request(probes=[], skipped=[["alpha", "missing tool: git"]]), reg)
    assert out == {"error": "no_probes",
                   "detail": "tier 'core' has nothing to run (alpha: missing tool: git)"}
    out = _plan_refuses_writing_nothing(hub_store, _plan_request(probes=[]), reg)
    assert out["detail"] == "tier 'core' has nothing to run"

    def bad():
        raise ValueError("core.yaml: missing field 'version'")

    hub = core.Hub(lambda: hub_store, bad)
    before = _counts(hub_store.conn)
    out = asyncio.run(hub.calibration_plan(_plan_request()))
    assert out == {"error": "config_error",
                   "message": "ValueError: core.yaml: missing field 'version'"}
    assert _counts(hub_store.conn) == before


def test_plan_endpoint_busy_is_the_exception_that_has_written_the_row(hub_store):
    """``endpoint_busy`` is the exception: today run writes the scorecard row before the
    throughput probe refuses busy, and the act keeps that order — the row is there, the run row
    is not, and the curve was never saved."""
    reg = _Reg({"ep": _endpoint()},
               {"up": True, "models": ["served"], "load": {"requests_running": 1}})
    hub = core.Hub(lambda: hub_store, lambda: reg)
    before = _counts(hub_store.conn)
    out = asyncio.run(hub.calibration_plan(_plan_request()))
    after = _counts(hub_store.conn)
    assert out == {"error": "endpoint_busy",
                   "detail": "endpoint 'ep' is serving requests; run when quiet"}
    assert after["scorecard_rows"] == before["scorecard_rows"] + 1  # the row, as today
    assert after["calibration_runs"] == before["calibration_runs"]  # no run row
    assert after["endpoint_capacity"] == before["endpoint_capacity"]  # the curve never saved
    assert json.loads(json.dumps(out)) == out


def test_plan_for_a_fresh_endpoint_probes_and_answers_the_estimate_facts(hub_store, monkeypatch):
    """A fresh endpoint: no row, no curve — the act opens the row, runs the throughput probe
    and answers the facts the estimate lines read: the row, the curve as data (points under
    their JSON string keys, which is what the runner's curve-point annotation reads), the
    single's tokens/s, no resumed run, and the two config values the probes need."""
    _canned_completions(monkeypatch)
    hub = _plan_hub(hub_store)
    out = asyncio.run(hub.calibration_plan(_plan_request()))
    assert out["served_id"] == "served"
    assert out["row"] is not None and out["row"]["speed_factor"] is None
    assert out["curve"]["points"] == {"1": 1.0, "2": 0.8}  # median(1000, 800) / 1000
    assert out["curve"]["state"] == "probed" and out["curve"]["n"] == 2
    assert out["curve"]["measured"] == [1, 2]
    assert out["tps_single"] == 1000.0  # 2000 tokens / 2.0 s, the single after the warm-up
    assert out["resumed"] is None
    assert out["defaults"] == {"allowed_tools": Defaults().allowed_tools,
                               "max_turns": Defaults().max_turns}
    assert json.loads(json.dumps(out)) == out  # the data round trip
    # what an estimate writes today: the row and the curve are in the store, no run row
    saved = capacity.load_capacity(hub_store.conn, out["endpoint_id"], "served")
    assert saved.probe_points("served") == {1: 1.0, 2: 0.8}
    assert hub_store.conn.execute("SELECT COUNT(*) FROM calibration_runs").fetchone()[0] == 0
    assert hub_store.conn.execute("SELECT COUNT(*) FROM scorecard_rows").fetchone()[0] == 1


def test_plan_for_a_calibrated_row_and_curve_does_not_re_probe(hub_store, monkeypatch):
    """A row with a speed factor and a curve with probe points for the served model: the
    factor reads the row, the probe does not run, and the reply carries the stored curve."""
    row = _row(hub_store.conn)
    hub_store.conn.execute("UPDATE scorecard_rows SET speed_factor = 2.0 WHERE id = ?", (row.id,))
    eid = db.lookup_id(hub_store.conn, "endpoints", name="ep", base_url="http://ep:1/v1",
                       backend="llama.cpp", host="local")
    capacity.save_capacity(hub_store.conn, eid, "unknown",
                           capacity.Curve({1: 1.0, 2: 0.8}, "probed", 2,
                                          frozenset({1, 2}), "served"))
    called = []

    async def completion(ep_, served_id, max_tokens):
        called.append(max_tokens)
        return (2000, 2.0)

    monkeypatch.setattr(calibration, "_completion", completion)
    hub = _plan_hub(hub_store)
    out = asyncio.run(hub.calibration_plan(_plan_request()))
    assert called == []  # the model has probe points: the probe does not run
    assert out["row"]["id"] == row.id and out["row"]["speed_factor"] == 2.0
    assert out["curve"]["points"] == {"1": 1.0, "2": 0.8}
    assert out["tps_single"] is None


def test_plan_for_a_running_run_answers_the_resume(hub_store, monkeypatch):
    """A running run on the row for the tier and set version: the reply names it and the
    finished probes (pass and fail — the unreliable one is not finished), which the estimate
    line and the twice rule read."""
    row = _row(hub_store.conn)
    hub_store.conn.execute(
        "INSERT INTO calibration_runs (id, row_id, tier, set_version, plan, started, status)"
        " VALUES ('run-1', ?, 'core', '2026.11', '{}', 1.0, 'running')", (row.id,))
    for pid, status in (("alpha", "pass"), ("beta", "fail"), ("gamma", "unreliable")):
        hub_store.conn.execute(
            "INSERT INTO calibration_results (run_id, probe_id, job_id, status, seconds)"
            " VALUES ('run-1', ?, NULL, ?, 5.0)", (pid, status))
    _canned_completions(monkeypatch)
    hub = _plan_hub(hub_store)
    out = asyncio.run(hub.calibration_plan(_plan_request()))
    assert out["resumed"] == {"id": "run-1", "finished_probes": ["alpha", "beta"]}
    assert out["row"]["id"] == row.id  # the row the run opened on


def test_plan_reset_answers_no_row_and_writes_none(hub_store, monkeypatch):
    """``reset`` true answers ``row`` None (the estimate reads the factor from the manifest's
    reference over the probe) and writes no scorecard row — the archive and the fresh row are
    ``calibration_open``'s, after the estimate; the probe still runs and writes the curve."""
    _canned_completions(monkeypatch)
    hub = _plan_hub(hub_store)
    before = _counts(hub_store.conn)
    out = asyncio.run(hub.calibration_plan(_plan_request(reset=True)))
    after = _counts(hub_store.conn)
    assert out["row"] is None and out["resumed"] is None
    assert after["scorecard_rows"] == before["scorecard_rows"]  # no row written
    assert after["endpoint_capacity"] == before["endpoint_capacity"] + 1  # the curve, as an estimate writes
    assert out["curve"]["points"] == {"1": 1.0, "2": 0.8}
