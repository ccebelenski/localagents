"""The hub's own code: the ``Hub`` class and the acts it has (Epic 7).

The one interface between the job side and the store
(docs/superpowers/specs/2026-12-26-hub-boundary-design.md). The package's ``__init__`` imports
nothing, so the class lives here and callers write ``from localagents.hub.core import Hub``;
this module is the hub side and may import everything the acts need.

Every act takes plain data and returns plain data (the spec's interface rule 1). That is not
only a convention: with ``CHECK_DATA`` true (tests/conftest.py sets it for the whole suite)
the ``data_only`` decorator JSON round-trips every argument and every return, so an act that
hands back a row, a ``Job`` or a live object fails in the suite rather than in the field
("The boundary test", 3).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from functools import wraps
from pathlib import Path
from typing import Any, Awaitable, Callable

from .. import db, derive
from ..jobs import Job, JobStore, oldest_first, state_dir
from ..router import dispatch
from ..router import queue as router_queue

# tests/conftest.py flips this true for the whole suite (the boundary test, 3).
CHECK_DATA = False


def data_only(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Spec "The boundary test", 3: under ``CHECK_DATA`` the arguments (not ``self``) and the
    return of an act pass through ``json.loads(json.dumps(x))``, and the round-tripped return
    is what the caller gets — so no caller can hold a live object even when the check is off
    later. An argument or a return that cannot be dumped raises ``TypeError`` naming the act."""

    @wraps(fn)
    async def checked(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not CHECK_DATA:  # read at call time: the conftest switch monkeypatches the module
            return await fn(self, *args, **kwargs)
        try:
            args = json.loads(json.dumps(args))
            kwargs = json.loads(json.dumps(kwargs))
        except (TypeError, ValueError) as e:
            raise TypeError(f"hub act '{fn.__name__}' got an argument that is not plain data: {e}") from e
        out = await fn(self, *args, **kwargs)
        try:
            return json.loads(json.dumps(out))
        except (TypeError, ValueError) as e:
            raise TypeError(f"hub act '{fn.__name__}' returned a value that is not plain data: {e}") from e

    checked._hub_data_only = True  # test_hub_boundary pins that every public act carries it
    return checked


def _database_error(e: Exception) -> dict[str, Any]:
    """The read tools' answer when the database itself fails: a refusal like run_agent's, so
    the caller sees "database is locked" rather than a bare tool error (review of 1.8)."""
    return {"error": "database_error", "message": f"the database could not be read: {e}"}


def is_database_error(reply: Any) -> bool:
    """A reply is the ``database_error`` refusal, not a job record. Told by shape: a record
    carries its own ``error`` key (the job's text, which may say anything) and always an
    ``id``; the refusal has no ``id`` (review of 7.4a)."""
    return isinstance(reply, dict) and reply.get("error") == "database_error" and "id" not in reply


def _routing_extras(conn: Any, job_id: str, status: str, job: Job | None = None) -> dict[str, Any]:
    """router 12: ``queue`` {position, expected_wait_s} while the job waits in our queue (None
    once admitted or over), ``forced`` (its queue entry was written by ``admit='force'``, §7
    "the record says it forced"; beside the queue facts so a named job, which has no ticket,
    says it too) and ``ticket``, the routing decision's summary (None for a named job). Read
    from the database for any server's job: the estimate is the one its own loop wrote on the
    queue entry at its latest wake (§6 True-now 2026-11-15, schema v13), the same number in
    every server process, a named job's included; else the ticket's wait at enqueue
    (``dispatch.waiting_estimate``)."""
    ticket = dispatch.read_ticket(conn, job_id)
    entry = conn.execute("SELECT forced FROM queue_entries WHERE job_id = ?", (job_id,)).fetchone()
    waiting = None
    if status == "queued":
        try:
            position = router_queue.position(conn, job_id, time.time())
        except KeyError:
            position = 0  # no entry: a job recorded before router 12, or by hand
        if position:
            waiting = {"position": position,
                       "expected_wait_s": dispatch.waiting_estimate(conn, job_id)}
    return {"queue": waiting, "forced": bool(entry["forced"]) if entry is not None else False,
            "ticket": dispatch.ticket_summary(ticket)}


def _job_summary(conn: Any, job: Job, include_result: bool = True) -> dict[str, Any]:
    """An in-process job's summary() with the routing extras (_row_summary adds the same)."""
    return {**job.summary(include_result=include_result),
            **_routing_extras(conn, job.id, job.status, job)}


def _row_summary(conn: Any, row: Any, include_result: bool = True) -> dict[str, Any]:
    """derive.summary_from_row, but a row it cannot read (another writer's garbled worktree
    JSON, say) answers with what the row does say plus ``row_error``, never an exception: one
    bad row must not break list_jobs(all=True) for every caller."""
    try:
        return {**derive.summary_from_row(conn, row, include_result=include_result),
                **_routing_extras(conn, row["id"], row["status"])}
    except (json.JSONDecodeError, TypeError, ValueError, KeyError) as e:
        # only what a row another writer mangled can raise; anything else is a bug in this
        # code and must propagate, not hide behind row_error (review of 1.8). A sqlite3.Error is
        # the database's problem (locked, I/O, closed), not the row's: it propagates and the
        # tool answers database_error (review of 1.8, finding 5). The line names the row: a
        # silently degraded listing is how a broken writer hides.
        print(f"localagents: row_error {row['id']}: {type(e).__name__}: {e}", file=sys.stderr)
        return {"id": row["id"], "status": row["status"], "row_error": f"{type(e).__name__}: {e}"}


# list_jobs(all=True), keyed by include_finished; module-level so tests/test_query_plans.py
# pins their EXPLAIN QUERY PLAN (3.9E audit). The live-only filter is the status IN form —
# the same set as NOT IN ``_TERMINAL_STATUSES`` under db.py's status CHECK, but the IN form is
# the one whose plan seeks jobs(status, finished_at) instead of walking jobs(created_at).
_LIST_JOBS_SQL = {
    True: "SELECT * FROM (SELECT *, rowid AS _rowid FROM jobs"
          " ORDER BY created_at DESC, rowid DESC LIMIT ?) ORDER BY created_at, _rowid",
    False: "SELECT * FROM (SELECT *, rowid AS _rowid FROM jobs"
           " WHERE status IN ('queued', 'running')"
           " ORDER BY created_at DESC, rowid DESC LIMIT ?) ORDER BY created_at, _rowid",
}


class Hub:
    """The one interface between the job side and the store (Epic 7).

    ``store_of`` is a callable returning the current ``JobStore``: transitional, because
    ``server.store`` is a module global that tests replace per test and the hub must not
    capture the store object at import. A later story gives the hub the store outright and the
    lambda goes.

    Every public coroutine method is an act and carries ``data_only``."""

    def __init__(self, store_of: Callable[[], JobStore]):  # a callable returning the current JobStore
        self._store_of = store_of

    @data_only
    async def job_record(self, job_id: str, include_result: bool = True) -> dict[str, Any]:
        """The job's record: own job or another server's, the caller cannot tell and does not
        ask (spec "Job reads"). The one builder of story 7.3: an in-process job's live
        summary, otherwise the row and its read-time derivations. ``unknown_job`` for an id
        nowhere; a store failure on either path is the ``database_error`` reply of interface
        rule 4, returned, never raised: the act's answer is the dict every tool gave before
        this moved (job_status's own body, story 7.4a)."""
        store = self._store_of()
        try:
            return _job_summary(store.conn, store.get(job_id), include_result=include_result)
        except KeyError as e:
            try:
                row = store.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if row is None:
                    return {"error": "unknown_job", "message": e.args[0]}
                return _row_summary(store.conn, row, include_result=include_result)
            except (sqlite3.Error, db.SchemaError) as db_e:
                # the same guard as list_jobs: the database failing is database_error, and a
                # newer-schema file (SchemaError, a RuntimeError) is one way it fails (review of 1.8)
                return _database_error(db_e)
        except (sqlite3.Error, db.SchemaError) as db_e:
            # an in-process job's summary() derives reads the rows too: their failure is the
            # database's problem, not the caller's traceback (story 1.9 item 6)
            return _database_error(db_e)

    @data_only
    async def list_jobs(self, all: bool = False, include_finished: bool = True,
                        limit: int = 50) -> list[dict[str, Any]] | dict[str, Any]:
        """List jobs (newest last): this session's; with ``all`` every server's jobs read from
        the shared database. ``limit``: the newest N (0 = no limit). A store failure is the
        ``database_error`` dict, as every read act answers (rule 4). The whole of the
        list_jobs tool of before this moved (story 7.4a)."""
        store = self._store_of()
        if not all:
            try:
                mine = [j for j in sorted(store.jobs.values(), key=oldest_first) if include_finished or not j.done]
                return [_job_summary(store.conn, j, include_result=False) for j in (mine[-limit:] if limit > 0 else mine)]
            except (sqlite3.Error, db.SchemaError) as e:
                # every in-process summary() read the rows too (story 1.9 item 6)
                return _database_error(e)
        # the newest `limit` rows, returned oldest first (newest last, as the in-process list).
        # A NULL created_at means oldest: SQLite sorts NULLs last in DESC (so the inner LIMIT cuts
        # it first) and first in ASC (so the outer re-sort puts it at the oldest end) — no
        # `created_at IS NULL` term needed, and none wanted: it would break the index scan the
        # inner query relies on (review of 1.8). The live-only branch's predicate (3.9E finding
        # E3) is `status IN ('queued', 'running')`, not the same-set `NOT IN` over
        # ``_TERMINAL_STATUSES``: under ``_V1``'s status CHECK both select the live jobs, but only
        # the IN form's plan is a seek of jobs(status, finished_at) — the NOT IN form walks the
        # whole jobs_created_at index over every job ever run (tests/test_query_plans.py pins both
        # plans).
        try:
            rows = store.conn.execute(
                _LIST_JOBS_SQL[include_finished],
                (limit if limit > 0 else -1,),  # SQLite: a negative LIMIT is no limit
            ).fetchall()
            return [_row_summary(store.conn, r, include_result=False) for r in rows]
        except (sqlite3.Error, db.SchemaError) as e:
            return _database_error(e)

    @data_only
    async def job_log(self, job_id: str, tail_lines: int = 80, tools: int = 0) -> dict[str, Any]:
        """Tail of a job's human-readable transcript; ``tail_lines=0`` is the whole transcript,
        a negative one is ``bad_argument``. ``tools=N`` adds the last N recorded tool calls,
        oldest first. The whole of the job_log tool of before this moved (story 7.4a), story
        1.12's read order included: the ``transcripts`` row when present, else the file — the
        spec's file-fallback-free form waits for the story that gives the hub the transcript
        from the first line. A store failure is the ``database_error`` dict (rule 4)."""
        store = self._store_of()
        if tail_lines < 0:
            return {"error": "bad_argument", "message": "tail_lines must be >= 0 (0 is the whole transcript)"}
        try:
            try:
                job = store.get(job_id)
                status_, log_dir, transcript = job.status, job.log_dir, job.transcript_tail(tail_lines)
                has_row = store.conn.execute("SELECT 1 FROM transcripts WHERE job_id = ?", (job_id,)).fetchone() is not None
            except KeyError as e:
                row = store.conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if row is None:
                    return {"error": "unknown_job", "message": e.args[0]}
                # another server's job: its log directory is jobs/<id> (spec derivation, 3.10f-1)
                status_ = row["status"]
                log_dir = str(state_dir() / "jobs" / job_id)
                trow = store.conn.execute("SELECT text FROM transcripts WHERE job_id = ?", (job_id,)).fetchone()
                has_row = trow is not None
                if trow is not None:
                    lines = trow["text"].splitlines()
                else:
                    p = Path(log_dir) / "transcript.txt" if log_dir else None
                    lines = p.read_text(errors="replace").splitlines() if p is not None and p.exists() else []
                transcript = "\n".join(lines[-tail_lines:] if tail_lines else lines)
            out: dict[str, Any] = {"job_id": job_id, "status": status_, "log_dir": log_dir, "transcript": transcript}
            if not has_row and (not log_dir or not Path(log_dir).is_dir()):
                # retention removed the directory and there is no row (or it never existed):
                # say so rather than an unexplained ""
                out["transcript"] = ""
                out["note"] = f"transcript pruned or never written ({log_dir})"
            if tools > 0:
                rows = store.conn.execute(
                    "SELECT t, finished, tool, input, is_error FROM tool_calls WHERE job_id = ?"
                    " ORDER BY t DESC, rowid DESC LIMIT ?",
                    (job_id, tools),
                ).fetchall()
                # the last N, oldest first; a Bash command as a reader is shown it (derive.display_input)
                harness = derive.harness_of(store.conn, job_id)  # the vocabulary its names are in (6.5)
                out["tool_calls"] = [{**dict(r), "input": derive.display_input(r["tool"], r["input"], harness)}
                                     for r in reversed(rows)]
            return out
        except (sqlite3.Error, db.SchemaError) as e:
            # the foreign branch's row SELECT and the tools=N query both read the database;
            # their failure is database_error, not a traceback (story 1.9 item 6)
            return _database_error(e)
