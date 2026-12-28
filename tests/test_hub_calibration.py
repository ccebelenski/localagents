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
from localagents.hub import core
from localagents.router import scorecard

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
