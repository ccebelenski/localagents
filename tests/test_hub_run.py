"""Story 7.9b: ``begin``, ``finish`` and ``close`` (hub/run.py, spec "Settled by the design
review", 18) — the ending steps the runner performed on the live record itself, now the hub's.

Every test runs over a real ``JobStore`` job (conftest redirects the state), because the acts'
whole promise is about the record and the row: ``begin`` turns the row ``running`` before its
first suspension and keeps the counters for ``finish``; ``finish`` judges the diff facts
through ``feedback.on_finish`` and never raises; ``close`` performs the tail in the order the
runner wrote it — transcript row, done event, row write — and never raises either, so nothing
in the ending strands a job. The Hub acts' data-only round trip is pinned beside the other
acts, at the bottom of this file."""

import asyncio
import contextlib
import json
from pathlib import Path

import pytest

from localagents import jobs
from localagents.hub import core, run, settle
from localagents.registry import Endpoint, Resolution


@pytest.fixture
def hub_store():
    """A real store on this test's redirected database, as tests/test_hub_report.py builds one."""
    store = jobs.JobStore()
    yield store
    store.close()


def _new_job(store, **kw):
    kw.setdefault("task", "the brief")
    kw.setdefault("model", "served-model")
    kw.setdefault("endpoint", "llamacpp")
    kw.setdefault("base_url", "http://x:8080")
    kw.setdefault("cwd", "/tmp")
    kw.setdefault("run_cwd", "/tmp")
    kw.setdefault("isolation", "none")
    kw.setdefault("backend", "llama.cpp")
    kw.setdefault("host", "local")
    job = store.new(**kw)
    # what hub/run.py reads off the live record: the submit act keeps _session, wait_turn the
    # _resolution; a test's job is handed the two facts the acts ask the record for
    job._session = {"probe_timeout_s": 1.0}
    job._resolution = Resolution(Endpoint(name="llamacpp", base_url="http://x:8080",
                                          backend="llama.cpp"), "served-model")
    return job


def _row(store, jid):
    return store.conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()


def _transcript(job):
    p = Path(job.log_dir) / "transcript.txt"
    return p.read_text() if p.exists() else ""


# --- begin ---------------------------------------------------------------------------------------


def test_begin_turns_the_row_running_then_reads_the_counters(hub_store, monkeypatch):
    """The runner's first lines today, in order: the status write lands before the metrics
    read (``sessions_at_start`` counted this job's own running row), and the counters ride the
    live record for ``finish``'s delta. The answer is the started_at the wording reads."""
    job = _new_job(hub_store)
    seen = {}

    async def fake_metrics(ep, timeout_s):
        seen["endpoint"] = ep.name
        seen["timeout_s"] = timeout_s
        seen["status_at_read"] = job.status  # the row write came first
        seen["started_at"] = job.started_at
        return {"generated_tokens": 10.0}

    monkeypatch.setattr(run, "fetch_metrics", fake_metrics)
    out = asyncio.run(run.begin(job))
    assert out == {"started_at": job.started_at} and job.started_at is not None
    assert seen == {"endpoint": "llamacpp", "timeout_s": 1.0,
                    "status_at_read": "running", "started_at": job.started_at}
    assert job.status == "running"
    row = _row(hub_store, job.id)
    assert row["status"] == "running" and row["started_at"] == pytest.approx(job.started_at)
    assert job._metrics_before == {"generated_tokens": 10.0}


def test_begin_raises_what_the_metrics_read_raises(hub_store, monkeypatch):
    """The runner's ``try`` turns this into a failed job, as the same read did inside it
    before the move — ``begin`` itself must not swallow it."""

    async def boom(ep, timeout_s):
        raise RuntimeError("endpoint down")

    monkeypatch.setattr(run, "fetch_metrics", boom)
    job = _new_job(hub_store)
    with pytest.raises(RuntimeError, match="endpoint down"):
        asyncio.run(run.begin(job))
    assert job.status == "running"  # the runner's except makes it terminal, not begin


# --- finish --------------------------------------------------------------------------------------


def test_finish_writes_the_gates_for_each_of_the_four_diff_shapes(hub_store):
    """The facts the runner read from its own tree judge exactly as ``feedback.on_finish``
    judges them (the module's own; here: the delegation and its lines). The no-tree shape,
    unread, names-with-text, names-with-size (design review 18)."""
    job = _new_job(hub_store)
    job.status, job.session_id = "succeeded", "sess-1"  # _is_evidence's two facts

    asyncio.run(run.finish(job, None))
    assert _row(hub_store, job.id)["gates"] is not None
    assert "[feedback-error]" not in _transcript(job)

    asyncio.run(run.finish(job, {"unread": True}))
    assert "the worktree diff could not be read; its gates are null" in _transcript(job)

    asyncio.run(run.finish(job, {"names": ["a.py"], "text": ""}))
    assert "[gates] " in _transcript(job)

    asyncio.run(run.finish(job, {"names": ["a.py"], "size": 9_000_000}))
    assert "over the limit" in _transcript(job)
    assert json.loads(_row(hub_store, job.id)["gates"]) == job.gates


def test_finish_writes_the_metrics_delta_with_the_probe(hub_store, monkeypatch):
    """The delta is computed from the counters ``begin`` kept, at the probe timeout off
    ``job._session``, and the ``[metrics]`` line is the runner's own wording."""
    job = _new_job(hub_store)
    job._metrics_before = {"generated_tokens": 10.0, "generated_seconds": 1.0, "prompt_tokens": 5.0}

    async def fake_metrics(ep, timeout_s):
        assert timeout_s == 1.0
        return {"generated_tokens": 30.0, "generated_seconds": 2.0, "prompt_tokens": 15.0}

    monkeypatch.setattr(run, "fetch_metrics", fake_metrics)
    asyncio.run(run.finish(job, None))
    assert job.metrics is not None
    assert job.metrics["generated_tokens"] == pytest.approx(20.0)
    assert "[metrics] " in _transcript(job)


def test_finish_survives_a_raising_metrics_read(hub_store, monkeypatch):
    """Today's guard, moved whole: the delta fails as one ``[metrics-error]`` line, metrics
    go None, and the feedback half still runs (a KeyError there once stranded a job)."""
    job = _new_job(hub_store)
    job._metrics_before = {"generated_tokens": 1.0}
    called = {}

    async def boom(ep, timeout_s):
        raise KeyError("generated_seconds")

    async def fake_on_finish(j, res, diff=None):
        called["yes"] = True

    monkeypatch.setattr(run, "fetch_metrics", boom)
    monkeypatch.setattr(run.feedback, "on_finish", fake_on_finish)
    asyncio.run(run.finish(job, None))  # never raises
    assert job.metrics is None and called.get("yes") is True
    assert "[metrics-error] KeyError" in _transcript(job)


def test_finish_never_raises_past_its_outer_guard(hub_store, monkeypatch):
    """The promise itself: anything escaping the two halves is one ``[finish-error]`` line
    (the metrics half keeps its own guard; this catches the unexpected — here an
    ``on_finish`` patched to fail around its own)."""
    job = _new_job(hub_store)

    async def boom(*a, **kw):
        raise RuntimeError("the judge itself died")

    monkeypatch.setattr(run.feedback, "on_finish", boom)
    asyncio.run(run.finish(job, None))  # never raises
    assert "[finish-error] RuntimeError: the judge itself died" in _transcript(job)


# --- close ---------------------------------------------------------------------------------------


def test_close_writes_the_tree_record_then_the_transcript_row_then_the_done_event_then_the_row(
        hub_store, monkeypatch):
    """The tail's order, pinned by recording the calls (spec design review 18; the reason is
    ``hub/waits.py``'s comment: a terminal row means the transcript row exists and the finish
    step's lines are in it). The worktree's final record is written first, so the tree's
    finish lines and its record are in the row the settle copies."""
    job = _new_job(hub_store)
    job.status, job.finished_at = "succeeded", 2.0
    order = []
    monkeypatch.setattr(job, "record_transcript", lambda: order.append("transcript"))
    monkeypatch.setattr(job._done, "set", lambda: order.append("done"))
    monkeypatch.setattr(job, "changed", lambda: order.append("changed"))
    wt = {"repo": "/r", "root": "/wt", "branch": "b", "base": "abc", "kept": True}
    run.close(job, {"worktree": wt})
    assert order == ["transcript", "done", "changed"]
    assert job.worktree == wt


def test_close_copies_the_ending_tree_and_leaves_the_record_s_own_when_none(hub_store):
    """The live record's worktree becomes a copy of the ending's, never the session's own
    dict; ``None`` (the job had no tree, or the finish ran on nothing) leaves whatever the
    record holds — a resume's earlier tree, or the make-cancel's record — untouched."""
    ending = {"repo": "/r", "root": "/wt", "branch": "b", "base": "abc", "kept": False,
              "note": "no changes; worktree removed"}
    job = _new_job(hub_store)
    run.close(job, {"worktree": ending})
    assert job.worktree == ending and job.worktree is not ending
    job.worktree["kept"] = True  # mutating the record now touches no one else's dict
    assert ending["kept"] is False

    own = {"repo": "/r", "root": "/wt", "branch": "b", "base": "abc"}
    other = _new_job(hub_store)
    other.worktree = own
    run.close(other, {"worktree": None})
    assert other.worktree is own  # None touches no field of the record


def test_close_sets_the_done_event_even_when_both_row_writes_fail(hub_store):
    """The never-strand promise over the two writes of the tail: with a broken database the
    transcript row and the row write both fail into their own ``[db-error]`` lines (the
    ``Job`` methods' rule, unchanged by the move), the finish's record still lands, and the
    done event is set — no waiter runs to its timeout over a job that is over."""
    job = _new_job(hub_store)
    job.status = "failed"
    job.log_text("[assistant] there is a transcript to record")  # file present: the row copy tries
    hub_store.conn.close()  # every write from here on fails
    run.close(job, {"worktree": {"repo": "/r", "root": "/wt", "branch": "b", "base": "a",
                                 "kept": True}})
    assert job._done.is_set()
    t = _transcript(job)
    assert "[db-error] transcript" in t and "[db-error] job row update" in t
    assert job.worktree["kept"] is True  # the ending's record does not need the database


def test_close_sets_the_done_event_even_when_the_row_write_fails(hub_store, monkeypatch):
    """Same promise on the last write: the event is set before it, and the failure is a line,
    never a raise past the runner's finally."""
    job = _new_job(hub_store)
    job.status = "succeeded"

    def boom():
        raise RuntimeError("the row write died")

    monkeypatch.setattr(job, "changed", boom)
    run.close(job, {"worktree": None})
    assert job._done.is_set()
    assert "[close-error] RuntimeError: the row write died" in _transcript(job)


def test_close_end_a_turn_that_was_not_granted_and_keeps_a_granted_one(hub_store):
    """The one settle's rule (``hub/settle.py``): the runner's job arrived through a granted
    turn and stays granted; a hand-built one with an open turn ends, as every settle does."""
    job = _new_job(hub_store)
    job._turn = "granted"
    run.close(job, {"worktree": None})
    assert job._turn == "granted"

    other = _new_job(hub_store)
    run.close(other, {"worktree": None})
    assert other._turn == "ended"


# --- settle: the done event is set on every path out (the race review's finding, story 7.9c) ------


def test_settle_sets_the_done_event_when_the_transcript_row_raises(hub_store, monkeypatch):
    """Rule: the done event is set on every path out of ``settle``. ``record_transcript``
    reports its failures through ``Job._log_safe``, whose fallback print was the unguarded
    last step: with the database locked, the transcript file unwritable and stderr a closed
    pipe (the probe t/review79b-opus/p7_stderr.py), the print raised, ``record_transcript``
    raised with it, and the event never arrived — every waiter ran to its timeout over a job
    that was over. The exception may still propagate after the event (the callers: ``close``
    turns it into a line, the dispatch ones log it); this pins the event, either way."""
    job = _new_job(hub_store)

    def dying():
        raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(job, "record_transcript", dying)
    with contextlib.suppress(BrokenPipeError):
        settle.settle(job, transcript=True)
    assert job._done.is_set()
    assert job._turn == "ended"  # the turn was still ended ahead of the failing write


# --- the Hub acts, data-only round trips (the boundary test, 3) -----------------------------------


def test_the_three_ending_acts_land_through_the_data_only_wrapper(hub_store, monkeypatch):
    """One test per act beside the store, like ``test_report_act_lands_on_the_live_record``:
    the arguments and returns round-trip as plain data and land where the bodies put them."""
    hub = core.Hub(lambda: hub_store)
    mine = _new_job(hub_store)
    monkeypatch.setattr(run, "fetch_metrics",
                        lambda *a, **kw: asyncio.sleep(0, result={"generated_tokens": 1.0}))

    out = asyncio.run(hub.begin(mine.id))
    assert out == {"started_at": mine.started_at}  # the round-tripped return
    assert _row(hub_store, mine.id)["status"] == "running"
    assert mine._metrics_before == {"generated_tokens": 1.0}

    mine.session_id = "sess-1"  # the session began: the job is evidence about its row
    asyncio.run(hub.finish(mine.id, {"names": ["a.py"], "size": 10}))
    assert "over the limit" in _transcript(mine)  # the diff dict arrived as plain data

    hub.close(mine.id, {"worktree": {"repo": "/r", "root": "/wt", "branch": "b", "base": "abc",
                                     "kept": True},
                        "status": "succeeded", "error": None, "finished_at": 9.0})
    assert mine.worktree["kept"] is True and mine._done.is_set()
    assert _row(hub_store, mine.id)["status"] == "succeeded"  # the ending's decision, in the row

    with pytest.raises(KeyError, match="unknown job"):  # the store's own answer, like report's
        asyncio.run(hub.begin("nosuchid"))


# --- close carries the runner's decision (the Opus race review of 7.9b, D1) -----------------------


def test_close_applies_the_ending_s_decision_to_a_record_the_ended_event_never_reached(hub_store):
    """Rule: the last act alone ends a job. A record still ``running`` at ``close`` (the
    ``ended`` report was lost) takes the status, error and finish time from the ending, and
    the row is terminal."""
    job = _new_job(hub_store)
    job.status, job.result = "running", "answered"
    run.close(job, {"worktree": None, "status": "succeeded", "error": None, "finished_at": 7.0})
    row = _row(hub_store, job.id)
    assert (row["status"], row["error"], row["finished_at"]) == ("succeeded", None, 7.0)
    assert job._done.is_set()


def test_close_never_leaves_a_job_running_over_an_ending_that_names_no_terminal_status(hub_store):
    """A caller's bug in the ending (a missing or non-terminal status) must not strand the
    job either: the record ends ``failed`` and says why."""
    for ending in ({"worktree": None}, {"worktree": None, "status": "running", "error": None,
                                         "finished_at": 1.0}):
        job = _new_job(hub_store)
        job.status = "running"
        run.close(job, ending)
        row = _row(hub_store, job.id)
        assert row["status"] == "failed" and row["finished_at"] is not None
        assert "without one of its ending statuses" in row["error"]
        assert job._done.is_set()


def test_close_without_a_status_keeps_a_record_that_is_already_terminal(hub_store):
    """An ending that names no status leaves a decision the ``ended`` event already
    delivered as it stands."""
    job = _new_job(hub_store)
    job.status, job.error, job.finished_at = "timeout", "exceeded timeout of 5s", 3.0
    run.close(job, {"worktree": None})
    row = _row(hub_store, job.id)
    assert (row["status"], row["error"], row["finished_at"]) == ("timeout", "exceeded timeout of 5s", 3.0)


def test_close_ends_the_job_over_an_ending_that_is_not_a_mapping(hub_store):
    """Rule: ``close`` ends the job whatever it is handed (review of the fold: an ending of
    None or a list raised inside the decision, and the row stayed ``running`` with the done
    event set)."""
    for ending in (None, ["succeeded"]):
        job = _new_job(hub_store)
        job.status = "running"
        run.close(job, ending)
        row = _row(hub_store, job.id)
        assert row["status"] == "failed" and row["finished_at"] is not None
        assert job._done.is_set()
