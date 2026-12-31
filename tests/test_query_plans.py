"""3.9E query-plan audit: the plan of every jobs-table statement the audit flagged, pinned with
``EXPLAIN QUERY PLAN`` (the 1.11 purge ruling's standing expectation: "every query is scoped by
job/endpoint/time and served by an index; an EXPLAIN QUERY PLAN sweep ... is the cheap audit
that pins it"). These tests may import ``localagents.monitor.read``; the MCP server may not
(the AST guard in tests/test_server.py).

The findings and their dispositions:
- E1: the snapshot's finished-jobs tail (``read._JOB_SELECT + read._FINISHED_TAIL``) sorted the
  whole job history every snapshot: ``SCAN j`` + ``USE TEMP B-TREE FOR ORDER BY``. Schema
  version 7's ``jobs_finished_at`` fixes it.
- E2: ``jobs_overlapping``'s OR terms (``finished_at IS NULL OR finished_at >= ?``) now take
  index seeks (``MULTI-INDEX OR`` over ``jobs_finished_at``); the ``ORDER BY started_at`` sort
  stays — no index serves it, and it now sorts only the window's rows, not the history.
- E3: ``list_jobs(all=True, include_finished=False)`` walked the whole ``jobs_created_at``
  index for a predicate that only two statuses can satisfy. The fix is the predicate rewrite
  (``status IN ('queued','running')``, the same set: jobs.py's ``TERMINAL_STATUSES`` is the
  complement within ``_V1``'s status CHECK — the front's copy of the name went in 7.10a),
  which lets the existing ``jobs_status_finished_at``
  serve it; the audit's candidate partial index is NOT added — the plan proves SQLite prefers
  the composite index even with a provably-implying predicate."""

import pytest

from localagents import db, jobs
from localagents.hub import core as hub_core  # (_LIST_JOBS_SQL moved to the hub, 7.4a)
from localagents.monitor import read

# the jobs_overlapping statement, verbatim from read.py (a 3.9E pin: if the statement changes,
# the plan pin must be re-read by hand, which is the point)
_OVERLAPPING_SQL = (
    "SELECT j.id, j.id AS name, e.name AS endpoint, j.status, j.started_at, j.finished_at"
    " FROM jobs j LEFT JOIN endpoints e ON e.id = j.endpoint_id"
    " WHERE j.started_at IS NOT NULL AND j.started_at <= ?"
    " AND (j.finished_at IS NULL OR j.finished_at >= ?)"
    " ORDER BY j.started_at ASC, j.rowid ASC"
)

# the form as the audit found it, kept here to pin what the rewrite replaced; the live and
# all forms are pinned straight off the hub's _LIST_JOBS_SQL (localagents.hub.core
# since 7.4a), not a copy
_LIST_LIVE_SQL_OLD = (
    "SELECT * FROM (SELECT *, rowid AS _rowid FROM jobs"
    " WHERE status NOT IN ('succeeded', 'failed', 'cancelled', 'timeout', 'lost')"
    " ORDER BY created_at DESC, rowid DESC LIMIT ?) ORDER BY created_at, _rowid"
)


@pytest.fixture
def conn(tmp_path):
    """A fresh current-schema file with a handful of jobs rows inserted by hand (the columns
    are _V1's). Row shape per the 3.9E probes: six finished, one running, one queued (and, since
    router 11, one dropped)."""
    c = db.open_db(tmp_path / "plans.db")
    rows = [
        # id, status, created_at, started_at, finished_at
        ("j1", "succeeded", 100.0, 101.0, 120.0),
        ("j2", "failed", 110.0, 111.0, 115.0),
        ("j3", "succeeded", 120.0, 121.0, 160.0),
        ("j4", "succeeded", 130.0, 131.0, 140.0),
        ("j5", "failed", 140.0, 300.0, 320.0),
        ("j6", "cancelled", 150.0, 240.0, 260.0),
        ("j7", "running", 160.0, 200.0, None),
        ("j8", "queued", 170.0, None, None),
        # router 11 (schema v12): left the queue without a session, never started
        ("j9", "dropped", 180.0, None, 181.0),
    ]
    for jid, status, created, started, finished in rows:
        c.execute(
            "INSERT INTO jobs (id, status, created_at, started_at, finished_at, updated)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (jid, status, created, started, finished, started or created),
        )
    yield c
    c.close()


def _plan(c, sql, params=()):
    return [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, params)]


def test_e1_finished_tail_walks_jobs_finished_at_with_no_sort(conn):
    """E1, as read.py builds it: the plan named ``jobs_finished_at`` on the coordinator's copy of
    the real database (``SCAN j USING INDEX jobs_finished_at``, no sort) where the audit's same
    statement on the version-6 file said ``SCAN j`` + ``USE TEMP B-TREE FOR ORDER BY``."""
    plan = _plan(conn, read._JOB_SELECT + read._FINISHED_TAIL, (10,))
    assert any("SCAN j USING INDEX jobs_finished_at" in d for d in plan), plan
    assert not any("TEMP B-TREE" in d for d in plan), plan


def test_e2_overlapping_or_terms_seek_jobs_finished_at(conn):
    """E2: with ``jobs_finished_at`` both OR branches seek the index (``MULTI-INDEX OR``), where
    the audit's version-6 plan was a bare ``SCAN j`` + ``USE TEMP B-TREE FOR ORDER BY``. The
    sort stays: nothing indexes ``started_at``, and the audit's expectation that the OR
    optimisation "uses jobs_finished_at" is exactly what the plan now says — twice."""
    plan = _plan(conn, _OVERLAPPING_SQL, (250.0, 150.0))
    assert any("MULTI-INDEX OR" in d for d in plan), plan
    seeks = [d for d in plan if "SEARCH j USING INDEX jobs_finished_at" in d]
    assert len(seeks) == 2, plan  # finished_at=? (the IS NULL term) and finished_at>?
    assert any("TEMP B-TREE FOR ORDER BY" in d for d in plan), plan  # started_at, over the window's rows only


def test_e2_overlapping_rows_are_the_window_spanners(conn):
    """The rewritten plan answers the same question: j3 (finished inside the window), j6 (runs
    across its end) and j7 (unfinished, started inside) overlap [150, 250]; j4 ended before it,
    j5 started after it, j8 never started."""
    rows = read.jobs_overlapping(conn, 150.0, 250.0)
    assert [r["id"] for r in rows] == ["j3", "j7", "j6"]  # ordered by started_at


def test_e3_live_only_branch_seeks_the_status_index(conn):
    """E3: the rewritten predicate turns the audit's ``SCAN jobs USING INDEX jobs_created_at``
    (a walk of every job ever run, newest first, filtered) into a seek of
    ``jobs_status_finished_at`` over just the queued and running rows. The outer sort of at most
    ``limit`` rows stays and costs nothing next to the walk it replaced."""
    plan = _plan(conn, hub_core._LIST_JOBS_SQL[False], (50,))
    assert any("SEARCH jobs USING INDEX jobs_status_finished_at" in d for d in plan), plan
    assert not any("jobs_created_at" in d for d in plan), plan
    # what the rewrite replaced, pinned so the contrast cannot rot into a guess
    old_plan = _plan(conn, _LIST_LIVE_SQL_OLD, (50,))
    assert any("SCAN jobs USING INDEX jobs_created_at" in d for d in old_plan), old_plan


def test_e3_rewritten_predicate_selects_the_same_rows(conn):
    """The rewrite is sound: the status CHECK admits exactly eight statuses (``_V1``'s seven,
    and ``dropped`` since schema v12) and ``jobs.TERMINAL_STATUSES`` names six of them, so
    ``status IN ('queued','running')`` and ``status NOT IN (<the six terminal>)`` select the
    same rows (a NULL status passes neither, in both forms)."""
    assert jobs.TERMINAL_STATUSES == ("succeeded", "failed", "cancelled", "timeout", "lost", "dropped")
    new = {r["id"] for r in conn.execute("SELECT id FROM jobs WHERE status IN ('queued', 'running')")}
    old = {r["id"] for r in conn.execute(
        "SELECT id FROM jobs WHERE status NOT IN ('succeeded', 'failed', 'cancelled', 'timeout', 'lost',"
        " 'dropped')")}
    assert new == old == {"j7", "j8"}


def test_e3_list_all_branch_still_walks_created_at(conn):
    """include_finished=True has no status predicate, so the partial-index idea cannot serve it
    anyway; it keeps the version-1 answer: the newest rows off ``jobs_created_at``, the audit
    left it alone."""
    plan = _plan(conn, hub_core._LIST_JOBS_SQL[True], (50,))
    assert any("SCAN jobs USING INDEX jobs_created_at" in d for d in plan), plan


def _queue_history(c, finished=20_000):
    """``finished`` jobs that ran and ended, each with the admitted entry it keeps (entries
    persist after their jobs, ruling 184), a few servers (most stopped), one queued job waiting
    and one running admitted; then ANALYZE, so the planner reads real statistics."""
    eid = db.lookup_id(c, "endpoints", name="e", base_url="http://e", backend="vllm", host="e")
    assert eid == 1
    c.execute("BEGIN")
    for i in range(8):
        c.execute("INSERT INTO mcp_servers (id, pid, started, updated, stopped) VALUES (?, 1, 1.0, 1.0, ?)",
                  (f"s{i}", None if i == 0 else 2.0))
    for i in range(finished):
        jid = f"h{i}"
        c.execute("INSERT INTO jobs (id, status, created_at, started_at, finished_at, updated)"
                  " VALUES (?, 'succeeded', ?, ?, ?, ?)", (jid, i, i, i + 1, i + 1))
        c.execute("INSERT INTO queue_entries (job_id, endpoint_id, owner_server, priority_rank,"
                  " enqueued, admitted) VALUES (?, 1, 's0', 1, ?, ?)", (jid, i, i))
    c.execute("INSERT INTO queue_entries (job_id, endpoint_id, owner_server, priority_rank, enqueued,"
              " admitted) VALUES ('j8', 1, 's0', 1, 170.0, NULL)")
    c.execute("INSERT INTO queue_entries (job_id, endpoint_id, owner_server, priority_rank, enqueued,"
              " admitted) VALUES ('j7', 1, 's0', 1, 160.0, 161.0)")
    c.execute("COMMIT")
    c.execute("ANALYZE")


def test_queue_live_reads_drive_from_job_status(conn):
    """Fix wave 3 (P1; moves router 11's pin, which asserted a seek of queue_entries_dispatch:
    that index's range is the endpoint's whole admitted history once entries persist): every
    read of LIVE queue entries — the waiting head (``_WAITING_SQL``), ``occupancy`` and
    ``_mark_stale`` — drives from ``jobs.status IN ('queued','running')`` through
    ``jobs_status_finished_at`` and joins queue_entries by its primary key: never ``SCAN q``
    and never ``SCAN j``, after ANALYZE over 20k finished entries. The waiting head's sort is
    over the waiting few."""
    from localagents.router import queue

    _queue_history(conn)
    plans = {"waiting": _plan(conn, queue._WAITING_SQL, (1, 0.0)),
             "occupancy": _plan(conn, queue._occupancy_sql(1), (1, 0.0)),
             "mark_stale": _plan(conn, queue._stale_sql(1), (1, 0.0))}
    for name, plan in plans.items():
        assert any("SEARCH j USING INDEX jobs_status_finished_at (status=?)" in d for d in plan), (name, plan)
        assert any("SEARCH q USING INDEX sqlite_autoindex_queue_entries_1 (job_id=?)" in d
                   for d in plan), (name, plan)
        assert not any(d.startswith("SCAN q") or d.startswith("SCAN j") for d in plan), (name, plan)


def test_queue_live_reads_select_the_live_rows(conn):
    """The rewritten statements still answer what they did: the one waiting entry, the one
    admitted running session, and no stale job (s0 is live at now = 0)."""
    from localagents.router import queue

    _queue_history(conn)
    assert [r["job_id"] for r in conn.execute(queue._WAITING_SQL, (1, 0.0))] == ["j8"]
    assert conn.execute(queue._occupancy_sql(1), (1, 0.0)).fetchone()[0] == 1
    assert conn.execute(queue._stale_sql(1), (1, 0.0)).fetchall() == []
    assert [r["job_id"] for r in conn.execute(queue._stale_sql(1), (1, 5.0))] == ["j8"]

def test_wait_history_walks_the_endpoint_model_index_newest_first(conn):
    """§6 "Expected wait" (True-now 2026-11-15): the wait's job-history read
    (``dispatch._HISTORY_SQL``) runs per scorecard row per decision and per queued job's wake,
    so it must never walk the endpoint's whole history: it seeks schema v13's
    ``jobs_endpoint_model_finished`` on (endpoint, served id) and walks it backwards from the
    newest finish to the LIMIT, with no sort, after ANALYZE over 3000 finished jobs on three
    endpoints (a sort would mean every job of the endpoint was read first)."""
    from localagents.router import dispatch

    eps = [db.lookup_id(conn, "endpoints", name=f"e{i}", base_url=f"http://e{i}", backend="vllm",
                        host="h") for i in range(3)]
    mid = db.lookup_id(conn, "models", served_id="m")
    conn.execute("BEGIN")
    for n in range(3000):
        conn.execute("INSERT INTO jobs (id, endpoint_id, model_id, status, created_at, started_at,"
                     " finished_at, calibration) VALUES (?, ?, ?, 'succeeded', ?, ?, ?, ?)",
                     (f"h{n}", eps[n % 3], mid, float(n), float(n), n + 50.0, n % 7 == 0))
    conn.execute("COMMIT")
    conn.execute("ANALYZE")
    plan = _plan(conn, dispatch._HISTORY_SQL, (eps[0], "m", 20))
    assert any("SEARCH j USING INDEX jobs_endpoint_model_finished"
               " (endpoint_id=? AND model_id=? AND finished_at>?)" in d for d in plan), plan
    assert not any("TEMP B-TREE" in d for d in plan), plan
    assert not any(d.startswith("SCAN") for d in plan), plan
    got = conn.execute(dispatch._HISTORY_SQL, (eps[0], "m", 20)).fetchall()
    assert len(got) == 20
    finishes = [r["finished_at"] for r in got]
    # the newest on e0 is h2997 (2997 % 3 == 0, not a calibration job: 2997 % 7 == 1)
    assert finishes == sorted(finishes, reverse=True) and finishes[0] == 2997 + 50.0
    assert all(int(f - 50) % 3 == 0 and int(f - 50) % 7 != 0 for f in finishes)


def test_status_session_count_drives_from_job_status(conn):
    """status-sessions: the status line's per-endpoint session count (status._SESSIONS_SQL,
    queue.occupancy's set restated and grouped by endpoint name) reads like the queue's own
    live reads: from ``jobs.status IN ('queued','running')`` through ``jobs_status_finished_at``,
    queue_entries by its primary key, never ``SCAN q`` and never ``SCAN j``, after ANALYZE over
    20k finished entries. It answers the one admitted running session."""
    from localagents import status

    _queue_history(conn)
    plan = _plan(conn, status._SESSIONS_SQL, (0.0,))
    assert any("SEARCH j USING INDEX jobs_status_finished_at (status=?)" in d for d in plan), plan
    assert any("SEARCH q USING INDEX sqlite_autoindex_queue_entries_1 (job_id=?)" in d for d in plan), plan
    assert not any(d.startswith("SCAN q") or d.startswith("SCAN j") for d in plan), plan
    assert [tuple(r) for r in conn.execute(status._SESSIONS_SQL, (0.0,))] == [("e", 1)]


def _sample_history(c, finished=20_000):
    """``finished`` jobs on one endpoint and one model, each with its speed sample, then
    ANALYZE: the history where a walk of jobs_endpoint_id or jobs_model_id is every sample the
    endpoint ever wrote."""
    eid = db.lookup_id(c, "endpoints", name="e", base_url="http://e", backend="llama.cpp", host="e")
    mid = db.lookup_id(c, "models", served_id="m")
    c.execute("BEGIN")
    for i in range(finished):
        c.execute("INSERT INTO jobs (id, endpoint_id, model_id, status, created_at, started_at,"
                  " finished_at, updated) VALUES (?, ?, ?, 'succeeded', ?, ?, ?, ?)",
                  (f"h{i}", eid, mid, i, i, i + 1, i + 1))
        c.execute("INSERT INTO speed_samples (job_id, endpoint_id, sessions, generate_tps, at)"
                  " VALUES (?, ?, 1, 50.0, ?)", (f"h{i}", eid, i + 1))
    c.execute("COMMIT")
    c.execute("ANALYZE")
    return eid, mid


def test_curve_fold_reads_drive_from_the_time_indexes(conn):
    """curve-refine: the fold's sample read (capacity._RECENT_SESSIONS_SQL and
    capacity._RECENT_SAMPLE_SQL) seeks ``jobs_created_at`` over the window and joins each sample
    by its primary key. The distinct-concurrency statement dedupes the window's sessions in a
    temp B-tree (one key per concurrency, not one row per sample); the per-concurrency statement
    is served by the index's own ``created_at`` order, so its LIMIT stops the walk with no sort.
    The speed sample's occupancy read (feedback._RUN_NEIGHBOURS_SQL) seeks ``jobs_finished_at``
    (the not-finished and the finished-since-the-run-began, ``jobs_overlapping``'s OR). None
    walks jobs_endpoint_id or jobs_model_id (the endpoint's whole history) nor scans a table,
    after ANALYZE over 20k sampled jobs on one endpoint and model."""
    from localagents.router import capacity, feedback

    eid, mid = _sample_history(conn)
    seen = _plan(conn, capacity._RECENT_SESSIONS_SQL, (19_000.0, mid, eid))
    assert any("SEARCH j USING INDEX jobs_created_at (created_at>?)" in d for d in seen), seen
    assert any("SEARCH s USING INDEX sqlite_autoindex_speed_samples_1 (job_id=?)" in d
               for d in seen), seen
    assert any("TEMP B-TREE FOR DISTINCT" in d for d in seen), seen
    fold = _plan(conn, capacity._RECENT_SAMPLE_SQL, (19_000.0, mid, eid, 1, 20))
    assert any("SEARCH j USING INDEX jobs_created_at (created_at>?)" in d for d in fold), fold
    assert any("SEARCH s USING INDEX sqlite_autoindex_speed_samples_1 (job_id=?)" in d
               for d in fold), fold
    assert not any("TEMP B-TREE" in d for d in fold), fold
    occupancy = _plan(conn, feedback._RUN_NEIGHBOURS_SQL, (19_500.0, 19_000.0, eid, "x"))
    assert any("SEARCH jobs USING INDEX jobs_finished_at (finished_at>?)" in d
               for d in occupancy), occupancy
    for plan in (seen, fold, occupancy):
        assert not any(d.startswith("SCAN") or "jobs_endpoint_id" in d or "jobs_model_id" in d
                       for d in plan), plan
    # and they answer: the window's newest 20 at concurrency 1; the one job inside the run
    assert len(capacity.recent_samples(conn, eid, mid, 20_000.0)) == capacity.SAMPLES_PER_POINT
    assert feedback.run_occupancy(conn, "x", eid, 19_000.0, 19_001.0) == 2


def test_tool_mix_reads_one_jobs_calls_by_the_job_id_index(conn):
    """read share: derive.tool_mix's one statement (derive._TOOL_MIX_SQL) seeks
    ``tool_calls_job_id_t`` for the job's rows; list_jobs runs it once per summary (50), the
    monitor's /api/jobs up to read.JOBS_LIMIT times, so a scan of the table would grow with
    the whole history."""
    from localagents import derive

    plan = _plan(conn, derive._TOOL_MIX_SQL, ("j1",))
    assert plan == ["SEARCH tool_calls USING INDEX tool_calls_job_id_t (job_id=?)"], plan


def test_last_named_backend_walks_the_endpoint_rows_and_probes_endpoint_t(conn):
    """db.last_named_backend: the candidate endpoints rows are sought on the
    endpoints key (name, base_url), and each row's newest probe is one backwards walk of
    probes_endpoint_t (LIMIT 1, t then id), as is the test that the row holds a probe at all —
    never a scan of probes."""
    plan = _plan(conn, db._LAST_NAMED_BACKEND_SQL, ("ai2", "http://10.0.0.60:8080", "ai2"))
    assert any("SEARCH e USING COVERING INDEX sqlite_autoindex_endpoints_1 (name=? AND base_url=?)" in d
               for d in plan), plan
    # SQLite 3.50 and later label the EXISTS subquery's walk "SEARCH p EXISTS USING ..." (seen on
    # CI's Python 3.13, 2026-12-29); older ones print the same walk without the word.
    walks = [d for d in plan
             if d.replace("SEARCH p EXISTS ", "SEARCH p ").count(
                 "SEARCH p USING COVERING INDEX probes_endpoint_t (endpoint_id=?)")]
    assert len(walks) == 3, plan
    assert not any(d.startswith("SCAN") for d in plan), plan


@pytest.mark.parametrize("analyze", [False, True], ids=["fresh", "analyzed"])
def test_calibration_state_walks_the_jobs_since_the_run_newest_first(conn, analyze):
    """calibration_state's newest calibration job of a row: a range of ``jobs_created_at`` from
    the newest back to the run's start, with no sort and no scan. The monitor asks it
    once per snapshot for each row with a run marked running, and a crashed run keeps that mark."""
    from localagents.hub import calibration_state

    if analyze:
        conn.execute("ANALYZE")
    plan = _plan(conn, calibration_state._NEWEST_JOB_SERVER_SQL, (150.0, "ep", "served"))
    assert "SEARCH j USING INDEX jobs_created_at (created_at>?)" in plan, plan
    assert not any(d.startswith("SCAN") or "TEMP B-TREE" in d for d in plan), plan
