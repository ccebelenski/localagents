"""The hub's wait machinery (Epic 7, story 7.4b): the functions the ``Hub.wait`` act runs,
moved out of server.py with their comments, and story 7.10a's body of the ``wait_admitted``
act.

Where a function took the MCP ``Context`` it now takes the hub's progress sink: an async
``progress(value, total, text)`` callable or None. The guard that used to sit around every
``ctx.report_progress`` call in server.py ("a failing progress call must not break the wait")
is one owner here: every sink call goes through ``_emit``. Where a function read the module
global ``store`` it now takes the store as an argument; ``Hub.wait`` passes the one its
``store_of`` answers at the call. The MCP-``Context``-to-sink adapter is ``server._progress_sink``.

This module may import everything the waits need and nothing from ``.core``: ``core`` imports
it (the act is a method of ``Hub``; the builders it needs, it owns).
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import time
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from .. import db, derive, jobs
from ..router import dispatch


# ---------------------------------------------------------------- progress

async def _emit(progress: Callable[[Any, Any, str], Awaitable[None]] | None,
                value: Any, total: Any, text: str) -> None:
    """Await the progress sink, guarded: a failing progress call never breaks the wait (in
    server.py every ``ctx.report_progress`` sat in its own ``try/except Exception: pass``;
    story 7.4b moved that guard in here, around the one call of the caller's sink)."""
    if progress is None:
        return
    try:
        await progress(value, total, text)
    except Exception:  # a client without progress support must not break the wait
        pass


def _elapsed(job: "jobs.Job") -> float:
    """Seconds the job spans, derive.elapsed_span over its own timestamps: a job whose
    finished_at is set reports its own span and no longer grows (spec "Deliberate changes",
    2: a progress line for a job that has finished and not yet settled stops counting at its
    finish). 0.0 when neither started_at nor created_at is set, the rule summary() already
    follows for a hand-built Job (story 1.9 item 2); the 0.0 and the rounding are this
    line's own."""
    return _span_elapsed(job.started_at, job.created_at, job.finished_at)


def _span_elapsed(started_at: float | None, created_at: float | None,
                  finished_at: float | None) -> float:
    """_elapsed's rule for any timestamps, a row's included — the one owner the wait's
    unsettled entries use for both kinds of job (story 7.4b)."""
    span = derive.elapsed_span(started_at, created_at, finished_at)
    return round(span, 1) if span is not None else 0.0


def _progress_reporter(store: "jobs.JobStore",
                       progress: Callable[[Any, Any, str], Awaitable[None]] | None):
    """Progress callback for a blocking wait: one notification per interval, never fatal.

    Story 7.4b: where this read the MCP ``ctx`` and the module's global store, it now takes
    the sink and the store; the line's numbers and text are the same as they were."""
    if progress is None:
        return None

    async def report(job: "jobs.Job") -> None:
        elapsed = int(_elapsed(job))
        msg = f"{job.status}: {elapsed}s, {job.num_turns} turns"
        try:
            conn = store.conn
            # router 12 (design §7): a job waiting in our queue says where it stands instead
            queued = dispatch.queued_line(conn, job) if job.status == "queued" else None
            if queued is not None:
                await _emit(progress, elapsed, None, queued)
                return
            msg += f", {derive.tool_call_count(conn, job.id)} tool calls"
            errors = derive.error_count(conn, job.id)
            if errors:
                msg += f", {errors} errors"
            # what the agent is doing right now, from the rows; a result held open by background
            # tasks says that instead (the last tool is what started them)
            last = derive.progress_activity(job.last_activity, derive.last_tool(conn, job.id, job.harness))
            if last:
                msg += f"; {last}"
        except (sqlite3.Error, db.SchemaError) as e:
            # a derive read failing inside store.wait must not abort the wait: the line says
            # what it can without the derived parts, one stderr line names the failure
            # (story 1.9 item 6)
            print(f"localagents: progress line degraded: {type(e).__name__}: {e}", file=sys.stderr)
        await _emit(progress, elapsed, None, msg)

    return report


def _progress_rows(store: "jobs.JobStore", job_ids: list[str]) -> dict[str, Any]:
    """The rows _report_many's line reads for another server's jobs (None: no such row).
    finished_at rides because the line's span stops at it (spec "Deliberate changes", 2)."""
    return {
        jid: store.conn.execute(
            "SELECT status, started_at, created_at, finished_at, num_turns FROM jobs WHERE id = ?", (jid,)
        ).fetchone()
        for jid in job_ids
    }


async def _report_many(store: "jobs.JobStore", job_ids: list[str],
                       progress: Callable[[Any, Any, str], Awaitable[None]]) -> None:
    """wait_jobs' one progress reporter, a task of its own: every jobs.PROGRESS_INTERVAL_S one
    line covering every id in job_ids order, this server's jobs from their Job and another
    server's from their row (review of 1.10, D2: the foreign waits each reported their own
    line on the same token, unnamed, with the progress value regressing). `progress` is the
    done count (settled in-process, terminal row) and never goes down: a row seen terminal
    stays counted even if a later read fails. A failing row read degrades the line (the ids it
    could not read show as `?`, one stderr line), never the wait (story 1.9 item 6's rule)."""
    interval_s = jobs.PROGRESS_INTERVAL_S  # read at call time so tests can shorten it
    finished: set[str] = set()  # foreign ids seen terminal: terminal is final

    def waiting(jid: str, j: "jobs.Job | None") -> str | None:
        # a queued job's part is the queue's own line (`queued #n, ~m min`), as run_agent's and
        # wait_job's; a failed read degrades the part to the plain one
        try:
            return dispatch.queued_line(store.conn, j) if j is not None else _foreign_queued_line(store, jid)
        except (sqlite3.Error, db.SchemaError) as e:
            print(f"localagents: progress line degraded: {type(e).__name__}: {e}", file=sys.stderr)
            return None

    while True:
        await asyncio.sleep(interval_s)
        foreign = [jid for jid in dict.fromkeys(job_ids) if jid not in store.jobs and jid not in finished]
        try:
            rows = _progress_rows(store, foreign)
        except (sqlite3.Error, db.SchemaError) as e:
            rows = {}
            print(f"localagents: progress line degraded: {type(e).__name__}: {e}", file=sys.stderr)
        for jid, row in rows.items():
            if row is not None and row["status"] in _TERMINAL_STATUSES:
                finished.add(jid)

        done = 0
        parts = []
        for jid in job_ids:
            j = store.jobs.get(jid)
            if j is not None:
                if j.settled:
                    done += 1
                    continue
                # the id, the job's one handle since 3.10f-1: the same string list_jobs and the
                # job directory show
                line = waiting(jid, j) if j.status == "queued" else None
                plain = f"{j.status} {int(_elapsed(j))}s, {j.num_turns} turns"
                parts.append(f"{j.id}: {line or plain}")
            elif jid in finished:
                done += 1
            elif rows.get(jid) is None:
                parts.append(f"{jid}: ?")  # the read failed, or the row is gone (the wait answers that)
            else:
                row = rows[jid]
                # the one elapsed rule, finish included (spec "Deliberate changes", 2)
                elapsed = int(_span_elapsed(row["started_at"], row["created_at"], row["finished_at"]))
                line = waiting(jid, None) if row["status"] == "queued" else None
                plain = f"{row['status']} {elapsed}s, {row['num_turns']} turns"
                parts.append(f"{jid}: {line or plain}")
        await _emit(progress, done, len(job_ids), "; ".join([f"{done}/{len(job_ids)} done", *parts]))


# ---------------------------------------------------------------- the queue-phase act

async def wait_admitted(store: "jobs.JobStore", job_id: str) -> dict[str, Any]:
    """The body of the ``Hub.wait_admitted`` act (spec design review 19, "Waiting for
    admission", story 7.10a): the queue phase alone (``jobs.wait_through_queue``, its one
    owner), then the one fact — the job left the queue by its admission, or without one
    (dropped, cancelled while queued, settled there).

    No reporter: today's only caller passed ``ctx=None``, ``server._progress_sink`` answers
    that with None and ``_progress_reporter`` answers a None sink with None, so today's call
    ran ``wait_through_queue`` with no progress argument and no progress line; this is the
    same path, named. The waits that do report go through ``Hub.wait``, which keeps its
    sink. An unknown job raises the store's ``KeyError``, like ``report``."""
    job = store.get(job_id)
    await jobs.wait_through_queue(job)
    return {"admitted": job._admitted.is_set()}


# ---------------------------------------------------------------- foreign waits

# Foreign waits (story 1.10): another server's job has no task here, so it is waited on by
# polling its row. The sweep interval is the wait's own dead-server detector (a dead server's
# job turns `lost`); both are module attributes so tests can shorten them. Story 7.4b moved
# them here with the wait that reads them; tests patch localagents.hub.waits.
FOREIGN_POLL_S = 2.0
FOREIGN_SWEEP_S = 30.0

# the row statuses that mean the job is over — Job.done's list itself (jobs.TERMINAL_STATUSES)
_TERMINAL_STATUSES = jobs.TERMINAL_STATUSES


async def _wait_foreign(job_id: str, timeout_s: float,
                        progress: Callable[[Any, Any, str], Awaitable[None]] | None,
                        store: "jobs.JobStore", record: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
    """Wait on another server's job by polling its row in the shared database: there is no
    in-process task to await, so the row is the only signal (story 1.10 item 1). Every
    FOREIGN_POLL_S re-read the row; a terminal status returns its full record (``record``
    builds it — the hub's row summary, the record ``job_record`` answers for this row; a store
    failure there raises and the hub's wait answers database_error, as every caller here did
    when job_record returned that dict instead). Every FOREIGN_SWEEP_S of waiting calls
    mark_lost_jobs, so a job whose server died resolves as `lost` instead of running out the
    clock. Every jobs.PROGRESS_INTERVAL_S a line with the same shape _progress_reporter's has
    (a failing derive read degrades the line, story 1.9 item 6) — wait_job's; wait_jobs passes
    no sink and _report_many covers every id in one line (review of 1.10, D2); while the job
    waits in its queue the line is the queue's own (_foreign_queued_line) and `timeout_s` has
    not started: it counts from the admission, as the in-process waits' does. On timeout the
    row as it stands — status still `running`, the in-process wait's timeout answer's
    equivalent. No guard inside: every read here is the database's, and the hub's wait turns
    sqlite3.Error/db.SchemaError into database_error.

    A terminal row is a settled record because run_job writes the terminal status only in its
    last changed() (runner.py, the finally's tail), after _finish and _done.set(): the status
    is set in-process earlier, but no row write carries it until the worktree is finished and
    the record complete. The in-process waits wait on `settled` for the same reason; this
    path relies on that write order instead (pinned by
    test_the_row_turns_terminal_only_after_the_finally_work, review of 1.10 P2)."""
    poll_s = FOREIGN_POLL_S  # read at call time so tests can shorten them
    sweep_s = FOREIGN_SWEEP_S
    progress_s = jobs.PROGRESS_INTERVAL_S
    # the cap counts from the job's admission, as in-process (JobStore.wait's from_admission):
    # armed at the first poll that finds the job not waiting in its queue. The queue phase has
    # no deadline; the sweep below ends it if the owning server dies (its queued job is `lost`)
    deadline: float | None = None
    next_sweep = time.monotonic() + sweep_s
    next_progress = time.monotonic() + progress_s
    while True:
        row = store.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            # the row vanished mid-wait (nothing prunes job rows, so: a database rewritten under
            # us). The honest answer is the same one wait_job gives for an id never seen.
            return {"error": "unknown_job", "message": f"unknown job '{job_id}'"}
        if row["status"] in _TERMINAL_STATUSES:
            return record(row)
        queued = _foreign_queued_line(store, job_id) if row["status"] == "queued" else None
        if deadline is None and queued is None:
            deadline = time.monotonic() + timeout_s
        if deadline is not None and deadline - time.monotonic() <= 0:
            return record(row)
        if time.monotonic() >= next_sweep:
            store.mark_lost_jobs()  # the spec's sweep, this time driven by the wait itself
            next_sweep += sweep_s
        if progress is not None and time.monotonic() >= next_progress:
            # the one elapsed rule, finish included (spec "Deliberate changes", 2)
            elapsed = int(_span_elapsed(row["started_at"], row["created_at"], row["finished_at"]))
            msg = queued or f"{row['status']}: {elapsed}s, {row['num_turns']} turns"
            try:
                conn = store.conn
                if queued is None:
                    msg += f", {derive.tool_call_count(conn, job_id)} tool calls"
                    errors = derive.error_count(conn, job_id)
                    if errors:
                        msg += f", {errors} errors"
                    last = derive.progress_activity(row["last_activity"], derive.last_tool(conn, job_id, row["harness"]))
                    if last:
                        msg += f"; {last}"
            except (sqlite3.Error, db.SchemaError) as e:
                # same degrade rule as the in-process progress line: the line says what it can
                print(f"localagents: progress line degraded: {type(e).__name__}: {e}", file=sys.stderr)
            await _emit(progress, elapsed, None, msg)
            next_progress += progress_s
        await asyncio.sleep(poll_s if deadline is None else min(deadline - time.monotonic(), poll_s))


def _foreign_queued_line(store: "jobs.JobStore", job_id: str) -> str | None:
    """dispatch.queued_line (the one owner of ``queued #n, ~m min`` and of "is it waiting") for
    another server's job, read from the shared rows: its Job is not in this process, so the
    estimate is the ticket's ``est_wait_s`` (dispatch's own fallback), never an in-process one.
    None when the job is not waiting (admitted, over, or without a queue entry). Raises what its
    reads raise; every caller is inside a database_error guard or the degrade rule."""
    return dispatch.queued_line(store.conn, SimpleNamespace(id=job_id, _queue_estimate=None))


# ---------------------------------------------------------------- the act's helpers

async def _cancel_and_await(futs: list[asyncio.Future[Any]]) -> None:
    """Cancel every future in `futs` that is not done and await them all to the end, so none
    outlives the caller (review of 1.10, D1: a cancelled wait_jobs orphaned its waits until
    timeout_s). A cancel landing on the caller meanwhile is absorbed until they are all done
    (asyncio.wait never cancels what it waits on: runner._to_the_end's idiom) and then
    re-raised: the cancel was meant for the caller and must reach it, never be swallowed."""
    for f in futs:
        if not f.done():
            f.cancel()
    if not futs:
        return
    gathered = asyncio.gather(*futs, return_exceptions=True)
    absorbed = False
    while not gathered.done():
        try:
            await asyncio.wait([gathered])
        except asyncio.CancelledError:
            absorbed = True
    if absorbed:
        raise asyncio.CancelledError


def _a_job_is_over(f: asyncio.Future[Any]) -> bool:
    """wait_jobs mode="any": an ended wait whose job is over (wait_many returned a settled job,
    _wait_foreign a terminal row), or that failed or answered an error (the classification
    after it says which). A wait that only reached its cap is not."""
    if f.cancelled() or f.exception() is not None:
        return True
    got = f.result()
    if isinstance(got, list):
        return any(j.settled for j in got)
    if isinstance(got, jobs.Job):  # form "job": store.wait's own return (review of 7.5)
        return got.settled
    return "status" not in got or got["status"] in _TERMINAL_STATUSES


def _unsettled_record(jid: str, status: str, started_at: float | None, created_at: float | None,
                      finished_at: float | None, num_turns: int) -> dict[str, Any]:
    """The entry of a job still running when the wait ended: the same four keys the running
    list carried before this moved, and never a whole summary's db reads
    (test_wait_jobs_running_elapsed_does_not_build_a_summary).

    Story 7.4b's ONE exception to "behaviour does not change": the span is asked WITH the
    finish for both kinds of job. The in-process entry already passed it (``_elapsed``); the
    row entry did not. No stored row is non-terminal with a finished_at (the runner writes
    the finish with the terminal status), so no reply changes. One rule, one line."""
    return {"id": jid, "status": status, "elapsed_s": _span_elapsed(started_at, created_at, finished_at),
            "num_turns": num_turns}
