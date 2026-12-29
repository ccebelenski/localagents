"""R1: each served model's recent record of finished jobs, in the fleet listing.

Step 1 pins the one fleet-wide read (``hub.record.records``) over a real store: the identity,
the window and exclusions, the tallies, the one statement and its plan. Steps 2 and 3 pin its
place in ``fleet_view`` and ``list_models`` and a verdict written through the product's own door.
"""

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from localagents import db, jobs, server
from localagents.hub import boot, core, record
from localagents.registry import Defaults, Endpoint, Registry
from localagents.router import definitions, feedback

# The listing reads the store with its own clock (time.time()); a fixed clock anchored to this
# module's import keeps both the record read and fleet_view inside the same RECORD_DAYS window.
NOW = time.time()
WINDOW = record.RECORD_DAYS * 86400


def _config(text):
    cfg = Path(os.environ["LOCALAGENTS_CONFIG"])
    cfg.write_text(text)
    return cfg


def _ids(conn, name="e0", served_id="m"):
    eid = db.lookup_id(conn, "endpoints", name=name, base_url=f"http://{name}",
                       backend="vllm", host="h")
    mid = db.lookup_id(conn, "models", served_id=served_id)
    return eid, mid


def _job(conn, jid, eid, mid, *, status="succeeded", created_at=NOW - 200.0,
         started_at=NOW - 100.0, finished_at=NOW - 40.0, compactions=0,
         result="ok", calibration=0):
    conn.execute(
        "INSERT INTO jobs (id, endpoint_id, model_id, status, created_at, started_at, finished_at,"
        " updated, compactions, result, calibration) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (jid, eid, mid, status, created_at, started_at, finished_at,
         finished_at or created_at, compactions, result, calibration))


@pytest.fixture
def store():
    s = jobs.JobStore()
    yield s
    s.close()


# ---------------------------------------------------------------- step 1: the read


def test_records_key_by_endpoint_name_and_served_id(store):
    """Two models on one endpoint and the same served id on two endpoints are three records:
    the key is endpoint name x served id, as in scorecard._row_jobs, so a base URL change keeps
    a model's record and two endpoints serving one id do not share it."""
    conn = store.conn
    e0, m0 = _ids(conn, "e0", "m0")
    _, m1 = _ids(conn, "e0", "m1")
    e1, _ = _ids(conn, "e1", "m0")
    _job(conn, "j1", e0, m0, status="succeeded")
    _job(conn, "j2", e0, m0, status="failed")
    _job(conn, "j3", e0, m0, status="timeout")
    _job(conn, "j4", e0, m1, status="lost")
    _job(conn, "j5", e1, m0, status="succeeded")
    _job(conn, "j6", e1, m0, status="succeeded")

    got = record.records(conn, NOW)
    assert set(got) == {("e0", "m0"), ("e0", "m1"), ("e1", "m0")}
    assert got[("e0", "m0")]["jobs"] == 3 and got[("e0", "m0")]["succeeded"] == 1
    assert got[("e0", "m0")]["failed"] == 1 and got[("e0", "m0")]["timeout"] == 1
    assert got[("e0", "m1")]["jobs"] == 1 and got[("e0", "m1")]["lost"] == 1
    assert got[("e1", "m0")]["jobs"] == 2 and got[("e1", "m0")]["succeeded"] == 2


def test_exclusions_each_on_their_own_and_the_window_edge(store):
    """Calibration, no session, live status (both of live.LIVE_STATUSES) and a created_at at
    or before the window's start each say nothing about the model; one just inside the window
    counts. Each exclusion has its own served id so none hides another."""
    conn = store.conn
    eid, _ = _ids(conn)
    cases = {
        "cal": {"calibration": 1},
        "nosess": {"started_at": None, "finished_at": None},
        "running": {"status": "running", "finished_at": None},
        "queued": {"status": "queued", "started_at": None, "finished_at": None},
        "old": {"created_at": NOW - WINDOW - 1, "started_at": NOW - WINDOW,
                "finished_at": NOW - WINDOW + 10},
        "edge": {"created_at": NOW - WINDOW},
        "inside": {"created_at": NOW - WINDOW + 1},
    }
    for name, kw in cases.items():
        mid = db.lookup_id(conn, "models", served_id=name)
        _job(conn, name, eid, mid, **kw)

    got = record.records(conn, NOW)
    assert set(got) == {("e0", "inside")}
    assert got[("e0", "inside")]["jobs"] == 1 and got[("e0", "inside")]["succeeded"] == 1


def test_empty_compacted_median_minutes_and_last_days(store):
    """`empty` counts succeeded jobs with a null or empty result, `compacted` counts jobs with
    compactions > 0 (any status), `median_minutes` is the rounded median of succeeded durations
    with both times (odd and even counts), and `last_days` is the newest counted start's age."""
    conn = store.conn
    eid, mid = _ids(conn, "e0", "m")
    base = NOW - 2.5 * 86400  # 2.5 days ago; last_days rounds to one decimal
    _job(conn, "o1", eid, mid, started_at=base, finished_at=base + 10 * 60, result=None,
         compactions=1)
    _job(conn, "o2", eid, mid, started_at=base + 100, finished_at=base + 100 + 20 * 60,
         result="")
    _job(conn, "o3", eid, mid, started_at=base + 200, finished_at=base + 200 + 600 * 60,
         status="failed", compactions=3)
    _job(conn, "o4", eid, mid, started_at=base + 300, finished_at=base + 300 + 60 * 60)
    odd = record.records(conn, NOW)[("e0", "m")]
    assert odd["jobs"] == 4 and odd["succeeded"] == 3
    assert odd["empty"] == 2 and odd["compacted"] == 2
    assert odd["median_minutes"] == 20  # median of the succeeded 10, 20, 60 (failed 600 excluded)
    assert odd["last_days"] == 2.5

    # a separate model: even count of succeeded durations, 10 and 21 -> 15.5 -> 16
    mid2 = db.lookup_id(conn, "models", served_id="m2")
    _job(conn, "e1", eid, mid2, started_at=base, finished_at=base + 10 * 60)
    _job(conn, "e2", eid, mid2, started_at=base + 100, finished_at=base + 100 + 21 * 60)
    even = record.records(conn, NOW)[("e0", "m2")]
    assert even["median_minutes"] == 16
    assert "empty" not in even and "compacted" not in even


def test_zero_valued_keys_are_absent_and_jobs_and_succeeded_are_present(store):
    """Only `jobs`, `succeeded` and `last_days` on a clean succeeded job with no duration;
    every zero-valued counter and `median_minutes` stay out."""
    conn = store.conn
    eid, mid = _ids(conn)
    _job(conn, "j1", eid, mid, finished_at=None)
    got = record.records(conn, NOW)
    assert got == {("e0", "m"): {"jobs": 1, "succeeded": 1, "last_days": 0.0}}
    for key in ("timeout", "failed", "lost", "empty", "compacted", "median_minutes",
                "accepted", "rejected"):
        assert key not in got[("e0", "m")]
    assert all(type(v) in (int, float) for v in got[("e0", "m")].values())


def test_verdicts_are_counted_only_for_counted_jobs(store):
    """An accepted and a rejected verdict on counted jobs show as `accepted` and `rejected`;
    a verdict on an excluded (calibration) job is not counted."""
    conn = store.conn
    eid, mid = _ids(conn)
    _job(conn, "a1", eid, mid)
    _job(conn, "a2", eid, mid)
    _job(conn, "a3", eid, mid)
    conn.execute("INSERT INTO verdicts (job_id, accepted, at) VALUES ('a1', 1, ?)", (NOW - 1,))
    conn.execute("INSERT INTO verdicts (job_id, accepted, at) VALUES ('a2', 0, ?)", (NOW - 1,))
    _job(conn, "c1", eid, mid, calibration=1)
    conn.execute("INSERT INTO verdicts (job_id, accepted, at) VALUES ('c1', 1, ?)", (NOW - 1,))

    got = record.records(conn, NOW)[("e0", "m")]
    assert got["jobs"] == 3 and got["accepted"] == 1 and got["rejected"] == 1


def test_one_statement_for_the_whole_fleet(store):
    """Three endpoints configured, one trace-captured SELECT for all of them: no statement
    per endpoint and none per model."""
    conn = store.conn
    for i in range(3):
        eid, mid = _ids(conn, f"e{i}", f"m{i}")
        _job(conn, f"j{i}", eid, mid)
    seen = []
    conn.set_trace_callback(seen.append)
    try:
        got = record.records(conn, NOW)
    finally:
        conn.set_trace_callback(None)
    selects = [s for s in seen if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 1 and len(seen) == 1, seen
    assert set(got) == {("e0", "m0"), ("e1", "m1"), ("e2", "m2")}


def test_the_statement_seeks_an_index_on_jobs(store):
    """EXPLAIN QUERY PLAN of _RECORD_SQL after ANALYZE over 3000 jobs on three endpoints:
    the created_at window seeks jobs_created_at, never SCAN j and no sort."""
    conn = store.conn
    eps = [_ids(conn, f"e{i}", "m")[0] for i in range(3)]
    mid = db.lookup_id(conn, "models", served_id="m")
    conn.execute("BEGIN")
    for n in range(3000):
        conn.execute("INSERT INTO jobs (id, endpoint_id, model_id, status, created_at, started_at,"
                     " finished_at, updated, calibration) VALUES (?, ?, ?, 'succeeded', ?, ?, ?, ?, ?)",
                     (f"h{n}", eps[n % 3], mid, 1000.0 + n, 1001.0 + n, 1002.0 + n,
                      1002.0 + n, 0))
    conn.execute("COMMIT")
    conn.execute("ANALYZE")
    plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + record._RECORD_SQL,
                                       (NOW - WINDOW,))]
    assert any("SEARCH j USING INDEX jobs_created_at (created_at>?)" in d for d in plan), plan
    assert not any(d.startswith("SCAN j") or d.startswith("SCAN jobs") for d in plan), plan
    assert not any("TEMP B-TREE" in d for d in plan), plan


def _fake_probe(monkeypatch, served):
    async def probe(self, ep):
        return {"up": True, "models": served.get(ep.name, [])}

    monkeypatch.setattr(Registry, "probe", probe)


# ---------------------------------------------------------------- step 2: the listing


def test_fleet_view_carries_a_record_for_each_served_id(monkeypatch, store):
    """An up endpoint serving two ids shows both in its `record`: the one with counted jobs gets
    its tally, the one with none gets `{"jobs": 0}` (so an unused model says so)."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m", "unused"]})
    eid, mid = _ids(store.conn, "ai1", "m")
    _job(store.conn, "j1", eid, mid)
    hub = core.Hub(lambda: store, lambda: Registry.load())

    view = asyncio.run(hub.fleet_view())
    got = view["endpoints"]["ai1"]["record"]
    assert set(got) == {"m", "unused"}
    assert got["m"]["jobs"] == 1 and got["m"]["succeeded"] == 1
    assert got["unused"] == {"jobs": 0}
    assert "facts_error" not in view


def test_fleet_view_drops_a_retired_served_id_with_jobs(monkeypatch, store):
    """Jobs for a served id the probe no longer serves stay in the store, but the retired build
    is not in the listing's `record`."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["new"]})
    eid, mid = _ids(store.conn, "ai1", "old")
    _job(store.conn, "j1", eid, mid)
    hub = core.Hub(lambda: store, lambda: Registry.load())

    got = asyncio.run(hub.fleet_view())["endpoints"]["ai1"]["record"]
    assert got == {"new": {"jobs": 0}}


def test_down_endpoint_and_router_entry_have_no_record(monkeypatch, store):
    """`record` belongs only to a real endpoint that is up: a down endpoint and a router entry
    carry no `record` key."""
    _config("endpoints:\n  down:\n    base_url: http://down:8080\n  auto:\n"
            "    backend: router\n    decision_url: http://auto:8765\n")
    probes = {"down": {"up": False, "models": ["m"]},
              "auto": {"up": True, "models": ["auto"], "router": True}}

    async def probe(self, ep):
        return probes[ep.name]

    monkeypatch.setattr(Registry, "probe", probe)
    hub = core.Hub(lambda: store, lambda: Registry.load())

    endpoints = asyncio.run(hub.fleet_view())["endpoints"]
    assert "record" not in endpoints["down"]
    assert "record" not in endpoints["auto"]
    assert endpoints["auto"]["router"] is True


def test_a_failing_store_read_leaves_record_out_and_names_facts_error(monkeypatch):
    """The record read sits inside the existing try: a database failure leaves `record` off
    every endpoint and names itself as `facts_error`, while the live listing stands."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m1"]})

    class BrokenStore:
        @property
        def conn(self):
            raise sqlite3.OperationalError("no such table: jobs")

    view = asyncio.run(core.Hub(lambda: BrokenStore(), lambda: Registry.load()).fleet_view())
    assert "OperationalError: no such table: jobs" in view["facts_error"]
    assert "record" not in view["endpoints"]["ai1"]
    assert view["endpoints"]["ai1"]["up"] is True

    monkeypatch.setattr(boot, "store", BrokenStore())
    out = asyncio.run(server.list_models())
    assert "record" not in out["endpoints"]["ai1"] and "facts_error" in out


def test_list_models_carries_the_same_record(monkeypatch, store):
    """Through the front's tool: the reply's endpoint carries the record the hub's act built."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m", "idle"]})
    eid, mid = _ids(store.conn, "ai1", "m")
    _job(store.conn, "j1", eid, mid, status="succeeded", compactions=2)
    monkeypatch.setattr(boot, "store", store)

    out = asyncio.run(server.list_models())
    got = out["endpoints"]["ai1"]["record"]
    assert got["m"]["jobs"] == 1 and got["m"]["succeeded"] == 1 and got["m"]["compacted"] == 1
    assert got["idle"] == {"jobs": 0}


def test_list_models_docstring_names_record_its_keys_and_the_window():
    """The public tool description names every key the record can carry and the window in days."""
    text = server.list_models.__doc__
    assert "record" in text
    assert f"{record.RECORD_DAYS} days" in text
    for key in ("jobs", "succeeded", "timeout", "failed", "lost", "cancelled", "dropped", "empty",
                "compacted", "median_minutes", "last_days", "accepted", "rejected"):
        assert f"`{key}`" in text


# ---------------------------------------------------------------- step 3: the verdict's real door


def _router_reg():
    """The minimum router entry apply_verdict needs when the job already carries a ticket."""
    entry = Endpoint(name="auto", base_url="", backend="router",
                     decision_url="http://d3.test:8765", decision_model="d3-test",
                     decision_timeout_s=5.0, decision_max_tokens=100)
    return Registry(path=None, endpoints={"auto": entry}, defaults=Defaults(), raw={}, local={})


def test_a_verdict_written_by_apply_verdict_shows_in_the_record(store):
    """A verdict written through feedback.apply_verdict (the product's own door, over a ticketed
    job) shows up as `accepted`, and a rejecting verdict on the same job replaces it with
    `rejected` and no `accepted` key."""
    conn = store.conn
    eid, mid = _ids(conn, "e0", "m")
    _job(conn, "j1", eid, mid)
    d = definitions.load(conn).version
    conn.execute(
        "INSERT INTO router_tickets (job_id, defs_version, scores, rows, divert)"
        " VALUES (?, ?, ?, '[]', 0)",
        ("j1", d, json.dumps({"values": {"complexity": 2}, "confidences": {},
                              "undetermined": [], "truncated": False, "defs_version": d})))
    reg = _router_reg()

    assert asyncio.run(feedback.apply_verdict(conn, reg, "j1", True))["recorded"] is True
    got = record.records(conn, NOW)[("e0", "m")]
    assert got["accepted"] == 1 and "rejected" not in got

    assert asyncio.run(feedback.apply_verdict(conn, reg, "j1", False))["recorded"] is True
    got = record.records(conn, NOW)[("e0", "m")]
    assert got["rejected"] == 1 and "accepted" not in got


def test_an_unscored_verdict_is_counted_in_the_record(store):
    """R3: the record counts every verdict on a counted job, scored or not — a verdict written
    unscored (no router entry to score with, no ticket) still shows as `accepted`."""
    conn = store.conn
    eid, mid = _ids(conn, "e0", "m")
    _job(conn, "j1", eid, mid)
    empty = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    out = asyncio.run(feedback.apply_verdict(conn, empty, "j1", True))
    assert out["recorded"] is True and out["scored"] is False
    assert out["unscored"] == "no_router_entry"
    assert conn.execute("SELECT COUNT(*) FROM router_tickets").fetchone()[0] == 0
    got = record.records(conn, NOW)[("e0", "m")]
    assert got["accepted"] == 1 and "rejected" not in got


# ---------------------------------------------------------------- the fold of the reviews


def test_every_counted_job_is_under_one_named_status_so_the_counts_add_up(store):
    """Both reviews of R1: a cancelled or dropped job that had a session was counted in `jobs`
    under no status, so the named counts fell short of the total without saying why. Every
    finished status has its key: the status counts of a record sum to `jobs`."""
    conn = store.conn
    eid, mid = _ids(conn)
    for i, status in enumerate(jobs.TERMINAL_STATUSES):
        _job(conn, f"s{i}", eid, mid, status=status)
    got = record.records(conn, NOW)[("e0", "m")]
    assert got["jobs"] == len(jobs.TERMINAL_STATUSES)
    assert sum(got[s] for s in jobs.TERMINAL_STATUSES) == got["jobs"], got
    assert got["cancelled"] == 1 and got["dropped"] == 1


def test_a_start_ahead_of_the_clock_reads_as_today(store):
    """Both reviews of R1: a job whose start is later than `now` (two machines' clocks) printed
    `last_days` as -0.0 or a negative age. The age of the newest job is never below zero."""
    conn = store.conn
    eid, mid = _ids(conn)
    _job(conn, "ahead", eid, mid, started_at=NOW + 7200.0, finished_at=NOW + 7300.0)
    got = record.records(conn, NOW)[("e0", "m")]
    assert got["last_days"] == 0.0 and str(got["last_days"]) == "0.0", got
