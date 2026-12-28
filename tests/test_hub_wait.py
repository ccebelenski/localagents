"""Epic 7, story 7.4b: the ``wait`` act of the hub, over a real store.

The full replies of the wait tools stay pinned where they always were (tests/test_server.py,
tests/test_summary_db.py, tests/test_database_error_paths.py, tests/test_wait_cap.py — they
run through the act now and did not change); this file pins the ACT: every case of its own
answer over a real store, the sink's two forms, the cancel, and the data check with a real
callable as ``progress``.

``jobs.PROGRESS_INTERVAL_S``, the hub's ``FOREIGN_POLL_S``/``FOREIGN_SWEEP_S`` and
``jobs.SETTLE_BACKSTOP_S`` are shortened per test (the fixture) so none of them waits more
than a second (brief rule: a test over 5 s is a defect in the test).
"""

import asyncio
import time

import pytest

from localagents import db, jobs
from localagents.hub import core, waits


@pytest.fixture
def hub_store(monkeypatch):
    """A real store on this test's redirected database (conftest); the act reads it through a
    Hub the way the tools do. The four waiting clocks shortened for the whole file."""
    monkeypatch.setattr(jobs, "PROGRESS_INTERVAL_S", 0.02)
    monkeypatch.setattr(jobs, "SETTLE_BACKSTOP_S", 0.05)
    monkeypatch.setattr(waits, "FOREIGN_POLL_S", 0.02)
    monkeypatch.setattr(waits, "FOREIGN_SWEEP_S", 0.05)
    store = jobs.JobStore()
    yield store
    store.close()


def _hub(store):
    return core.Hub(lambda: store)  # store_of read at call time, as server's lambda reads its global


def _new(store, **kw):
    kw.setdefault("task", "the brief")
    kw.setdefault("model", "served-model")
    kw.setdefault("endpoint", "llamacpp")
    kw.setdefault("base_url", "http://x:8080")
    kw.setdefault("cwd", "/tmp")
    kw.setdefault("run_cwd", "/tmp")
    kw.setdefault("isolation", "none")
    kw.setdefault("backend", "llama.cpp")
    kw.setdefault("host", "local")
    return store.new(**kw)


def _settle(store, job, status="succeeded", result="the result"):
    """As run_job leaves a job: final status, final row, finally done."""
    job.status, job.result, job.finished_at = status, result, time.time()
    job._done.set()
    job.changed()


def _make_foreign(store, job):
    """This process forgets the job, its row stays: what another process's job looks like here."""
    del store.jobs[job.id]
    return job


class _Sink:
    """Collects the hub's progress calls: (value, total, text) triples."""

    def __init__(self):
        self.calls = []

    async def __call__(self, value, total, text):
        self.calls.append((value, total, text))


# ---------------------------------------------------------------- the entries

def test_act_one_own_settled_job(hub_store):
    mine = _new(hub_store)
    _settle(hub_store, mine)
    out = asyncio.run(_hub(hub_store).wait([mine.id], 5))
    assert out["jobs"] == [{"id": mine.id, "settled": True, "record": out["jobs"][0]["record"]}]
    rec = out["jobs"][0]["record"]
    assert rec["id"] == mine.id and rec["status"] == "succeeded" and rec["result"] == "the result"


def test_act_one_own_running_job_at_the_cap(hub_store):
    """A job whose session is genuinely still working comes back at the cap unsettled, with
    the four-key record and no summary built for it (test_wait_jobs_running_elapsed_does_not_build_a_summary
    pins the same rule tool-side)."""
    mine = _new(hub_store)
    mine.status, mine.started_at = "running", time.time() - 5
    mine.changed()
    out = asyncio.run(_hub(hub_store).wait([mine.id], 0.05))
    entry = out["jobs"][0]
    assert entry["id"] == mine.id and entry["settled"] is False
    assert set(entry["record"]) == {"id", "status", "elapsed_s", "num_turns"}
    assert entry["record"]["status"] == "running" and entry["record"]["elapsed_s"] >= 5


def test_act_another_processs_terminal_row(hub_store):
    theirs = _make_foreign(hub_store, _new(hub_store))
    theirs.status = "succeeded"
    theirs.changed()
    with db.immediate(hub_store.conn):
        hub_store.conn.execute("UPDATE jobs SET status = 'succeeded', result = 'their result'"
                               " WHERE id = ?", (theirs.id,))
    out = asyncio.run(_hub(hub_store).wait([theirs.id], 5))
    entry = out["jobs"][0]
    assert entry["settled"] is True
    assert entry["record"]["result"] == "their result"  # the full row record, as job_record builds it


def test_act_another_processs_running_row_at_the_cap(hub_store):
    theirs = _make_foreign(hub_store, _new(hub_store))
    theirs.status, theirs.started_at = "running", time.time() - 5
    theirs.changed()
    t0 = time.monotonic()
    out = asyncio.run(_hub(hub_store).wait([theirs.id], 0.1))
    assert time.monotonic() - t0 < 1.0  # the cap, not a settle hold
    entry = out["jobs"][0]
    assert entry["settled"] is False
    assert set(entry["record"]) == {"id", "status", "elapsed_s", "num_turns"}
    assert entry["record"]["status"] == "running"


def test_act_mix_mode_any_the_foreign_row_turns_terminal_first(hub_store):
    """mode="any": the first job over ends the call; both kinds mix in one call, the entries
    come back in the order given (an id given twice once), settled tells which is which."""
    mine = _new(hub_store)
    mine.status, mine.started_at = "running", time.time() - 5
    mine.changed()
    theirs = _make_foreign(hub_store, _new(hub_store))
    theirs.status, theirs.started_at = "running", time.time() - 5
    theirs.changed()

    async def run():
        task = asyncio.create_task(
            _hub(hub_store).wait([mine.id, theirs.id, mine.id], 30, mode="any"))
        await asyncio.sleep(0.1)
        with db.immediate(hub_store.conn):
            hub_store.conn.execute("UPDATE jobs SET status = 'succeeded', result = 'theirs'"
                                   " WHERE id = ?", (theirs.id,))
        return await task

    t0 = time.monotonic()
    out = asyncio.run(run())
    assert time.monotonic() - t0 < 1.0  # the first finish, not the cap
    assert [(e["id"], e["settled"]) for e in out["jobs"]] == [(mine.id, False), (theirs.id, True)]


def test_act_unknown_id_among_known_ones_refuses_before_any_waiting(hub_store, monkeypatch):
    """The pre-check answers unknown_job with store.get's message before a single wait is
    started: every wait entry point records, and none of them ran."""
    mine = _new(hub_store)
    mine.status = "running"
    mine.changed()
    theirs = _make_foreign(hub_store, _new(hub_store))
    started = []

    async def no_wait(*a, **kw):
        started.append(a)

    monkeypatch.setattr(jobs.JobStore, "wait", no_wait)
    monkeypatch.setattr(jobs.JobStore, "wait_many", no_wait)
    monkeypatch.setattr(waits, "_wait_foreign", no_wait)
    out = asyncio.run(_hub(hub_store).wait([mine.id, theirs.id, "no-such-id"], 30))
    assert out["error"] == "unknown_job" and "no-such-id" in out["message"]
    assert started == [], f"a wait started although the id check must refuse first: {started}"


def test_act_row_deleted_mid_wait_answers_unknown_job(hub_store):
    theirs = _make_foreign(hub_store, _new(hub_store))
    theirs.status, theirs.started_at = "running", time.time() - 5
    theirs.changed()

    async def run():
        task = asyncio.create_task(_hub(hub_store).wait([theirs.id], 30, mode="any"))
        await asyncio.sleep(0.1)
        with db.immediate(hub_store.conn):
            hub_store.conn.execute("DELETE FROM jobs WHERE id = ?", (theirs.id,))
        return await task

    out = asyncio.run(run())
    assert out == {"error": "unknown_job", "message": f"unknown job '{theirs.id}'"}


# ---------------------------------------------------------------- the sink

def test_act_form_job_sink_gets_the_one_job_line(hub_store):
    mine = _new(hub_store)
    mine.status, mine.started_at = "running", time.time() - 3
    mine.changed()
    sink = _Sink()
    asyncio.run(_hub(hub_store).wait([mine.id], 0.1, "all", sink, form="job"))
    assert sink.calls, "the one-job wait reported nothing"
    assert all(total is None for _, total, _ in sink.calls), sink.calls
    assert all(isinstance(value, int) for value, _, _ in sink.calls), sink.calls
    assert all(text.startswith("running: ") and " turns" in text for _, _, text in sink.calls), sink.calls


def test_act_form_jobs_sink_gets_the_done_count_line(hub_store):
    mine = _new(hub_store)
    mine.status, mine.started_at = "running", time.time() - 3
    mine.changed()
    theirs = _make_foreign(hub_store, _new(hub_store))
    theirs.status, theirs.started_at = "running", time.time() - 3
    theirs.changed()

    sink = _Sink()

    async def run():
        task = asyncio.create_task(_hub(hub_store).wait([mine.id, theirs.id], 0.3, progress=sink))
        await asyncio.sleep(0.15)
        with db.immediate(hub_store.conn):
            hub_store.conn.execute("UPDATE jobs SET status = 'succeeded' WHERE id = ?", (theirs.id,))
        return await task

    asyncio.run(run())  # raises if the act did not finish on its own
    assert sink.calls, "the many-jobs wait reported nothing"
    assert all(total == 2 for _, total, _ in sink.calls), sink.calls  # the ids, after dedup
    values = [v for v, _, _ in sink.calls]
    assert values == sorted(values) and values[0] == 0 and values[-1] == 1, values  # never down
    assert sink.calls[0][2].startswith(f"0/2 done; {mine.id}: running ")


def test_act_a_failing_sink_does_not_break_the_wait(hub_store):
    mine = _new(hub_store)
    mine.status, mine.started_at = "running", time.time() - 3
    mine.changed()
    calls = {"n": 0}

    async def angry(value, total, text):
        calls["n"] += 1
        raise RuntimeError("client without progress support")

    out = asyncio.run(_hub(hub_store).wait([mine.id], 0.1, "all", angry))
    assert calls["n"] > 0, "the sink was never called: the test would pass in silence"
    assert out["jobs"][0]["settled"] is False and out["jobs"][0]["id"] == mine.id


# ---------------------------------------------------------------- the cancel

def test_a_cancelled_wait_act_leaves_no_task_of_its_own(hub_store):
    """task.cancel() during the act: every wait is cancelled and awaited to the end (the
    review of 1.10, D1 rule), so nothing outlives the call — asyncio.all_tasks() before the
    act and after its cancel say so."""
    mine = _new(hub_store)
    mine.status, mine.started_at = "running", time.time() - 5
    mine.changed()
    theirs = _make_foreign(hub_store, _new(hub_store))
    theirs.status, theirs.started_at = "running", time.time() - 5
    theirs.changed()

    def _others():
        cur = asyncio.current_task()
        return [t for t in asyncio.all_tasks() if t is not cur]

    async def run():
        assert _others() == []  # before
        task = asyncio.create_task(_hub(hub_store).wait([mine.id, theirs.id], 30, progress=_Sink()))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return _others(), len(mine._done._waiters or ())

    left, waiters = asyncio.run(run())
    assert left == [] and waiters == 0


# ---------------------------------------------------------------- the data check

def test_act_under_check_data_with_a_real_callable_progress(hub_store, monkeypatch):
    """The passthrough's whole point at the act level: with the check ON, a real callable as
    progress is not lost to the JSON round trip and does not raise either — the other
    arguments are still checked (job_ids round-trips; an unpicklable one still would raise)."""
    monkeypatch.setattr(core, "CHECK_DATA", True)
    mine = _new(hub_store)
    mine.status, mine.started_at = "running", time.time() - 3
    mine.changed()
    sink = _Sink()
    out = asyncio.run(_hub(hub_store).wait([mine.id], 0.1, "all", sink, form="job"))
    assert out["jobs"][0]["id"] == mine.id
    assert sink.calls, "the sink did not survive the round trip"


def test_act_form_job_answers_the_full_record_on_every_path(hub_store):
    """Review of 7.5 (DeepSeek, probe 4): mode "any" with the one-job form raised TypeError on
    this process's job (its wait returns a Job, which the any-mode test could not read) and
    gave a cancelled wait's job the four-key record. No tool passes the pair; the act's own
    rule still holds. RULE: form "job" carries the full record for every id, on every path."""
    mine = _new(hub_store)
    _settle(hub_store, mine)
    theirs = _make_foreign(hub_store, _new(hub_store))
    theirs.status, theirs.started_at = "running", time.time() - 5
    theirs.changed()
    out = asyncio.run(_hub(hub_store).wait([mine.id, theirs.id], 5, mode="any", form="job"))
    first, second = out["jobs"]
    assert first["settled"] is True and "model" in first["record"]
    assert second["settled"] is False and second["record"]["status"] == "running"
    assert "model" in second["record"]  # the full record, though its wait was cancelled


# ---------------------------------------------------------------- the wait_admitted act (7.10a)

def test_act_wait_admitted_waits_through_the_queue_and_answers_true(hub_store):
    """The calibration path (spec design review 19, "Waiting for admission"): the act holds
    the queue phase — it is not done while a session still stands ahead — and answers the
    admission when it comes."""
    mine = _new(hub_store)  # queued, turn pending: in jobs.in_queue's sense

    async def run():
        task = asyncio.create_task(_hub(hub_store).wait_admitted(mine.id))
        await asyncio.sleep(0.05)
        assert not task.done(), "the act returned before the job admitted"
        mine._admitted.set()
        return await task

    assert asyncio.run(run()) == {"admitted": True}


def test_act_wait_admitted_false_when_a_queued_job_leaves_the_queue(hub_store):
    """A job that leaves the queue without a session ends the wait at once: dropped and
    settled (``hub.turn_over``'s net), it was never admitted."""
    mine = _new(hub_store)

    async def run():
        task = asyncio.create_task(_hub(hub_store).wait_admitted(mine.id))
        await asyncio.sleep(0.05)
        mine.status, mine.finished_at = "dropped", time.time()
        mine._done.set()
        mine.changed()
        return await task

    assert asyncio.run(run()) == {"admitted": False}


def test_act_wait_admitted_unknown_id_raises_the_store_key_error(hub_store):
    """The store's own ``KeyError``, like ``report``'s (spec design review 19): a caller's
    bug stays a raise, never a reply dict."""
    with pytest.raises(KeyError, match="unknown job"):
        asyncio.run(_hub(hub_store).wait_admitted("nosuchid"))


def test_act_wait_admitted_under_check_data_round_trips(hub_store, monkeypatch):
    """The data check at the act level (the conftest switch is on suite-wide; pinned here
    too, the way the boundary test's are): the reply is one plain bool, and the round trip
    changes nothing a caller could notice."""
    monkeypatch.setattr(core, "CHECK_DATA", True)
    mine = _new(hub_store)
    mine._admitted.set()
    out = asyncio.run(_hub(hub_store).wait_admitted(mine.id))
    assert out == {"admitted": True}
    assert isinstance(out["admitted"], bool)
