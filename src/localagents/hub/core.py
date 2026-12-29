"""The hub's own code: the ``Hub`` class and the acts it has (Epic 7).

The one interface between the job side and the store
(docs/superpowers/specs/2026-12-26-hub-boundary-design.md). The package's ``__init__`` imports
nothing, so the class lives here and callers write ``from localagents.hub.core import Hub``;
this module is the hub side and may import everything the acts need.

Every act takes plain data and returns plain data (the spec's interface rule 1). That is not
only a convention: with ``CHECK_DATA`` true (tests/conftest.py sets it for the whole suite)
the ``data_only`` decorator JSON round-trips every argument and every return, so an act that
hands back a row, a ``Job`` or a live object fails in the suite rather than in the field
("The boundary test", 3). The rule's one exception is ``wait``'s ``progress`` sink: the
decorator's ``passthrough`` names it, and nothing else may be.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
import sys
import time
from functools import wraps
from pathlib import Path
from typing import Any, Awaitable, Callable

from .. import db, derive
from ..jobs import Job, JobStore, TERMINAL_STATUSES, oldest_first, state_dir
from ..registry import Registry, config_path
from ..router import dispatch
from ..router import queue as router_queue
from . import fleet, live, look, tick, waits

# tests/conftest.py flips this true for the whole suite (the boundary test, 3).
CHECK_DATA = False


def data_only(_fn: Callable[..., Any] | None = None, *,
              passthrough: tuple[str, ...] = ()) -> Any:
    """Spec "The boundary test", 3: under ``CHECK_DATA`` the arguments (not ``self``) and the
    return of an act pass through ``json.loads(json.dumps(x))``, and the round-tripped return
    is what the caller gets — so no caller can hold a live object even when the check is off
    later. An argument or a return that cannot be dumped raises ``TypeError`` naming the act.

    Usable bare (``@data_only``) or called (``@data_only(passthrough=("progress",))``).
    ``passthrough`` names the arguments that ride through unround-tripped — the interface's
    one exception, story 7.4b's ``progress`` sink: a callable is not plain data and the act
    awaits it, so it cannot round-trip and must not be lost. A name that is not a parameter
    of the act fails at decoration, so a renamed argument cannot silently widen the hole.

    Story 7.5: a plain function wraps the same way — same check, same markers — and its
    wrapper stays plain. The session acts run at process start, from a handshake callback and
    from ``atexit``, where there may be no running loop: wrapping one in a coroutine would
    hand that caller a future nobody awaits, and the write would silently never happen."""

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        params = [p for p in inspect.signature(fn).parameters if p != "self"]
        for name in passthrough:
            if name not in params:
                raise TypeError(f"hub act '{fn.__name__}' has no argument '{name}' to pass through")

        def enter(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            # name every given argument, set the passthrough ones aside, round-trip the rest
            given = dict(zip(params, args))
            given.update(kwargs)
            held = {n: given.pop(n) for n in passthrough if n in given}
            try:
                return json.loads(json.dumps(given)), held
            except (TypeError, ValueError) as e:
                raise TypeError(f"hub act '{fn.__name__}' got an argument that is not plain data: {e}") from e

        def leave(out: Any) -> Any:
            try:
                return json.loads(json.dumps(out))
            except (TypeError, ValueError) as e:
                raise TypeError(f"hub act '{fn.__name__}' returned a value that is not plain data: {e}") from e

        if inspect.iscoroutinefunction(fn):
            @wraps(fn)
            async def checked(self: Any, *args: Any, **kwargs: Any) -> Any:
                if not CHECK_DATA:  # read at call time: the conftest switch monkeypatches the module
                    return await fn(self, *args, **kwargs)
                plain, held = enter(args, kwargs)
                return leave(await fn(self, **plain, **held))
        else:
            @wraps(fn)
            def checked(self: Any, *args: Any, **kwargs: Any) -> Any:
                if not CHECK_DATA:
                    return fn(self, *args, **kwargs)
                plain, held = enter(args, kwargs)
                return leave(fn(self, **plain, **held))

        checked._hub_data_only = True  # test_hub_boundary pins that every public act carries it
        checked._hub_passthrough = frozenset(passthrough)  # ... and what each one passes through
        return checked

    return decorate(_fn) if _fn is not None else decorate


def _database_error(e: Exception) -> dict[str, Any]:
    """The read tools' answer when the database itself fails: a refusal like run_agent's, so
    the caller sees "database is locked" rather than a bare tool error (review of 1.8)."""
    return {"error": "database_error", "message": f"the database could not be read: {e}"}


def is_database_error(reply: Any) -> bool:
    """A reply is the ``database_error`` refusal, not a job record. Told by shape: a record
    carries its own ``error`` key (the job's text, which may say anything) and always an
    ``id``; the refusal has no ``id`` (review of 7.4a)."""
    return isinstance(reply, dict) and reply.get("error") == "database_error" and "id" not in reply


def foreign_job_error(store: JobStore, job_id: str) -> dict[str, str] | None:
    """The id exists in the shared database but not in this process: another server's job.
    cancel_job and run_agent(resume_job=) act on the process and keep refusing it (spec "Tool
    contract decisions", corrected for the waits by story 1.10); job_status, job_log, list_jobs
    and the waits read any server's rows instead. The submit act's resume preamble answers this
    refusal for the earlier job (story 7.7a moved it here from server.py, the one owner it
    always was: cancel_job in the front and the act call the same function)."""
    row = store.conn.execute("SELECT mcp_server_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return None
    return {
        "error": "foreign_job",
        "message": (
            f"job {job_id} belongs to another localagents server ({row['mcp_server_id']}); "
            "cancel_job and run_agent(resume_job=) need the server that started it, while "
            "job_status, job_log, list_jobs, wait_job and wait_jobs work on any job"
        ),
    }


def foreign_or_unknown(store: JobStore, job_id: str, e: KeyError) -> dict[str, Any]:
    """The unknown-job answer shared by cancel/resume (the waits grew their own answer in
    story 1.10): another server's job if the shared row says so, plain unknown_job if it does
    not exist. A row read that fails answers database_error — "not found" would be a lie when
    the finding itself failed, so foreign_job_error's error propagates here and is answered
    (story 1.9 item 6)."""
    try:
        foreign = foreign_job_error(store, job_id)
    except (sqlite3.Error, db.SchemaError) as db_e:
        return _database_error(db_e)
    return foreign or {"error": "unknown_job", "message": e.args[0]}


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
# pins their EXPLAIN QUERY PLAN (3.9E audit). The live-only filter is the status IN form
# (``live.LIVE_STATUS_IN``, built from ``live.LIVE_STATUSES``, story 7.11) — the same set as
# NOT IN ``jobs.TERMINAL_STATUSES`` under db.py's status CHECK, but the IN form is
# the one whose plan seeks jobs(status, finished_at) instead of walking jobs(created_at).
_LIST_JOBS_SQL = {
    True: "SELECT * FROM (SELECT *, rowid AS _rowid FROM jobs"
          " ORDER BY created_at DESC, rowid DESC LIMIT ?) ORDER BY created_at, _rowid",
    False: "SELECT * FROM (SELECT *, rowid AS _rowid FROM jobs"
           f" WHERE status {live.LIVE_STATUS_IN}"
           " ORDER BY created_at DESC, rowid DESC LIMIT ?) ORDER BY created_at, _rowid",
}


class Hub:
    """The one interface between the job side and the store (Epic 7).

    ``store_of`` is a callable returning the current ``JobStore``: transitional, because
    ``boot.store`` is a module global that tests replace per test and the hub must not
    capture the store object at import. A later story gives the hub the store outright and the
    lambda goes.

    ``reg_of`` is a callable returning the current ``Registry``, transitional the same way: the
    hub's own tick reads the config every ``LOAD_SAMPLE_S`` (story 7.5), and ``boot``
    passes its ``_reg`` so the tests that patch that patch the tick's config too. Default
    ``Registry.load`` — the very call ``boot._reg`` is. A later story gives the hub the
    config outright.

    ``shim_of`` is a callable returning the current relay (``boot.shim``), transitional the
    same way (story 7.7a): the relay object is the process's and lives in ``hub/boot.py`` since
    7.10a, and ``submit`` starts it where ``start_job`` did. ``boot`` passes ``lambda: shim`` so
    the tests that patch that patch the relay the hub starts. There is no default — a hub
    without it can read but not start (``submit`` names it in its error) — and a later story
    gives the hub the relay outright.

    Every public method is an act (async, or plain like the session acts) and carries
    ``data_only``: no method hands the job side a live object. The one exception there was,
    the transitional accessor ``live``, is deleted with its last use (story 7.10a, spec design
    review 10: the stories that drained it are done)."""

    def __init__(self, store_of: Callable[[], JobStore],
                 reg_of: Callable[[], Registry] | None = None,
                 shim_of: Callable[[], Any] | None = None):  # callables returning the current store / registry / relay
        self._store_of = store_of
        self._reg_of = reg_of if reg_of is not None else Registry.load
        self._shim_of = shim_of
        # the session facts the hub holds (story 7.5). The store owns the row: these are the
        # hub's view of it, and they belong to the store object they were read from — tests
        # rotate ``boot.store`` per test (tests/conftest.py), and a hub must treat a
        # different store as a different session, exactly as it would be a different process.
        self._session_store: JobStore | None = None
        self._session: str | None = None  # the row's id, None until open_session opened it
        self._session_swept = False  # mark_lost_jobs ran for this session (first call only)
        # the config path was filled for this session (first open only, story 7.10a)
        self._config_filled = False
        self._tick: asyncio.Future[None] | None = None  # the hub's own tick task, started by beat
        # the last fleet listing this hub took (story R2: look before dispatch); None until then
        self._look: look.Look | None = None

    def _look_of(self) -> look.Look | None:
        """The hub's look as a callable, passed to the submit act the same way ``shim_of`` is."""
        return self._look

    # ----- session acts (story 7.5) -----

    @property
    def session_id(self) -> str | None:
        """This hub's session id once ``open_session`` opened the row, None until then. Cached
        per store object (see ``__init__``): rotating the store rotates the session."""
        store = self._store_of()
        if store is not self._session_store:
            self._session_store, self._session, self._session_swept = store, None, False
            self._config_filled = False  # the new store's row is a new session's first open
        return self._session

    @data_only
    def open_session(self, facts: dict[str, Any]) -> dict[str, Any]:
        """The session's row: open it and add the facts given (any subset of ``config``,
        ``transport``, ``client``; a later call adds or replaces facts, which is how the
        handshake supplies ``client`` after startup). On the FIRST open a ``config`` the
        caller did not give is filled with the registry's own path (``config_path()``, story
        7.10a) — and no later call fills or rewrites it. The writes go through the store's
        own methods — ``describe_server``, ``set_client`` — never restated SQL.

        On the FIRST call only, whatever the row's opening cost, the crashed servers' jobs get
        the lost sweep. The two startup writes fail independently exactly as ``_startup_writes``
        had them — each in its own ``try``, one stderr line, the same wording, and a failed
        describe never skips the sweep (review of 1.7, finding 11); a locked or broken database
        costs the write, never the server (story 1.7 item 4). Returns ``{"session_id": <the
        row's id>}`` — ``{"session_id": None}`` when the row could not be opened at all, which
        is still not fatal: today a failed startup write costs the write, never the server.

        The row's birth facts (pid, owner pid, cwd, build stamp) are still read by the store's
        lazy ``_open`` from this process, because in this step the hub and the session are one
        process; the spec moves them into ``facts`` when the hub is its own process. A reopen
        after close revives the row through the store, without repeating the config fill or sweep."""
        # config and transport only, not every describable column: shim_port is the relay's and
        # keeps its own once-guard in start_job until the story that makes it the hub's fact.
        # Checked before anything is opened or written (review of 7.5): a refused call leaves
        # no row behind and no fact half-written.
        cols = {k: v for k, v in facts.items() if k != "client"}
        if bad := set(cols) - {"config", "transport"}:
            raise ValueError(f"open_session facts are config, transport, client; got {', '.join(sorted(bad))}")
        store = self._store_of()
        self.session_id  # if the store turned over, resets the state above
        store.reopen()  # only a row this store closed; never touch a live row's heartbeat
        if not self._config_filled:
            # story 7.10a (design review 19): the config path is the hub's fact — the front
            # used to read registry.config_path() and hand it in, and now hands the transport
            # alone. Filled on the session's FIRST open only, and marked attempted whatever
            # the write costs (the sweep's rule below): a later call that only adds a fact
            # never rewrites config, and a config the caller does give outranks the fill.
            self._config_filled = True
            cols.setdefault("config", str(config_path()))
        if cols:
            try:
                store.describe_server(**cols)
            except (sqlite3.Error, db.SchemaError) as e:
                print(f"localagents: startup server-row write skipped: {e}", file=sys.stderr)
        if "client" in facts:
            store.set_client(facts["client"])  # never raises: it prints its own line
        if not self._session_swept:
            # the FIRST call only, and attempted whatever the row's opening cost: today's startup
            # ran the sweep in its own try even when the row could not be opened (both guards
            # name their own failure — tests/test_server.py pins the two lines). Marked attempted
            # on success or failure: the sweep is startup's, and a locked sweep was never
            # retried by the handshake's client write.
            self._session_swept = True
            try:
                store.mark_lost_jobs()
            except (sqlite3.Error, db.SchemaError) as e:
                print(f"localagents: startup lost-job sweep skipped: {e}", file=sys.stderr)
        # the row's id as the writes above left it, read without opening anything: a database
        # that could not be opened was tried by the writes that needed it and named in their
        # own lines; a further try here would add a busy-timeout to a locked startup and say
        # nothing new (review of 7.5: 15 s where startup took 10)
        self._session = store.opened_server_id
        return {"session_id": self._session}

    @data_only
    def beat(self, session_id: str | None) -> None:
        """The session's heartbeat (``store.heartbeat``: move the row's ``updated``, the
        liveness signal the status line and the lost rule read) — the write the sampler's tick
        used to open with, which belongs to the session and not to the tick.

        And it makes sure the hub's own tick is running: with a running loop and no live tick
        task, start one. Outside a loop — a handshake callback, ``atexit``, a smoke run —
        there is nothing to run a tick on and the beat is the whole act. Returns None; an id
        that is not this hub's session is ignored with one stderr line, like every session act."""
        if not self._owns("beat", session_id):
            return
        self._store_of().heartbeat()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop here: the tick waits for a beat that has one to run it on
        if self._tick is None or self._tick.done():
            self._tick = loop.create_task(self._tick_forever())

    async def _tick_forever(self) -> None:
        """The hub's loop around one tick, the shape ``server._sample_endpoint_load`` always
        had: one tick, swallow every failure (the status bar must never take the server
        down), sleep ``LOAD_SAMPLE_S`` — the constant moved with the loop. Started by ``beat``
        alone: whoever hosts a session drives that session's beats, and the hub's work rides
        on them; a hub with no beats has no reason to sample. The reads are call-time on
        purpose: ``LOAD_SAMPLE_S`` through the module so a test can pace the loop, and the
        store through ``store_of`` so a rotating store is the store the next tick works on."""
        while True:
            try:
                await tick.tick_once(self._store_of(), self._reg_of())
            except Exception:  # noqa: BLE001  the status bar must never take the server down
                pass
            await asyncio.sleep(tick.LOAD_SAMPLE_S)

    @data_only
    def close_session(self, session_id: str | None) -> None:
        """The session's end: mark the row stopped (``store.close`` — idempotent, never
        raises; it runs at exit via atexit). An id that is not this hub's session is ignored
        with one stderr line; in this step there is exactly one session, and the argument
        exists so the interface does not change when there are not."""
        if not self._owns("close_session", session_id):
            return
        self._store_of().close()

    def _owns(self, act: str, session_id: str | None) -> bool:
        """True when ``session_id`` is this hub's session; one stderr line and False when it
        is not (the check every session act shares, story 7.5). Before any ``open_session``
        the hub's session is None, and None is that session's id on purpose: calibration and
        the router's own tools start the beat loop without opening a session, and their
        heartbeat was always unconditional (review of 7.5)."""
        if session_id == self.session_id:
            return True
        print(f"localagents: {act} for session {session_id!r}, which is not this hub's, ignored",
              file=sys.stderr)
        return False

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
        # E3) is the live-status IN form (``live.LIVE_STATUS_IN``, story 7.11), not the same-set
        # ``NOT IN`` over ``jobs.TERMINAL_STATUSES``: under ``_V1``'s status CHECK both select the
        # live jobs, but only the IN form's plan is a seek of jobs(status, finished_at) — the
        # NOT IN form walks the whole jobs_created_at index over every job ever run (tests/
        # test_query_plans.py pins both plans).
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

    @data_only
    async def job_requests(self, job_id: str) -> dict[str, Any]:
        """The job's requests rows counted by status (story 7.10f, the smoke's read):
        ``{"total": <rows in requests for the job>, "by_status": {"200": n, ...}}`` — the keys
        are the ``http_status`` as text and a NULL status counts under ``"none"``. Own job or
        another server's alike (the rows are the shared table's); an unknown id answers
        ``unknown_job`` and a store failure ``database_error``, exactly as ``job_record`` and
        ``job_log`` do (interface rule 4). The count itself is ``derive.request_status_counts``,
        beside the table's other readers."""
        store = self._store_of()
        try:
            store.get(job_id)  # the neighbours' unknown_job answer is keyed on its message;
            # the count below reads the shared rows for this process's job and another's alike
        except KeyError as e:
            try:
                row = store.conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone()
            except (sqlite3.Error, db.SchemaError) as db_e:
                return _database_error(db_e)
            if row is None:
                return {"error": "unknown_job", "message": e.args[0]}
        try:
            by_status = derive.request_status_counts(store.conn, job_id)
        except (sqlite3.Error, db.SchemaError) as e:
            return _database_error(e)
        return {"total": sum(by_status.values()), "by_status": by_status}

    @data_only
    async def status_view(self) -> dict[str, Any]:
        """The status line's read for every live session, taking no caller (spec point 7):
        ``{"entries", "loads"}`` — the job entries ``status.collect`` builds, each tagged with
        its owner pid and owner session, and the endpoint header map. The body is
        ``status_view.view()``, story 7.10c; the status line's own process reads the module
        directly and never pays for this one."""
        from . import status_view as _status_view  # call time, like the other bodies (7.10c)
        return _status_view.view()

    @data_only(passthrough=("progress",))
    async def wait(self, job_ids: list[str], timeout_s: float, mode: str = "all",
                   progress: Callable[[Any, Any, str], Awaitable[None]] | None = None,
                   form: str = "jobs") -> dict[str, Any]:
        """Block on jobs — this process's own and another process's alike, the caller cannot
        tell and does not ask (story 7.4b). ``mode`` "all": until every job has settled or
        passed its cap; "any": at the first settled, or when every wait has ended without one.
        Each job's ``timeout_s`` counts from its own admission (jobs.wait's from_admission:
        the queue phase spends no cap; the settle hold applies at it). One entry per id in the
        order given after dedup: ``{"id", "settled": True, "record": <the full record, as
        job_record builds it>}`` or ``{"id", "settled": False, "record": {id, status,
        elapsed_s, num_turns}}``; settled means what wait_jobs' classification meant: an own
        job's ``j.settled``, another process's row in a terminal status.

        ``progress`` is the interface's one non-data argument (spec, interface rule 1 and the
        ``wait`` row): an async sink awaited about once a minute, passed through the data
        check unround-tripped and guarded by the hub (``waits._emit``: a failing sink never
        breaks the wait). ``form`` says which line it gets: "job" — the one-job line,
        ``(elapsed, None, text)``, each wait reports itself (wait_job's line today); "jobs" —
        one reporter task over every id, ``(done, len(job_ids), text)`` (wait_jobs' line
        today, also for one id). "job" is the one-job answer throughout: its entry's record
        is the FULL record whether settled or not (wait_job's and run_agent's reply), built
        exactly once (review of 7.4b). The bad_argument checks (mode, empty job_ids) are the
        tool's arguments and stay in the tool.

        Errors answer the whole call, exactly the two messages and the guards of the code
        before this moved: ``unknown_job`` for an id nowhere (before any waiting, with
        store.get's message) or a row that vanished mid-wait (``f"unknown job '{jid}'"``);
        ``database_error`` wherever the old task scan and classification guard answered it —
        inside the hub that is the except around the raising builders (_job_summary,
        _row_summary), so a settled record that cannot be built is the whole reply and no
        is_database_error test over a task result is needed (review of 7.4a)."""
        store = self._store_of()
        # an id given twice is one job: dedup once here so the wait, the progress total and the
        # classification below all count it once (review 3.9A, A1)
        job_ids = list(dict.fromkeys(job_ids))
        # split the ids: in-process wait on their events, foreign on their rows; an unknown id
        # anywhere answers unknown_job before any waiting (as wait_jobs did)
        try:
            foreign_ids = [jid for jid in job_ids if jid not in store.jobs]
            for jid in foreign_ids:
                if store.conn.execute("SELECT id FROM jobs WHERE id = ?", (jid,)).fetchone() is None:
                    try:
                        store.get(jid)  # never returns: its message names the known jobs
                    except KeyError as e:
                        return {"error": "unknown_job", "message": e.args[0]}
        except (sqlite3.Error, db.SchemaError) as e:
            return _database_error(e)  # a failed row read is never an unknown_job (story 1.9 item 6)
        in_process_ids = [jid for jid in job_ids if jid not in foreign_ids]

        tasks: list[asyncio.Future[Any]] = []
        foreign_tasks: dict[str, asyncio.Future[Any]] = {}
        reporter: asyncio.Future[Any] | None = None
        try:
            if form == "jobs" and progress is not None:
                # the waits report nothing themselves: one reporter covers every id (review of 1.10, D2)
                reporter = asyncio.ensure_future(waits._report_many(store, job_ids, progress))
            if form == "job":
                # the one-job line: every wait reports itself, this process's job through
                # store.wait's own reporter (wait_job's exact call), another process's through
                # _wait_foreign's sink
                tasks.extend(asyncio.ensure_future(
                    store.wait(jid, timeout_s, progress=waits._progress_reporter(store, progress),
                               settle=True, from_admission=True)) for jid in in_process_ids)
            elif in_process_ids:
                tasks.append(asyncio.ensure_future(store.wait_many(in_process_ids, timeout_s, mode=mode,
                                                                   settle=True, from_admission=True)))
            for jid in foreign_ids:
                foreign_tasks[jid] = asyncio.ensure_future(
                    waits._wait_foreign(jid, timeout_s, progress if form == "job" else None, store,
                                        lambda row: _row_summary(store.conn, row)))
            tasks.extend(foreign_tasks.values())
            # Each job's cap counts from its own admission (wait_many's per-job waits, and
            # _wait_foreign's): mode="all" waits for every task; mode="any" until one job is over,
            # or every task has ended without one (wait_many's own rule, across both kinds). No
            # timeout here: a queue phase has no deadline, so no fixed belt can bound the call;
            # every task ends at its job's settle, its cap, or its job leaving the queue.
            pending = set(tasks)
            while pending:
                ended, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED if mode == "any" else asyncio.ALL_COMPLETED)
                if mode == "any" and any(waits._a_job_is_over(f) for f in ended):
                    break
        finally:
            # asyncio.wait never cancels its tasks, and a cancel of this call (the client's Esc or
            # request timeout) lands here: every task is cancelled and awaited to the end on every
            # path, so no wait_many and no _wait_foreign outlives the call (review of 1.10, D1:
            # they polled and swept until timeout_s). wait_many's own finally drops its _done
            # waiters; a cancel landing during this await is re-raised once it is done. The
            # progress reporter goes the same way (row 5 of 1.10a).
            await waits._cancel_and_await(tasks + ([reporter] if reporter is not None else []))
        for f in tasks + ([reporter] if reporter is not None else []):
            exc = None if f.cancelled() else f.exception()
            if isinstance(exc, (sqlite3.Error, db.SchemaError)):
                return _database_error(exc)
            if exc is not None:
                raise exc  # not the database's failure and not a refusal: a bug, let it raise
        try:
            # classify every id by where it stands now, not by the task returns: a cancelled or
            # still-pending task says nothing about the job. settled as before: a job still in
            # run_job's finally has an incomplete record (review of 1.7, finding 1)
            entries: list[dict[str, Any]] = []
            for jid in job_ids:
                if form == "job":
                    # the one-job answer is ONE full record, built once (review of 7.4b, probe
                    # 3b): this process's job as job_record builds it, settled or not; another
                    # process's is the record its wait already built from the row it stopped
                    # on (or that wait's unknown_job for a row that vanished)
                    if jid in store.jobs:
                        j = store.jobs[jid]
                        entries.append({"id": jid, "settled": j.settled, "record": _job_summary(store.conn, j)})
                        continue
                    f = foreign_tasks.get(jid)
                    if f is not None and f.done() and not f.cancelled():
                        got = f.result()
                        if "status" not in got:
                            return got
                        entries.append({"id": jid, "settled": got["status"] in TERMINAL_STATUSES,
                                        "record": got})
                        continue
                if jid in store.jobs:
                    j = store.jobs[jid]
                    if j.settled:
                        entries.append({"id": jid, "settled": True, "record": _job_summary(store.conn, j)})
                    else:
                        entries.append({"id": jid, "settled": False,
                                        "record": waits._unsettled_record(jid, j.status, j.started_at,
                                                                          j.created_at, j.finished_at,
                                                                          j.num_turns)})
                else:
                    row = store.conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
                    if row is None:
                        return {"error": "unknown_job", "message": f"unknown job '{jid}'"}
                    if row["status"] in TERMINAL_STATUSES or form == "job":
                        # form "job" is the full record on every path (review of 7.5): also for
                        # a wait whose task was cancelled or whose job left this process mid-wait
                        entries.append({"id": jid, "settled": row["status"] in TERMINAL_STATUSES,
                                        "record": _row_summary(store.conn, row)})
                    else:
                        entries.append({"id": jid, "settled": False,
                                        "record": waits._unsettled_record(
                                            row["id"], row["status"], row["started_at"], row["created_at"],
                                            row["finished_at"], row["num_turns"])})
        except (sqlite3.Error, db.SchemaError) as e:
            # a settled job's derive reads failing makes the whole record incomplete: answer
            # database_error for the call rather than hand back a partial list (story 1.9a row 1;
            # the hub-internal answer for what wait_jobs' is_database_error scans guarded —
            # the builders raise here where job_record returned the dict)
            return _database_error(e)
        return {"jobs": entries}

    @data_only
    async def wait_admitted(self, job_id: str) -> dict[str, Any]:
        """The queue phase alone (spec design review 19, "Waiting for admission", story 7.10a):
        answers ``{"admitted": <bool>}`` when the job leaves its queue — ``True`` when it left
        by its admission, ``False`` when it left without one (dropped, cancelled while
        queued). No progress sink and none passed through: the tool waits report through
        ``wait``; this act's caller (calibration, whose ``server._wait_admitted(job, None)``
        this replaces) never had one. An unknown job raises the store's ``KeyError``, like
        ``report``. The body is ``waits.wait_admitted``."""
        return await waits.wait_admitted(self._store_of(), job_id)

    # ----- fleet and config acts (story 7.6) -----

    @data_only
    async def fleet_view(self) -> dict[str, Any]:
        """The fleet's listing: every configured endpoint with its probe, the queue's facts,
        the sampler defaults, and the store's failures named as ``facts_error``. The whole of
        ``list_models`` of before this moved except the two keys that are the front's own
        process fact and text (spec 7.6: ``server_cwd``, ``guidance`` stay there). The config
        is read at call time through ``reg_of``, as the tool called ``_reg()`` every call.
        The body is ``fleet.fleet_view``; a successful view (even one with ``facts_error``)
        replaces the look this hub remembers for ``run_agent``."""
        view = await fleet.fleet_view(self._store_of(), self._reg_of())
        self._look = look.Look(at=time.time(), seen=look.seen_in(view))
        return view

    @data_only
    async def fleet_brief(self) -> dict[str, Any]:
        """The short listing for repeating the look before ``run_agent``: builds the full view
        ONCE through ``fleet_view`` (one probe round) and derives ``fleet.brief`` from it, with
        ``valid_s`` saying how long the look stays good. No second read of the store or the
        endpoints, and no state handed back to the front."""
        view = await self.fleet_view()
        return {**fleet.brief(view), "valid_s": look.LOOK_VALID_S}

    @data_only
    async def endpoint_load(self, name: str) -> dict[str, Any]:
        """One endpoint's liveness and load facts (story 7.10e build 2): the config's entry by
        name and one probe — the calibration runner's foreign-load guard's sample, which
        ``fleet_view`` would answer at the cost of probing every endpoint and re-reading the
        config, the queue, the scorecard and the manifest for two keys (design review E9).
        An unknown name is the ``unknown_endpoint`` refusal shape. The body is
        ``fleet.endpoint_load``."""
        return await fleet.endpoint_load(self._reg_of, name)

    @data_only
    async def register_endpoint(self, name: str, base_url: str, backend: str, host: str,
                                notes: str) -> dict[str, Any]:
        """Add or update an endpoint in the config and probe it. The whole of the tool of
        before this moved: the edit goes through ``registry.update_local`` — load, edit and
        save under one lock, so two sessions writing at the same moment cannot lose one
        another's change (the story's one behaviour change) — and the probe follows outside
        the lock. The body is ``fleet.register_endpoint``."""
        return await fleet.register_endpoint(self._reg_of, name, base_url, backend, host, notes)

    @data_only
    async def set_sampling(self, endpoint: str, model: str,
                           sampling: dict[str, Any] | None) -> dict[str, Any]:
        """Set or remove a sampler default entry and answer what each model now gets. The
        whole of the tool of before this moved, the four ``bad_argument`` checks included:
        two of them need the config, so one tool's checks stay in one place, with the edit
        they guard. The edit goes through ``registry.update_local`` like the register act's.
        The body is ``fleet.set_sampling``."""
        return await fleet.set_sampling(self._reg_of, endpoint, model, sampling)

    @data_only
    async def complete(self, request: dict[str, Any]) -> dict[str, Any]:
        """One-shot completion on a model endpoint: resolve, request body, levers, auth
        headers, the POST to ``/v1/messages``, its error shapes and the reply — everything
        ``local_complete`` did after its own argument checks, which stay in the front (they
        need no config). ``request`` carries ``prompt``, ``model``, ``endpoint``, ``system``,
        ``max_tokens``, ``effort`` and ``sampling`` (the merged call dict, temperature folded
        in, or None). The endpoint's address and key never leave the hub side. The body is
        ``fleet.complete``."""
        return await fleet.complete(self._reg_of, request)

    # ----- submit (story 7.7a) -----

    @data_only
    async def submit(self, request: dict[str, Any]) -> dict[str, Any]:
        """Start a job: the whole of ``start_job``'s decision side (spec "Settled by the
        design review", 1 and 2) — the five argument checks, the OpenCode policy refusal, the
        router guards and the routing or the named resolution, the record with its queue entry
        and ticket, the first admission and the ``admit='now'`` lost-race drop, the levers and
        the resolution kept on the live record. ``request`` carries every argument as plain
        data (the brief's key holds ``{"text": ...}`` with a pointer resolved by the front, or
        ``{"error": <the brief_unresolved dict>}``, which refuses only a routed job; the cwd is
        the front-resolved label and the hub never touches the file system with it); a missing
        key means what that parameter's default meant in ``start_job``.

        The reply is the job's ``{"id", "admitted"}`` since 7.7c — the session's settings are
        resolved by the act onto the live record and reach the front as the grant of
        ``wait_turn``, not as a keyword set — or, for every refusal, exactly the dict
        ``JobRefused`` carried today, which has no ``id`` (the lost-race ``would_queue`` names
        the dropped job in its message only, as today). The body is ``submit.submit``; the
        module is imported inside because it reads this module's helpers."""
        from . import submit as _submit  # call time: hub.submit imports _database_error from here
        return await _submit.submit(self._store_of(), self._reg_of, self._shim_of, request,
                                    self._look_of)

    # ----- the turn (story 7.7b) -----

    @data_only
    async def wait_turn(self, job_id: str) -> dict[str, Any]:
        """The front's turn at the queue (spec point 15, the grant of design review 1):
        ``{"turn": "granted", "grant": <the session's settings as plain data>}`` when the
        session is the front's to run — at once for a job ``submit`` admitted, with no
        suspension — or ``{"turn": "ended"}`` when the job left without one; a call for a
        turn that is not ``pending`` is refused with ``bad_argument`` and changes nothing.
        Between lies today's ``admit_or_wait`` loop, and the grant is built from the
        resolution the wake admitted, on the live record, before the turn says granted. The
        grant carries the relay URL (the relay's own ``base_url_for``, 7.7c): ``shim_of`` is
        passed as ``submit`` passes it. The body is ``turn.wait_turn``; the module is
        imported inside because it reads this one's helpers, as with ``submit``."""
        from . import turn as _turn
        return await _turn.wait_turn(self._store_of(), job_id, self._shim_of)

    @data_only
    async def cancel(self, job_id: str) -> dict[str, Any]:
        """Mark the cancel as asked and drop a queued job there and then, through the one
        settle; ``{"session": <bool>}`` says whether a task is left to stop — true only for
        a job whose status is ``running``, so a done job in its teardown answers false and
        its task is untouched. Nothing in it suspends: the front goes from the answer, with
        no suspension between, to cancelling its own task when told and into the settle
        hold. Today's unknown and foreign refusals answer the whole call. The body is
        ``turn.cancel``."""
        from . import turn as _turn
        return await _turn.cancel(self._store_of(), job_id)

    @data_only
    def turn_over(self, job_id: str) -> None:
        """The front's done callback for every job's task (a plain act, like the session
        acts): wake the queue, and for a job still ``queued`` and not settled end it as a
        cancelled ``wait_turn`` would — ``cancelled while queued`` in the row when a cancel
        was asked, the in-memory ``server exited while queued`` otherwise. Never raises:
        a done callback's exception would vanish into asyncio. The body is ``turn.turn_over``."""
        from . import turn as _turn
        _turn.turn_over(self._store_of(), job_id)

    # ----- report (story 7.8b) -----

    @data_only
    def report(self, job_id: str, events: list[dict[str, Any]]) -> None:
        """What a session wrote during its job, in one act (spec "Settled by the design
        review", 17): a list of typed events — ``log`` (a transcript line), ``event`` (a raw
        SDK message), ``tool_call`` and ``tool_result`` (the two rows, with the job side's
        wall-clock time) and ``state`` (the fields the session assigned, under the wire names
        of ``hub.report.STATE_FIELDS``; ``write`` says whether the row is rewritten as
        ``Job.changed()`` does) — checked whole, then applied in order through the ``Job``
        methods that own those writes. In process each call is applied before it returns, so
        rows, the transcript and every in-process reader see what they saw today, in order.

        A plain call, like the session acts: the runner makes it mid-session on the event
        loop, and step 2's client may join calls. An unknown job raises the store's
        ``KeyError``, an unknown kind or field ``ValueError`` — a caller's bug, never a
        reply. A store failure on a row or a tool call is swallowed into the ``[db-error]``
        line those methods already write; a failing transcript write raises, as it did at the
        harness. The act does not look at the job's status. The body is ``report.report``."""
        from . import report as _report
        _report.report(self._store_of(), job_id, events)

    # ----- the ending (story 7.9b) -----

    @data_only
    async def begin(self, job_id: str) -> dict[str, Any]:
        """The session starts (spec "Settled by the design review", 18): what ``run_job``'s
        first lines did before this moved, in their order — status ``running``,
        ``started_at``, the row write, then the endpoint's counters kept on the live record
        for ``finish``'s delta. Answers ``{"started_at": ...}``, which the runner's timeout
        and cancel wording reads. Nothing suspends between ``wait_turn``'s answer and the
        first line of this act; the metrics read is the first suspension, as before the move,
        and a cancel landing in it lands in the runner's ``try``. What the metrics read
        raises, this act raises: the runner makes it a failed job, as today. An unknown job
        raises the store's ``KeyError``, like ``report``. The body is ``run.begin``."""
        from . import run as _run
        return await _run.begin_act(self._store_of(), job_id)

    @data_only
    async def finish(self, job_id: str, diff: dict[str, Any] | None) -> None:
        """The finish step's hub half (spec point 18): the metrics delta with its
        ``[metrics]`` / ``[metrics-error]`` lines, then the gates, the speed sample and the
        curve from ``diff`` — the job's tree as the runner read it (None: no tree;
        ``{"unread": True}``; the names with the text; the names with the size alone — design
        review 18). It never raises: a store or endpoint failure costs the evidence, not the
        job. The worktree is finished by the job side after this act, so its lines follow
        these. The body is ``run.finish``."""
        from . import run as _run
        await _run.finish_act(self._store_of(), job_id, diff)

    @data_only
    def close(self, job_id: str, ending: dict[str, Any]) -> None:
        """The runner's last act (spec point 18), a plain call: the worktree's final record
        (``ending`` is ``{"worktree": <dict or None>, "status", "error", "finished_at"}``: the
        runner's decision rides here as well as in the ``ended`` event, so this act alone
        ends the job when that event's call was lost), then the tail through the one
        settle — the transcript row, the done event, the row write, in that order (the
        terminal row arrives only after the finish step's lines and the absorbed cancel
        lines: ``hub/waits.py`` reads that order). It never raises, and the done event is set
        even when the transcript row or the row write fails: the ending must never strand a
        job. The body is ``run.close``."""
        from . import run as _run
        _run.close_act(self._store_of(), job_id, ending)

    # ----- the router's tools (story 7.10d) -----
    #
    # Six of the router's seven MCP tools keep their argument checks, their reads of the
    # caller's files and their replies' wording, and call the acts below (spec design review
    # 19, "The router's tools call acts (7.10d)"): the bodies are ``hub/routing.py``, moved
    # from ``router/mcp.py`` as they were. The seventh tool, ``calibrate``, is 7.10e's.

    @data_only
    async def definitions_get(self) -> dict[str, Any]:
        """The ``definitions`` tool's ``get`` branch: the newest version and document as plain
        data, the stored document's failure as ``database_error``. The body is
        ``routing.definitions_get``."""
        from . import routing as _routing  # call time, like the other bodies
        return await _routing.definitions_get(self._store_of())

    @data_only
    async def definitions_save(self, document: dict) -> dict[str, Any]:
        """The ``definitions`` tool's ``set`` branch after the tool's own ``validate``: seed the
        default if the store is fresh, append the proposed document, answer the saved version.
        The body is ``routing.definitions_save``."""
        from . import routing as _routing
        return await _routing.definitions_save(self._store_of(), document)

    @data_only
    async def dry_run(self, document: dict, briefs: list[list[str]]) -> dict[str, Any]:
        """The ``definitions`` tool's dry run after the tool's own ``validate``, briefs check
        and reads of the caller's files: score every brief under the saved and the proposed
        document, answer the moves and the undetermined rates. ``briefs`` is
        ``[[name, text], ...]`` in the caller's order — the texts already read and pointer-resolved by the tool. The body
        is ``routing.dry_run``."""
        from . import routing as _routing
        return await _routing.dry_run(self._store_of(), self._reg_of, document, briefs)

    @data_only
    async def preflight(self, request: dict[str, Any]) -> dict[str, Any]:
        """What dispatch would decide for a brief right now, the tool's whole body after its
        priority check and its pointer read: the config and router-entry checks, the
        definitions load, the ``avoid_job`` lookup and its refusal, the scoring and
        ``dispatch.decide``. ``request`` is ``{"text", "priority", "avoid_job"}``, the text
        the tool resolved from the caller's file as data. The body is ``routing.preflight``."""
        from . import routing as _routing
        return await _routing.preflight(self._store_of(), self._reg_of, request)

    @data_only
    async def scorecard_view(self, request: dict[str, Any]) -> dict[str, Any]:
        """The ``scorecard`` tool's one call: the rows, the pass when ``recompute``, the
        per-row assembly. ``request`` carries ``{"endpoint", "recompute", "history",
        "installed", "labels"}`` — the installed set's version and the recompute's probe
        labels are facts of the tool's own probe-set file read and ride in it. The body is
        ``routing.scorecard_view``."""
        from . import routing as _routing
        return await _routing.scorecard_view(self._store_of(), request)

    @data_only
    async def explain(self, job_id: str) -> dict[str, Any]:
        """The ``explain`` tool's whole body: a job's row and routing ticket as data, with
        the ``unknown_job``, ``no_ticket`` and ``database_error`` refusals the tool answered
        before the move. The body is ``routing.explain``."""
        from . import routing as _routing
        return await _routing.explain(self._store_of(), job_id)

    @data_only
    async def queue_view(self, request: dict[str, Any]) -> dict[str, Any]:
        """The ``queue`` tool's view branch: the config's real endpoints (the endpoint filter
        and its ``unknown_endpoint`` refusal read the config, so they are the act's), each
        one's sessions, running and queued facts. ``request`` is ``{"endpoint": <name or
        None>}``. The body is ``routing.queue_view``."""
        from . import routing as _routing
        return await _routing.queue_view(self._store_of(), self._reg_of, request)

    @data_only
    async def drop(self, job_id: str) -> dict[str, Any]:
        """The ``queue`` tool's ``drop`` branch: remove a stale or stuck queue entry by hand
        (``queue_mod.drop``, the owner) and answer ``{"dropped", "job_id"}``. The body is
        ``routing.drop``."""
        from . import routing as _routing
        return await _routing.drop(self._store_of(), job_id)

    @data_only
    async def job_brief(self, job_id: str) -> dict[str, Any]:
        """What the ``verdict`` tool needs before it reads the job's pointer brief (7.10d,
        design review 19): ``{"task", "cwd", "ticketed"}`` for a job in the store's database —
        any server's job — and the ``verdict`` tool's own ``unknown_job`` for an id nowhere.
        The body is ``routing.job_brief``."""
        from . import routing as _routing
        return await _routing.job_brief(self._store_of(), job_id)

    @data_only
    async def verdict(self, request: dict[str, Any]) -> dict[str, Any]:
        """The ``verdict`` tool's body after its probe-set read and the ``job_brief``/pointer
        steps: ``feedback.apply_verdict`` over the store and the config, with the brief the
        tool resolved as ``{"text"}`` or ``{"error"}`` (or None for a ticketed job without a
        correction). ``request`` is ``{"job_id", "accepted", "dimensions", "correction",
        "brief", "set_version"}``. The body is ``routing.verdict``."""
        from . import routing as _routing
        return await _routing.verdict(self._store_of(), self._reg_of, request)

    # ----- calibration (story 7.10e build 1) -----

    @data_only
    async def calibration_running(self, endpoint: str) -> dict[str, Any]:
        """The endpoint's unfinished run's id — ``_open_run_of``'s SQL whole, moved from
        ``router/mcp.py`` (story 7.10e build 2): the tool's "already running" pre-check is this
        act plus the job-side lock half (``calibrate.lock_held``), and it writes nothing, as
        today. Reply ``{"run_id": <id or None>}``; the lock file is the caller's (point 9 — a
        stale lock is not an open run, and the row alone cannot tell). The body is
        ``calibration.running_run``."""
        from . import calibration as _calibration  # call time, like the other bodies
        return _calibration.running_run(self._store_of(), endpoint)

    @data_only
    async def calibration_plan(self, request: dict[str, Any]) -> dict[str, Any]:
        """Everything ``run`` does before the estimate that touches the config, the endpoint or
        the store, and the facts the estimate is computed from (spec point 19's 7.10e bullet,
        story 7.10e build 2): the endpoint checks and their refusals, the opening probe, the
        scorecard row unless a reset is asked, the capacity curve and the throughput probe that
        fills it, the resumed run and its finished probes, and the two config values the probes
        need (``allowed_tools``, ``max_turns``). It writes what an estimate writes today and no
        run row — ``calibration_open`` keeps the reset and the run opening. The manifest stays
        job side: the request carries the tier's plan as data (``probes``, ``skipped``), so
        ``no_probes`` is answered before any write, at the point in the order where ``run``
        refuses it today. The body is ``calibration.plan``; it reads the config through
        ``reg_of``."""
        from . import calibration as _calibration  # call time, like the other bodies
        return await _calibration.plan(self._store_of(), self._reg_of, request)

    @data_only
    async def calibration_open(self, request: dict[str, Any]) -> dict[str, Any]:
        """The run row: the reset when asked (archive the live row by command, open a fresh
        one) and the run's opening — the newest unfinished run for the row, tier and set
        version resumed with its ``started``, else a new ``running`` row (spec point 19's
        7.10e bullet: "``calibration_open(request)`` does the reset when asked and writes the
        run row"). No refusals: open writes or resumes; the only refusal in this stretch is
        the runner's lock, job side, taken after the run row exists. Request and reply keys
        are the act body's contract (``t/REVIEW-7.10e-design.md`` Part 2, plus ``row_id``:
        the row the run opened on, the fresh one after a reset). The body is
        ``calibration.open_run``; it reads no config — ``calibration_plan`` (build 2) carries
        every step that does."""
        from . import calibration as _calibration  # call time, like the other bodies (7.10c)
        return _calibration.open_run(self._store_of(), request)

    @data_only
    async def calibration_state(self, run_id: str) -> dict[str, Any]:
        """The run's results: ``{"results": [{"probe_id", "status", "seconds"}]}`` — one
        SELECT over ``calibration_results`` (spec point 19's 7.10e bullet: "the loop's four
        reads (earlier results, the seconds for the revised estimate, the unreliable set,
        completeness) become pure functions over that answer"). The pure functions live job
        side with the loop; a run of N probes calls this at four fixed points, never per
        probe. The body is ``calibration.run_state``."""
        from . import calibration as _calibration
        return _calibration.run_state(self._store_of(), run_id)

    @data_only
    async def calibration_result(self, run_id: str, result: dict[str, Any]) -> None:
        """One probe's result row: ``INSERT OR REPLACE`` keyed ``(run_id, probe_id)``, so a
        rerun replaces its probe's reading (spec point 19's 7.10e bullet:
        "``calibration_result(run_id, result)`` … write[s]"). ``result`` is the
        ``ProbeOutcome``'s fields as data: ``probe_id``, ``job_id``, ``status``, ``seconds``,
        ``reason``. No reply, no refusals — the moved statement returned nothing. The body is
        ``calibration.write_result``."""
        from . import calibration as _calibration
        _calibration.write_result(self._store_of(), run_id, result)

    @data_only
    async def calibration_facts(self, run_id: str, facts: dict[str, Any]) -> None:
        """The run's row's thinking/effort facts (spec point 19's 7.10e bullet:
        "``calibration_facts(run_id, facts)`` write[s]"). Today's UPDATE is keyed by the row
        id, the act is keyed by the run id, so the body resolves the run's row first.
        ``facts`` is the whole reading: ``default_thinking``, ``thinking_switch``,
        ``effort``; the whole-reading-or-nothing rule stays with the runner, which calls this
        only when all five levers passed. The body is ``calibration.write_facts``."""
        from . import calibration as _calibration
        _calibration.write_facts(self._store_of(), run_id, facts)

    @data_only
    async def calibration_close(self, run_id: str, outcome: dict[str, Any]) -> dict[str, Any]:
        """The terminal writes and the pass (spec point 19's 7.10e bullet:
        "``calibration_close(run_id, outcome)`` does the terminal writes and the pass and
        answers the row's fresh speed factor"): the run row's ``status``/``actual_s``/
        ``finished`` — both clock fields stamped here, from one reading against the run's
        ``started`` — and on ``complete`` the row's ``set_version``, the scorecard pass and
        the fresh ``speed_factor`` read. ``outcome`` is ``{"status", "set_version",
        "labels"}``: the runner's decision from the pure functions and the manifest's labels
        as data. Reply ``{"status", "speed_factor"}`` — the status beside the factor is the
        cut's settled answer for the command's exit code and the tool's reply, which read
        today's final status back from the run row after the run returned. No refusals; the
        body is ``calibration.close_run``."""
        from . import calibration as _calibration
        return _calibration.close_run(self._store_of(), run_id, outcome)

