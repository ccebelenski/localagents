"""The one read of an endpoint x model's calibration state
(docs/superpowers/specs/2026-12-30-calibration-indicator-design.md, "The four states"), over a
real store. The runs are opened and closed by the hub's own acts' bodies, as a calibration does
it; the row and open helpers are tests/test_hub_calibration.py's."""

import ast
import json
import time
from pathlib import Path

import pytest

from localagents import db, jobs
from localagents.hub import calibration, calibration_state as cs, core
from localagents.router import scorecard
from test_hub_calibration import LABELS, _open, _row

SET = "2026.11"  # the version ``_open`` opens its runs under


@pytest.fixture
def store():
    s = jobs.JobStore()
    yield s
    s.close()


def _run(store, row, status="complete", **kw):
    """One run of the row, opened and (unless ``status`` is 'running') closed; its id."""
    run_id = _open(core.Hub(lambda: store), row, **kw)["run_id"]
    if status != "running":
        calibration.close_run(store, run_id, {"status": status, "set_version": SET, "labels": LABELS})
    return run_id


def _finished(store, run_id):
    return store.conn.execute("SELECT finished FROM calibration_runs WHERE id = ?", (run_id,)).fetchone()[0]


def _server(store, updated, stopped=None):
    sid = db.new_uuid()
    store.conn.execute("INSERT INTO mcp_servers (id, pid, transport, started, updated, stopped)"
                       " VALUES (?, 1, 'calibrate', ?, ?, ?)", (sid, updated, updated, stopped))
    return sid


def _probe_job(store, row, server_id, created=None, calibration=1, gates=None):
    created = time.time() if created is None else created
    store.conn.execute(
        "INSERT INTO jobs (id, mcp_server_id, endpoint_id, model_id, status, created_at, started_at,"
        " finished_at, calibration, gates) VALUES (?, ?, ?, ?, 'succeeded', ?, ?, ?, ?, ?)",
        (db.new_uuid(), server_id, row.endpoint_id, row.model_id, created, created, created,
         calibration, gates))


def _state(store, row, installed=SET, now=None):
    return cs.states(store.conn, installed, time.time() if now is None else now)[
        (row.endpoint_name, row.served_id)]


def test_no_scorecard_rows_is_an_empty_answer(store):
    assert cs.states(store.conn, SET, time.time()) == {}


def test_a_row_without_a_completed_core_run_is_none(store):
    row = _row(store.conn)
    assert _state(store, row) == {"state": "none", "at": None}
    _run(store, row, tier="medium")  # a completed run of another tier calibrates nothing
    assert _state(store, row) == {"state": "none", "at": None}


@pytest.mark.parametrize("status", ["incomplete", "stopped"])
def test_an_incomplete_or_stopped_core_run_is_none(store, status):
    row = _row(store.conn)
    _run(store, row, status)
    assert _state(store, row) == {"state": "none", "at": None}


def test_a_completed_core_run_is_calibrated_with_its_finish_time(store):
    row = _row(store.conn)
    first = _finished(store, _run(store, row))
    assert _state(store, row) == {"state": "calibrated", "at": first}
    newest = _finished(store, _run(store, row))  # a completed run is not resumed: a second one
    assert newest > first and _state(store, row) == {"state": "calibrated", "at": newest}
    # a later run of another tier is not the core run's finish
    assert _finished(store, _run(store, row, tier="medium")) > newest
    assert _state(store, row) == {"state": "calibrated", "at": newest}


def test_a_newer_installed_set_asks_for_recalibration(store):
    row = _row(store.conn)
    at = _finished(store, _run(store, row))
    store.conn.execute("UPDATE scorecard_rows SET set_version = '1' WHERE id = ?", (row.id,))
    assert _state(store, row, installed="2") == {"state": "needs_recalibration", "at": at}
    assert _state(store, row, installed="1") == {"state": "calibrated", "at": at}
    # a set that could not be read cannot say "upgraded"
    assert _state(store, row, installed=None) == {"state": "calibrated", "at": at}


def test_a_disagreeing_latest_pass_asks_for_recalibration(store):
    row = _row(store.conn)
    at = _finished(store, _run(store, row))
    store.conn.execute("UPDATE scorecard_passes SET constants = ? WHERE row_id = ?",
                       (json.dumps({"disagreement": 0.3}), row.id))
    assert _state(store, row) == {"state": "needs_recalibration", "at": at}


def test_pass_pending_alone_stays_calibrated(store):
    row = _row(store.conn)
    at = _finished(store, _run(store, row))
    server = _server(store, time.time())
    for _ in range(scorecard.PASS_PENDING_N):
        _probe_job(store, row, server, created=time.time() + 100, calibration=0, gates='{"tests": true}')
    assert scorecard.notices(store.conn, row.id, SET) == ["pass pending"]
    assert _state(store, row) == {"state": "calibrated", "at": at}


def test_a_running_run_under_a_live_server_is_calibrating(store):
    row = _row(store.conn)
    _run(store, row, "running")
    now = time.time()
    _probe_job(store, row, _server(store, now - 5))
    assert _state(store, row, now=now) == {"state": "calibrating", "at": None}


def test_a_recalibration_in_progress_keeps_the_last_finish(store):
    row = _row(store.conn)
    at = _finished(store, _run(store, row))
    _run(store, row, "running")
    now = time.time()
    _probe_job(store, row, _server(store, now - 5))
    assert _state(store, row, now=now) == {"state": "calibrating", "at": at}


@pytest.mark.parametrize("stopped", [False, True], ids=["silent", "closed"])
def test_a_running_run_whose_server_stopped_beating_falls_back(store, stopped):
    """Review Focus 1: a crashed run's row says 'running' for good; the ring must not."""
    now = time.time()
    dead = _server(store, now if stopped else now - 3600, stopped=now if stopped else None)
    never, once = _row(store.conn, name="never"), _row(store.conn, name="once")
    at = _finished(store, _run(store, once, endpoint_name="once"))
    for row in (never, once):
        _run(store, row, "running", endpoint_name=row.endpoint_name)
        _probe_job(store, row, dead)
    assert _state(store, never, now=now) == {"state": "none", "at": None}
    assert _state(store, once, now=now) == {"state": "calibrated", "at": at}


def test_a_running_run_with_no_job_yet_is_not_calibrating(store):
    row = _row(store.conn)
    server = _server(store, time.time())
    _run(store, row, "running")
    assert _state(store, row) == {"state": "none", "at": None}
    # nor do another endpoint's probe and this endpoint's ordinary job start the pulse
    _probe_job(store, _row(store.conn, name="other"), server)
    _probe_job(store, row, server, calibration=0)
    assert _state(store, row) == {"state": "none", "at": None}


def test_an_earlier_runs_job_under_a_live_server_does_not_start_the_pulse(store):
    """The router server's ``calibrate`` tool runs inside a session that outlives its runs, so
    the row's newest calibration job can belong to a run that is over while its server beats."""
    row = _row(store.conn)
    server = _server(store, time.time())
    crashed = _run(store, row, "running", set_version="2026.10")  # never resumed: the set moved on
    at = _finished(store, _run(store, row))
    _probe_job(store, row, server, created=at - 0.001)  # the completed run's own last probe
    assert _state(store, row) == {"state": "calibrated", "at": at}
    # a new run, open and without a probe of its own yet: still the last answer
    store.conn.execute("DELETE FROM calibration_runs WHERE id = ?", (crashed,))
    _run(store, row, "running")
    assert _state(store, row) == {"state": "calibrated", "at": at}
    _probe_job(store, row, server)
    assert _state(store, row) == {"state": "calibrating", "at": at}


def test_a_job_made_at_the_moment_a_run_ended_is_that_runs_own(store):
    """Review of the build (probe 2, g3): the job had to be newer than the run's end, and the
    statement asked `>=`, so a stopped run whose last job shares its finish time pulsed for as
    long as the session beat."""
    row = _row(store.conn)
    server = _server(store, time.time())
    at = _finished(store, _run(store, row, "stopped"))
    _probe_job(store, row, server, created=at)
    assert _state(store, row)["state"] == "none"
    _probe_job(store, row, server, created=at + 0.001)  # a resume's first probe
    assert _state(store, row)["state"] == "calibrating"


@pytest.mark.parametrize("status", ["stopped", "incomplete"])
def test_a_resumed_run_is_calibrating_though_its_status_never_went_back(store, status):
    """``calibration.open_run`` hands a stopped or incomplete run back as it is: the status stays
    what it was until the run ends again, so "running" alone would miss every resumed run."""
    row = _row(store.conn)
    server = _server(store, time.time())
    _probe_job(store, row, server)
    run_id = _run(store, row, status)
    # over, though its own last job's server (the router server's session) still beats
    assert _state(store, row) == {"state": "none", "at": None}
    assert _run(store, row, "running") == run_id
    kept = store.conn.execute("SELECT status FROM calibration_runs WHERE id = ?", (run_id,)).fetchone()[0]
    assert kept == status
    _probe_job(store, row, server)
    assert _state(store, row) == {"state": "calibrating", "at": None}
    calibration.close_run(store, run_id, {"status": "complete", "set_version": SET, "labels": LABELS})
    assert _state(store, row) == {"state": "calibrated", "at": _finished(store, run_id)}


def test_an_archived_calibrated_row_does_not_speak_for_its_successor(store):
    """Review Focus 2: ``calibrate --reset`` archives the calibrated row and opens a new one."""
    row = _row(store.conn)
    _run(store, row)
    _run(store, row, "stopped", reset=True)
    assert len(scorecard.rows(store.conn, include_archived=True)) == 2
    assert cs.states(store.conn, SET, time.time()) == {("ep", "served"): {"state": "none", "at": None}}


def test_two_models_on_one_endpoint_keep_their_own_states(store):
    a, b = _row(store.conn, served="a"), _row(store.conn, served="b")
    at = _finished(store, _run(store, a, served_id="a"))
    assert cs.states(store.conn, SET, time.time()) == {
        ("ep", "a"): {"state": "calibrated", "at": at}, ("ep", "b"): {"state": "none", "at": None}}
    _run(store, b, "running", served_id="b")
    _probe_job(store, b, _server(store, time.time()))
    assert _state(store, a)["state"] == "calibrated" and _state(store, b)["state"] == "calibrating"


def test_of_answers_none_for_an_unknown_pair_and_for_no_model():
    states = {("ep", "a"): {"state": "calibrated", "at": 5.0}}
    assert cs.of(states, "ep", "a") == {"state": "calibrated", "at": 5.0}
    assert cs.of(states, "ep", "b") == cs.of(states, "other", "a") == cs.of(states, "ep", None) == {
        "state": "none", "at": None}


def test_states_agrees_with_the_scorecards_own_rules_row_by_row(store):
    conn = store.conn
    rows = {n: _row(conn, name=n) for n in ("untried", "stopped", "fresh", "stale", "split")}
    for name, status in (("stopped", "stopped"), ("fresh", "complete"), ("stale", "complete"),
                         ("split", "complete")):
        _run(store, rows[name], status, endpoint_name=name)
    conn.execute("UPDATE scorecard_rows SET set_version = '2026.9' WHERE id = ?", (rows["stale"].id,))
    conn.execute("UPDATE scorecard_passes SET constants = '{\"disagreement\": 0.3}' WHERE row_id = ?",
                 (rows["split"].id,))
    got = cs.states(conn, SET, time.time())
    live = scorecard.rows(conn)
    assert len(got) == len(live) == 5
    for r in live:
        state = got[(r.endpoint_name, r.served_id)]["state"]
        done = scorecard.core_complete(conn, r.id)
        assert state in cs.STATES
        assert (state in ("calibrated", "needs_recalibration")) == done
        assert (state == "needs_recalibration") == (
            done and "needs recalibration" in scorecard.notices(conn, r.id, SET))
    assert {k[0]: v["state"] for k, v in got.items()} == {
        "untried": "none", "stopped": "none", "fresh": "calibrated",
        "stale": "needs_recalibration", "split": "needs_recalibration"}


def test_the_module_reads_no_job_side_lock():
    source = Path(cs.__file__).read_text()
    assert "lock_held" not in source
    imported = {a.name for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.Import, ast.ImportFrom))
                for a in n.names} | {n.module for n in ast.walk(ast.parse(source))
                                     if isinstance(n, ast.ImportFrom)}
    assert not any("calibrate" in (name or "") or "monitor" in (name or "") for name in imported)
