"""Story 7.9b: the ending through the acts (``runner.run_job``, spec "Settled by the design
review", 18).

Two things the move put to the test here, over a real store so the row is a row. First,
the shape design review 18 names for OpenCode's finish: a result the harness assigns
after its last row write still reaches the row — the ending's ``end`` carries the assigned
state to the live record's memory and ``close``, the last writer, puts it in the row (the
flush that did this before the move is gone). Second, the guards around the acts' two
late calls, with fakes: a finish act that raises is one ``[finish-error]`` line and
``close`` still settles the job; a close act that raises is one ``[close-error]`` line
and nothing escapes past the tail — with the decision that belongs to that guard written
out below, next to the never-strand rule it serves. Third, the cancel series: a run parked
at each of the ending's suspension points and cancelled there still reaches its done event
and a terminal row, ``[cancel]`` line and tail order included."""

import asyncio
import threading

from localagents import jobs, runner, tree
from localagents.harnesses import claude_code
from localagents.registry import Defaults, Endpoint, Resolution
from localagents.hub import run as hub_run
from sessions import acts_for, grant_for, hub_facts
from test_worktree import repo  # noqa: F401 -- repo is the worktree tests' real-git-repo fixture


def _setup(monkeypatch, tmp_path, *, isolation="none", cwd=None):
    """A store job with the hub's facts written (``hub_facts``) and the metrics probe
    stilled on its new home; ``isolation``/``cwd`` aim it at a real tree (the diff-read
    cancel needs one, as ``tests/test_worktree.py`` builds one); returns
    (store, job, resolution)."""
    async def no_metrics(*a, **kw):
        return None

    monkeypatch.setattr(hub_run, "fetch_metrics", no_metrics)
    ep = Endpoint(name="e", base_url="http://e:8080", backend="llama.cpp")
    res = Resolution(ep, "served-model")
    store = jobs.JobStore()
    run_dir = str(cwd) if cwd is not None else str(tmp_path)
    job = store.new(task="t", model="served-model", endpoint="e", base_url="http://e:8080",
                    cwd=run_dir, run_cwd=run_dir, isolation=isolation,
                    backend="llama.cpp", host="local")
    hub_facts(job, res)
    return store, job, res


def _grant(job, res, timeout_s=5):
    """The run's grant: the record's own facts with a short session (the relay URL is a
    form — the doubles never open it)."""
    return grant_for(job, Defaults(job_retention_days=0), res, timeout_s=timeout_s,
                     relay_url="http://127.0.0.1:1/job/x")


def _run(store, job, res):
    asyncio.run(runner.run_job(_grant(job, res), acts_for(job)))


def _row(store, jid):
    return store.conn.execute("SELECT status, result, finished_at FROM jobs WHERE id = ?",
                              (jid,)).fetchone()


# --- the late-assigned result (OpenCode's finish, design review 18) ---------------------------------


def test_a_result_assigned_after_the_last_row_write_reaches_the_row(monkeypatch, tmp_path):
    """The harness's last act is an assignment without a ``changed()`` — OpenCode's finish,
    the case named for the flush's replacement: ``end`` carries the assigned state (memory,
    no row write), ``close`` writes the row after it, and the row says ``succeeded`` with
    the result in it. Nothing between them is allowed to write the row in between: close
    is the last writer, so what the record holds at the ending is what the row carries."""

    async def opencode_finish(session, spec):
        session.num_turns = 3
        session.changed()  # the harness's last row write
        session.result = "the late answer"  # assigned after it, no changed()

    monkeypatch.setattr(claude_code, "run", opencode_finish)
    store, job, res = _setup(monkeypatch, tmp_path)
    _run(store, job, res)
    row = _row(store, job.id)
    assert (row["status"], row["result"]) == ("succeeded", "the late answer")
    assert row["finished_at"] is not None


# --- the guards around the late acts, with fakes ----------------------------------------------------


class _DyingFinish:
    """The real acts, with ``finish`` patched to the caller's-bug shape: it raises past
    every guard the hub's own act keeps (tests/test_hub_run.py pins that ``Hub.finish``
    answers every failure with a line and never raises)."""

    def __init__(self, job):
        self.inner = acts_for(job)

    def report(self, events):
        self.inner.report(events)

    async def begin(self):
        return await self.inner.begin()

    async def finish(self, diff):
        raise RuntimeError("the act itself died")

    def close(self, ending):
        self.inner.close(ending)


def test_a_raising_finish_act_is_one_line_and_close_still_settles(monkeypatch, tmp_path):
    """The ending still keeps its promise over a broken finish act: the failure is one
    ``[finish-error]`` transcript line named by ``_to_the_end``, ``close`` runs after it
    and writes the done event and the terminal row, and nothing escapes past run_job.
    The one piece such a caller bug can skip is the tree's finish step, which follows the
    act inside ``_finish`` — a fact worth knowing precisely because the hub's own finish
    cannot raise, so the skip is unreachable through the real interface."""

    async def ok(session, spec):
        session.result = "answered"

    monkeypatch.setattr(claude_code, "run", ok)
    store, job, res = _setup(monkeypatch, tmp_path)
    asyncio.run(runner.run_job(_grant(job, res), _DyingFinish(job)))
    assert job._done.is_set()
    row = _row(store, job.id)
    assert (row["status"], row["result"]) == ("succeeded", "answered")
    assert "[finish-error] RuntimeError: the act itself died" in job.transcript_tail()


class _DyingClose:
    """The real acts, with ``close`` raising — the fake the brief's (d) asks for: the
    promise ``close`` carries (the done event whatever fails inside it) is simply not made."""

    def __init__(self, job):
        self.inner = acts_for(job)

    def report(self, events):
        self.inner.report(events)

    async def begin(self):
        return await self.inner.begin()

    async def finish(self, diff):
        return await self.inner.finish(diff)

    def close(self, ending):
        raise RuntimeError("the close act itself died")


def test_a_raising_close_act_is_one_line_and_never_escapes_the_tail(monkeypatch, tmp_path):
    """The brief's (d), close's guard, and the decision it asks for: the guard is a belt,
    not the promise. ``close`` is the one writer of the done event and the terminal row,
    so an act that raises out of it would strand the job whatever the runner did — which
    is exactly why the never-strand rule lives in ``hub/run.py``'s ``close`` (its try/
    finally chain sets the done event even when both row writes fail, pinned in
    tests/test_hub_run.py): the real act cannot raise. What the runner's guard can do —
    and this pins — is answer the caller's bug the way every other late failure is
    answered: one ``[close-error]`` line, and no exception past the finally, so the
    task's done callback (``hub.turn_over``) still runs. The guard is there because the
    alternative — a bare ``acts.close`` — would turn a caller bug into an exception
    escaping ``run_job``, which no caller of a runner is written to catch."""

    async def ok(session, spec):
        session.result = "answered"

    monkeypatch.setattr(claude_code, "run", ok)
    store, job, res = _setup(monkeypatch, tmp_path)
    asyncio.run(runner.run_job(_grant(job, res), _DyingClose(job)))  # no exception past the tail
    assert "[close-error] RuntimeError: the close act itself died" in job.transcript_tail()
    # what a caller's broken close costs: the done event close would have set (see the
    # docstring — this is why the never-raise proof lives hub-side, not here)
    assert not job._done.is_set()


# --- cancels, in the ending and in begin -----------------------------------------------------------

async def _answers(session, spec):
    """The harness double the cancel tests run: the session itself ends normally (result
    assigned, no row write), so any cancel the test sends lands in the ending."""
    session.result = "answered"


def _park_metrics_on(monkeypatch, call_number, answer):
    """``hub_run.fetch_metrics`` answering `answer`, except its `call_number`-th call, which
    parks the awaiting task between an asyncio.Event pair. Returns (parked, release); both
    are set from the test's own loop."""
    parked, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def metrics(*a, **kw):
        calls.append(1)
        if len(calls) == call_number:
            parked.set()
            await release.wait()
        return answer

    monkeypatch.setattr(hub_run, "fetch_metrics", metrics)
    return parked, release


def _park_in_thread(monkeypatch, module, name):
    """Wrap ``module.name`` — one of the blocking functions the ending runs in a worker
    thread — to signal `parked` (a threading.Event), wait for `release`, then run the real
    one (so the work still happens and the ending still finishes for real). Both events are
    set from the test's own loop; see ``_wait_parked`` for how the loop watches the signal.
    Returns (parked, release)."""
    parked, release = threading.Event(), threading.Event()
    real = getattr(module, name)

    def parked_fn(*a, **kw):
        parked.set()
        release.wait()
        return real(*a, **kw)

    monkeypatch.setattr(module, name, parked_fn)
    return parked, release


async def _wait_parked(parked, timeout_s=5.0):
    """Watch a threading.Event park-signal from the loop without blocking it (the parker is
    a worker thread); loud, not silently late, when the ending never reached the park point."""
    waited = 0.0
    while not parked.is_set() and waited < timeout_s:
        await asyncio.sleep(0.02)
        waited += 0.02
    assert parked.is_set(), "the ending never reached the park point"


def _record_ending_writes(monkeypatch, job, order):
    """Wrap the tail's three writers on the live record — the transcript row
    (``record_transcript``), the done event, the row write (``changed``) — appending a tag
    per real call; the originals still run."""
    def wrap(obj, name, tag):
        real = getattr(obj, name)

        def recorded(*a, **kw):
            order.append(tag)
            return real(*a, **kw)

        monkeypatch.setattr(obj, name, recorded)

    wrap(job, "record_transcript", "transcript")
    wrap(job._done, "set", "done")
    wrap(job, "changed", "changed")


def _assert_absorbed_settles(store, job, order, n, status):
    """What every cancel absorbed by the ending must still leave: the done event set, a
    terminal row (and the given status), the ``[cancel]`` line in the transcript ROW — the
    ``transcripts`` table ``record_transcript`` writes, not just the file — and the tail's
    order at the end of the recorded writes: transcript row, done event, terminal row write
    (the last ``changed`` is the one close made; ``hub/waits.py`` reads that order)."""
    assert job._done.is_set()
    row = _row(store, job.id)
    assert row["status"] == status and row["finished_at"] is not None
    trow = store.conn.execute("SELECT text FROM transcripts WHERE job_id = ?",
                              (job.id,)).fetchone()
    assert trow is not None, "no transcript row"
    assert (f"[cancel] {n} cancel(s) arrived during the job's finish step; it ran to the end"
            in trow["text"])
    assert order[-3:] == ["transcript", "done", "changed"]


def test_a_cancel_during_begins_metrics_read_ends_cancelled(monkeypatch, tmp_path):
    """Review of 1.7 finding 3's window, over the moved shape: begin is the try's first
    statement, so the cancel is delivered inside the try (not absorbed — the ending runs
    clean after it, hence no ``[cancel]`` line): the except turns the job ``cancelled`` and
    the finally settles it — done event set, row ``cancelled`` — instead of staying
    ``running`` for good. (Status read from the run, not guessed.)"""
    store, job, res = _setup(monkeypatch, tmp_path)  # _setup stills the probe; aim it at the park next
    parked, release = _park_metrics_on(monkeypatch, 1, answer=None)

    async def go():
        task = asyncio.create_task(runner.run_job(_grant(job, res), acts_for(job)))
        await asyncio.wait_for(parked.wait(), 5)
        task.cancel()
        release.set()
        await task  # run_job swallows the delivered cancel; the task ends normally

    asyncio.run(go())
    assert job._done.is_set()
    assert job.status == "cancelled"
    row = _row(store, job.id)
    assert (row["status"], row["finished_at"] is not None) == ("cancelled", True)


def test_a_cancel_during_the_diff_read_settles_through_the_ending(repo, monkeypatch, tmp_path):
    """Ends ``succeeded`` (read from the run): the session answered and ended before the
    park point, and the cancel lands while ``_to_the_end`` waits on ``_finish`` — it is
    absorbed there, the diff read and the finish run to the end, and ``close`` settles what
    ``end`` had already made a succeeded job. Needs the real tree: the diff read only
    happens for a worktree job."""
    parked, release = _park_in_thread(monkeypatch, tree, "diff_facts")
    store, job, res = _setup(monkeypatch, tmp_path, isolation="worktree", cwd=repo)
    monkeypatch.setattr(claude_code, "run", _answers)
    order = []
    _record_ending_writes(monkeypatch, job, order)

    async def go():
        task = asyncio.create_task(runner.run_job(_grant(job, res, timeout_s=10), acts_for(job)))
        await _wait_parked(parked)
        task.cancel()
        release.set()
        await task

    asyncio.run(go())
    _assert_absorbed_settles(store, job, order, n=1, status="succeeded")


def test_a_cancel_during_the_finish_act_settles_through_the_ending(monkeypatch, tmp_path):
    """Ends ``succeeded`` (read from the run), same absorbed shape as the diff read, one
    step later: the metrics read inside the finish act parks on its SECOND call (the first,
    in begin, answers a non-empty dict so the second happens at all); the cancel is
    absorbed by ``_to_the_end``, the act and the tree's finish still run, and close
    settles."""
    counters = {"generated_tokens": 10.0, "generated_seconds": 1.0, "prompt_tokens": 5.0}
    store, job, res = _setup(monkeypatch, tmp_path)  # _setup stills the probe; aim it at the park next
    parked, release = _park_metrics_on(monkeypatch, 2, answer=dict(counters))
    monkeypatch.setattr(claude_code, "run", _answers)
    order = []
    _record_ending_writes(monkeypatch, job, order)

    async def go():
        task = asyncio.create_task(runner.run_job(_grant(job, res, timeout_s=10), acts_for(job)))
        await asyncio.wait_for(parked.wait(), 5)
        task.cancel()
        release.set()
        await task

    asyncio.run(go())
    _assert_absorbed_settles(store, job, order, n=1, status="succeeded")


def test_two_cancels_during_the_finish_act_settle_through_the_ending(monkeypatch, tmp_path):
    """Ends ``succeeded`` (read from the run) on two cancel_requests (story 1.9 item 4:
    ``cancelling()``, not the delivered-error count): a bare yield between them separates
    the deliveries, the ending absorbs both, and the line says 2 — two concurrent
    cancel_job calls must not under-report and must not strand the job either."""
    counters = {"generated_tokens": 10.0, "generated_seconds": 1.0, "prompt_tokens": 5.0}
    store, job, res = _setup(monkeypatch, tmp_path)  # _setup stills the probe; aim it at the park next
    parked, release = _park_metrics_on(monkeypatch, 2, answer=dict(counters))
    monkeypatch.setattr(claude_code, "run", _answers)
    order = []
    _record_ending_writes(monkeypatch, job, order)

    async def go():
        task = asyncio.create_task(runner.run_job(_grant(job, res, timeout_s=10), acts_for(job)))
        await asyncio.wait_for(parked.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        await task

    asyncio.run(go())
    _assert_absorbed_settles(store, job, order, n=2, status="succeeded")


def test_a_cancel_during_the_tree_finish_thread_settles_through_the_ending(monkeypatch, tmp_path):
    """Ends ``succeeded`` (read from the run): the last await before close is the tree's
    finish thread — parked here (no tree needed: ``_finish`` hands the thread ``None`` for a
    plain job, which the real function answers as a no-op). The cancel lands while
    ``_to_the_end`` still waits on ``_finish``; it is absorbed, the thread runs the real
    finish after the release, and close settles."""
    parked, release = _park_in_thread(monkeypatch, runner, "finish_worktree")
    store, job, res = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(claude_code, "run", _answers)
    order = []
    _record_ending_writes(monkeypatch, job, order)

    async def go():
        task = asyncio.create_task(runner.run_job(_grant(job, res, timeout_s=10), acts_for(job)))
        await _wait_parked(parked)
        task.cancel()
        release.set()
        await task

    asyncio.run(go())
    _assert_absorbed_settles(store, job, order, n=1, status="succeeded")


# --- the ending's own send failing (the Opus race review of 7.9b, D1 and N4) ------------------------


class _DyingEnd:
    """The real acts, except that the ``report`` carrying the ``ended`` event raises: a
    transport that drops the one call the runner's decision used to ride alone."""

    def __init__(self, job):
        self.inner = acts_for(job)

    def report(self, events):
        if any(ev.get("kind") == "ended" for ev in events):
            raise OSError("the ending's report was lost")
        self.inner.report(events)

    async def begin(self):
        return await self.inner.begin()

    async def finish(self, diff):
        return await self.inner.finish(diff)

    def close(self, ending):
        self.inner.close(ending)


def test_a_lost_ending_report_still_ends_the_job_because_close_carries_the_decision(
        monkeypatch, tmp_path):
    """Rule: the last act alone ends a job. The ``ended`` report failing left the live
    record ``running`` and ``close`` wrote that row, so the job held its slot for good
    (race review of 7.9b, D1). ``close``'s ending carries the status, the error and the
    finish time too, and the hub applies them whatever the earlier call did."""

    async def ok(session, spec):
        session.result = "answered"
        session.changed()

    monkeypatch.setattr(claude_code, "run", ok)
    store, job, res = _setup(monkeypatch, tmp_path)
    asyncio.run(runner.run_job(_grant(job, res), _DyingEnd(job)))
    assert job._done.is_set()
    row = _row(store, job.id)
    assert (row["status"], row["result"]) == ("succeeded", "answered")
    assert row["finished_at"] is not None


def test_a_lost_ending_report_keeps_a_raising_harness_s_error(monkeypatch, tmp_path):
    """The same loss after a harness that raised: the row is ``failed`` with the error the
    runner decided, carried by ``close``."""

    async def dies(session, spec):
        raise RuntimeError("the harness died")

    monkeypatch.setattr(claude_code, "run", dies)
    store, job, res = _setup(monkeypatch, tmp_path)
    asyncio.run(runner.run_job(_grant(job, res), _DyingEnd(job)))
    row = store.conn.execute("SELECT status, error FROM jobs WHERE id = ?", (job.id,)).fetchone()
    assert (row["status"], row["error"]) == ("failed", "RuntimeError: the harness died")


def test_a_raising_finish_act_still_finishes_the_tree(monkeypatch, tmp_path):
    """Rule: one failed step of the finish never skips the next (race review of 7.9b, N4).
    A finish act that raises is its line, and the tree's finish step still runs."""

    async def ok(session, spec):
        session.result = "answered"

    ran = []
    monkeypatch.setattr(claude_code, "run", ok)
    monkeypatch.setattr(runner, "finish_worktree", lambda *a: ran.append(a))
    store, job, res = _setup(monkeypatch, tmp_path)
    asyncio.run(runner.run_job(_grant(job, res), _DyingFinish(job)))
    assert len(ran) == 1
    assert "[finish-error] RuntimeError: the act itself died" in job.transcript_tail()
