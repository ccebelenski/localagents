"""In-memory job store with on-disk logs."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import db, derive
from .paths import state_dir  # re-exported: jobs.state_dir is the long-standing import (3.10f-1; 7.8a moved the definition to paths)
from .hub import live  # server liveness: the window and the rules, story 7.1


# A job directory is named by the job's id (a uuid, since 3.10f-1) or by the old
# ``<YYYYMMDD>-<HHMMSS>-<hex>`` stamp (4 hex under the very old ids, 8 under the retired name);
# prune touches nothing else.
_JOB_DIR = re.compile(r"^(\d{8}-\d{6})-[0-9a-f]{4,}$")
_UUID_DIR = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")  # a structural uuid4, not any 36 hex-or-dash chars (review of 3.10f-1, O4)


def _newest_mtime(p: Path) -> float:
    """When anything in the directory was last written: the newest mtime of the directory
    itself and its direct children (the transcript, a debug dump). A child that cannot be
    stat'ed is skipped; a directory that cannot be stat'ed propagates its OSError."""
    newest = p.stat().st_mtime
    for child in p.iterdir():
        try:
            newest = max(newest, child.stat().st_mtime)
        except OSError:
            continue
    return newest


def prune(days: int, now: float | None = None, dry_run: bool = False) -> list[Path]:
    """Delete job directories with nothing written for more than ``days``; returns what was (or
    with ``dry_run`` would be) removed.

    A directory is a job's when its name is a uuid (the job's id, the one key since 3.10f-1) or
    the old ``YYYYMMDD-HHMMSS-<hex>`` stamp; a name that is neither is left alone whatever its
    age, and so is a plain file. **The age is mtime**, the newest among the directory itself
    and its direct children: the age a prune wants is how long since the last write, and the
    old name's stamp was only a proxy for the directory's creation time (ruling (n) of the 3.10
    discussion — the files have real timestamps). A running job keeps writing its transcript,
    so it never reaches any sane cutoff; a finished job that wrote nothing at all is stamped by
    the directory's creation, which is when the job started.

    The trap: anything outside the job that touches its directory rejuvenates it — opening and
    saving a transcript in an editor, a backup tool that rewrites mtimes, a recursive walk that
    updates atimes on a filesystem mounted with ``noatime`` off and ``strictatime`` on. Prune
    trusts mtime; the operator's own reads are not free.

    ``days <= 0`` disables pruning (a job can run for at most about 28 hours, so any sane cutoff
    is past every live job of every server on the machine)."""
    if days <= 0:
        return []
    cutoff = (now if now is not None else time.time()) - days * 86400
    root = state_dir() / "jobs"
    out: list[Path] = []
    for p in sorted(root.iterdir()) if root.is_dir() else []:
        if not p.is_dir() or not (_JOB_DIR.match(p.name) or _UUID_DIR.match(p.name)):
            continue
        try:
            written = _newest_mtime(p)
        except OSError:  # a directory this process cannot stat is not proven old
            continue
        if written < cutoff:
            out.append(p)
            if not dry_run:
                shutil.rmtree(p, ignore_errors=True)
    return out


# How often a blocking wait sends a progress notification (well under Claude Code's idle timeouts).
PROGRESS_INTERVAL_S = 60.0

# How long a blocking wait goes on past its cap for a job held there (held_at_cap): the end of
# a session is not instant. The SDK's close waits up to ~20 s (5 s for its write lock, 5 s for
# the CLI's graceful exit, then SIGTERM +5 s, SIGKILL +5 s; 5.04-5.07 s measured on three
# timeouts), then run_job's finally runs the after-metrics probe (probe_timeout_s, 2.5 s by
# default), the feedback gates (git reads, each capped at 60 s, milliseconds in practice) and
# finish_worktree before it settles; a run_agent wait also covers the preamble the session's
# clock started after (the metrics probe, the worktree). 120 s holds all of that with margin,
# and still lets a hung teardown go: past it the wait returns what there is.
SETTLE_BACKSTOP_S = 120.0

# The statuses that mean the job is over: Job.done reads it, and so do the hub's waits and
# views (hub/waits.py, hub/core.py name this tuple) — one list, so the two can never
# disagree. The front's copy (server._TERMINAL_STATUSES) went in story 7.10a.
# ``dropped`` (router 11, design §7 "Accepted"): the job left the queue without a session; its
# ``error`` names the cause and ``started_at`` stays null.
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled", "timeout", "lost", "dropped")

# The job is live (story 7.11): the complement of the tuple above. The owner is hub/live.py, not
# here — this module imports live at its top for the sweep's rules, so live importing this module
# back is a cycle (a process importing jobs or hub.core first dies at load; verified by experiment
# for the story) — and this module adds no new import from hub/ for the fact either: the re-export
# rides the ``live`` name already imported. The SQL fragment is live.LIVE_STATUS_IN, used by the
# statements below and by the queue, the hub's views and the monitor's reads. tests/test_jobs.py
# pins the two tuples against the schema's CHECK.
LIVE_STATUSES = live.LIVE_STATUSES

# Server liveness — the heartbeat window and the three rules — is owned by ``hub.live``
# (story 7.1): the lost sweep's candidates are the rows NOT ``live.LIVE_OWNER`` and dead ones
# are ``live.sweep_is_dead``; the queue and the views read the same owner.


def oldest_first(job: "Job") -> tuple[bool, float]:
    """Sort key for in-process jobs, oldest first: a None created_at is the oldest, as a NULL
    created_at is in the row listing (review of 1.8, finding 7)."""
    return (job.created_at is not None, job.created_at or 0.0)


def in_queue(job: "Job") -> bool:
    """The job waits in this process's queue: `queued`, not admitted, and its turn still
    open (`pending` before the handover, `waiting` while the ``hub.wait_turn`` call is
    inside its loop). A granted turn means the session was handed over and a settled one
    means the job left; the turn replaced the front's task as the live signal in story 7.7b
    (spec point 15): the task lives in the front's own table now, and a task that ends while
    the job is still queued settles it (``hub.turn_over``'s net), so a blocking wait's queue
    phase (wait_through_queue) never outlasts the handover that would end it."""
    return (job.status == "queued" and not job._admitted.is_set()
            and job._turn in ("pending", "waiting"))


async def wait_through_queue(job: "Job", progress: Callable[["Job"], Awaitable[None]] | None = None,
                             interval_s: float | None = None) -> None:
    """A blocking wait's queue phase (design §7 "Accepted"): while the job is in_queue, wait with
    no deadline (the caller's own cancel bounds it; admit='now' is the way not to wait),
    awaiting `progress` every interval (the server's reporter says `queued #n, ~m min`). The
    wait is on the two events alone — the admission and the settle (story 7.7b): it returns at
    the admission or at the settle (dropped, cancelled while queued, server exited while
    queued), and a task gone while the job was still queued is a settle too (``hub.turn_over``),
    which is what the job's queue task used to signal by ending.
    JobStore.wait(from_admission=True) runs it before its cap starts."""
    if interval_s is None:
        interval_s = PROGRESS_INTERVAL_S  # read at call time so tests can shorten it
    while in_queue(job):
        waits = [asyncio.ensure_future(job._admitted.wait()), asyncio.ensure_future(job._done.wait())]
        try:
            done, _ = await asyncio.wait(waits, timeout=interval_s,
                                         return_when=asyncio.FIRST_COMPLETED)
        finally:
            for f in waits:  # asyncio.wait does not cancel them; this phase always does
                f.cancel()
        if not done and progress is not None and in_queue(job):
            await progress(job)


def held_at_cap(job: "Job", wait_start: float, wait_span: float, now: float) -> bool:
    """The wait-cap rule: a blocking wait whose cap passes while the job is already over its
    own session deadline, or done but not yet settled, waits for the settled record (up to
    SETTLE_BACKSTOP_S); it never hands back `running` for a job whose session has ended or is
    being torn down. A wait whose cap passes while the session is genuinely still inside its
    own deadline returns the unsettled record (a caller who asked for less than the job's
    time is not held).

    Held: the job is done but not settled (run_job's finally is running); its cancel was
    requested (the session is being torn down); its session is over (a ResultMessage arrived
    with no background task alive: the CLI is exiting; a result that background tasks hold
    open is not, the harness takes another turn when they end);
    the session's deadline has passed (the SDK is closing the CLI, ~5 s, before the runner even
    writes `timeout`); or the wait began before the session's clock did and asked for at least
    the session's timeout — run_agent's case: its wait counts from admission, the session's
    deadline is armed after the preamble, so `wait_s` == `timeout_s` reaches the cap a moment
    before the deadline it was meant to cover. Times are time.monotonic()."""
    if job.settled:
        return False
    if job.done or job._cancel_requested or job._session_over:
        return True
    deadline, span = job._session_deadline, job._session_timeout_s
    if deadline is None or span is None:
        return False  # no session yet (queued, or the preamble): the cap stands
    if now >= deadline:
        return True
    return deadline - span >= wait_start and span <= wait_span


@dataclass
class Job:
    id: str  # uuid4 (db.new_uuid): the job_id every tool takes, and the job directory's name
    task: str
    model: str
    endpoint: str
    base_url: str
    cwd: str
    run_cwd: str
    isolation: str
    status: str = "queued"  # queued|running|succeeded|failed|cancelled|timeout|lost|dropped
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    session_id: str | None = None
    result: str | None = None
    error: str | None = None
    num_turns: int = 0
    compactions: int = 0  # the harness's compact_boundary messages (story 1.11)
    worktree: dict[str, Any] | None = None
    last_activity: str = ""
    log_dir: str = ""
    dump: bool = False
    log_events: bool = False  # write events.jsonl (every SDK message); debugging only
    context: int | None = None  # backend context window handed to the session
    metrics: dict[str, Any] | None = None  # llama.cpp /metrics delta over the job (endpoint-wide)
    # router 1 (router-design spec §13): priority comes from the caller, never from the brief's
    # scoring (§5: priority is not a dimension); calibration marks a calibration probe job;
    # gates is the gate feed's verdicts, NULL until the router's build writes one.
    priority: str = "normal"  # urgent|normal|background
    calibration: bool = False
    gates: dict[str, Any] | None = None
    # router 12 (design §4 "Consumer requirement"): {"router": <entry name>, "reason": <the one
    # line>, "pool": <pool name or None>} for a job the router placed; None for a named job.
    # The job's model/endpoint/base_url are always the real row's, never the router entry's.
    routed_by: dict[str, Any] | None = None
    # Epic 6.4: the harness the session runs in (harnesses.names()), and the coordinator's own
    # session id when its client sent one with the call (OpenCode does; Claude Code is matched by
    # the server row's owner pid instead)
    harness: str = "claude-code"
    owner_session: str | None = None
    # usage, tool_calls, files_touched, ctx_tokens, gen_tps were the duplicated values story
    # 1.5b removed: the rows carry them, summary()/derive compute them at read time.
    # database identity (set by JobStore.new; NULL-ish defaults so a Job built directly still works)
    mcp_server_id: str = ""
    endpoint_id: int | None = None
    model_id: int | None = None
    # runtime-only
    # router 9d: the caller's thinking/effort levers, read by the shim on every /v1/messages
    # request; not a column (the requests row notes what was applied) and not in summary()
    levers: dict[str, Any] | None = None
    # the job's asyncio task left the record with story 7.7b (spec point 15): the front
    # keeps its tasks in launch._tasks, keyed by job id, and the queue handover the waits
    # used to read the task for is the _turn field below
    # Epic 6.6: a view of each request the shim relays for this job, ``(path, body)`` after the
    # API version prepared it (6.7: OpenCode's compactions); the hub's observer, installed at
    # the turn's grant (hub/observe.py, 7.8a)
    _on_request: Callable[[str, dict[str, Any]], None] | None = field(default=None, repr=False)
    # router 12: set once the job's queue entry is admitted (the blocking wait's clock starts
    # there, design §7 "Accepted"); the routing context a queued routed job's wakes re-apply;
    # the latest expected wait a wake computed; the last progress moment a stall notice named
    _admitted: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    # story 7.7b (spec point 15): the queue handover. ``pending`` from submit (whether or not
    # submit admitted the job), ``waiting`` while a wait_turn call is inside its loop,
    # ``granted`` when that call hands the session over, ``ended`` when the job left without
    # one. wait_turn is the only writer of waiting and granted, hub.settle.settle the only
    # writer of ended; jobs.in_queue reads it where it read the front's task
    _turn: str = field(default="pending", repr=False)
    # the wait_turn call that is inside its loop for this job, while it is (the hub's handle on
    # its own waiting call, set and cleared by wait_turn alone): cancel stops it there, so a
    # wake suspended in a probe goes no further for a job that was just dropped
    _turn_call: asyncio.Task | None = field(default=None, repr=False)
    _route: Any = field(default=None, repr=False)
    # story 7.7a: the resolution the job was recorded against, set by the hub's submit act and
    # updated by wait_turn to the one its wake admitted (7.7b). Since 7.7c the session's settings
    # travel as the grant; this stays for the two reads 7.9 moves to the hub (the metrics probe
    # and feedback.on_finish).
    _resolution: Any = field(default=None, repr=False)
    # story 7.7c: the part of the grant known at submit (hub.grant.session_settings: the resolved
    # policy, the timeouts, the resume id); wait_turn hands the front the grant built on it.
    _session: dict | None = field(default=None, repr=False)
    # 7.10b (spec design review 19, "The brief's text rides with the job"): the brief's text as
    # the front resolved it at submit, recorded by hub/submit.py for every job; memory only, no
    # column — the gates read it at the finish, and the job's directory is read no more
    _brief: str | None = field(default=None, repr=False)
    # story 7.9b (spec design review 18): the endpoint's counters as they stood at ``begin``,
    # kept by it on the live record for ``finish``'s delta (hub/run.py); None until begin ran
    _metrics_before: dict | None = field(default=None, repr=False)
    # the config the job was decided on, beside it: the turn loop's admission reads this one
    # object and loads no second (a load between the record and the task could raise, and a job
    # without its task stays queued for good). 7.9 moves its last readers onto the hub side.
    _registry: Any = field(default=None, repr=False)
    _queue_estimate: float | None = field(default=None, repr=False)
    _stall_seen: float | None = field(default=None, repr=False)
    # fix wave 3 (N1): cancel_job asked for this job's cancel; any other CancelledError in the
    # queue loop is the server exiting, which leaves the row for the stale-owner rule
    _cancel_requested: bool = field(default=False, repr=False)
    # the wait-cap rule (see held_at_cap): the session's own clock, set by run_job where it arms
    # the session's wait_for (time.monotonic(); None until then: queued, or in the preamble),
    # and its timeout; _session_over once a ResultMessage has arrived with no background task
    # alive (what follows is the CLI's exit and the finally, not more work), false again when
    # the session goes on (a task starts, the harness re-invokes it)
    _session_deadline: float | None = field(default=None, repr=False)
    _session_timeout_s: float | None = field(default=None, repr=False)
    _session_over: bool = field(default=False, repr=False)
    # the runner's view of the SDK's task lifecycle (harnesses.claude_code._track_task): the tasks started and
    # not yet seen ending, by task id, with their descriptions; _after_result while the latest
    # turn boundary is a ResultMessage (no [init] or assistant message since); _result_at the
    # latest result's time.time(), for the error a timeout or cancel after it writes
    _tasks: dict[str, str] = field(default_factory=dict, repr=False)
    _after_result: bool = field(default=False, repr=False)
    _result_at: float | None = field(default=None, repr=False)
    # the job's resolved background_tasks (since 7.7c submit resolves the run_agent value against
    # the config's default, where run_job did before). Runtime only: no column holds it, so neither summary
    # shows it (the two summaries agree); the transcript's [start] line names it, and a
    # resume_job of this job runs with it unless the call passes its own
    _background_tasks: bool | None = field(default=None, repr=False)
    # the caller's own sampling argument (levers["sampling"] is it laid over the config's
    # defaults): runtime only, like the above, kept for a resume_job of this job
    _sampling_call: dict[str, Any] | None = field(default=None, repr=False)
    _done: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _conn: sqlite3.Connection | None = field(default=None, repr=False)  # the store's db connection
    # story 7.9d: whether the row holds this record's latest state — ``_row_update`` records
    # it: True after a write the database swallowed (its [db-error] line), False after one
    # that landed, so the record always knows whether its row is behind. The tick's bounded
    # retry (hub/tick.py) reads it; runtime state, not a row fact: repr off like this block.
    _row_stale: bool = field(default=False, repr=False)
    # story 7.9d: how many times the tick has retried this job's stale row; ROW_RETRY_MAX
    # (hub/tick.py) is the guard — the count IS the guard, the give-up line's last word.
    _row_retries: int = field(default=0, repr=False)
    _pending_tools: dict[str, int] = field(default_factory=dict, repr=False)  # tool_use_id -> rowid of its tool_calls row (spec write rule)

    # metrics columns written from Job.metrics (derive's one list, which reads them back); the
    # first three decide the NULL-on-reset rule
    _METRIC_COLUMNS = derive._METRICS_COLUMNS
    _METRIC_COUNTERS = _METRIC_COLUMNS[:3]  # generated_tokens, prompt_tokens_processed, prompt_tokens_cached
    # the columns _row_update writes, in the statement's order — values from row_mapping().
    # What the job record shows is derive.summary_from_row's key set, not a list here: the id
    # columns resolve to model/endpoint/base_url there, and gates (the scorecard's evidence,
    # not the job's state) and levers (runtime-only) are simply not builder keys.
    _ROW_UPDATE_COLUMNS = ("status", "started_at", "finished_at", "updated", "session_id",
                           "result", "error", "last_activity", "num_turns", "compactions",
                           "context", *derive._METRICS_COLUMNS, "worktree", "gates", "routed_by")

    @property
    def held_open(self) -> bool:
        """A result was reported and background tasks the session started are still alive: the
        harness waits for them (up to its own limit) and takes another turn, so the session is
        neither over nor working."""
        return self._after_result and bool(self._tasks)

    def changed(self) -> None:
        """This job's visible state moved: write the new state to its row. The status line reads
        the table, so there is nothing else to notify."""
        self._row_update()

    def _metric_values(self) -> list[Any]:
        """The seven metrics column values, in _METRIC_COLUMNS order: a key metrics_delta omitted
        is None, and a reset counter nulls the whole set (spec). The row and summary() both use
        this, so in-process and row-derived summaries agree.

        ``metrics_delta`` keeps fractional deltas (ruling A of the 2.4 fold); the three counters
        are INTEGER columns in the schema (``db._V1``), so they are rounded here, while the four
        REAL columns (ratios and t/s) keep their fraction."""
        if self.metrics is None or any(
            isinstance(self.metrics.get(k), (int, float)) and self.metrics[k] < 0 for k in self._METRIC_COUNTERS
        ):
            return [None] * len(self._METRIC_COLUMNS)
        out = [self.metrics.get(k) for k in self._METRIC_COLUMNS]
        for i, k in enumerate(self._METRIC_COLUMNS):
            if k in self._METRIC_COUNTERS and out[i] is not None:
                out[i] = int(round(out[i]))
        return out

    def row_mapping(self) -> dict[str, Any]:
        """This job's row as a mapping keyed by the ``jobs`` column names, each value exactly
        as the column would hold it (story 7.3, spec "Single owners": the job record): JSON
        text for ``worktree``, ``gates`` and ``routed_by``; the seven metric columns from
        ``_metric_values()``; ``model_id``, ``endpoint_id`` and ``mcp_server_id`` as they
        are; ``updated`` fresh for this call.

        One mapping, three readers: ``_row_update`` builds its UPDATE parameters from it,
        ``JobStore.new`` builds its INSERT, and ``Job.summary`` hands it to
        ``derive.summary_from_row`` — so the writes and the record can never read different
        values.

        It also carries the five keys no ``jobs`` column holds — ``run_cwd``, ``log_dir``,
        ``model``, ``endpoint``, ``base_url`` — which ``summary_from_row`` reads from the
        mapping when present and derives when absent (a row read from the database never has
        them). Why memory may differ there is said at each branch in the builder."""
        m = {
            "id": self.id,
            "mcp_server_id": self.mcp_server_id,
            "endpoint_id": self.endpoint_id,
            "model_id": self.model_id,
            "task": self.task,
            "cwd": self.cwd,
            "isolation": self.isolation,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "updated": time.time(),
            "session_id": self.session_id,
            "result": self.result,
            "error": self.error,
            "last_activity": self.last_activity,
            "num_turns": self.num_turns,
            "compactions": self.compactions,
            "context": self.context,
            **dict(zip(self._METRIC_COLUMNS, self._metric_values())),
            "worktree": json.dumps(self.worktree) if self.worktree is not None else None,
            "gates": json.dumps(self.gates) if self.gates is not None else None,
            "routed_by": json.dumps(self.routed_by) if self.routed_by is not None else None,
            "dump": 1 if self.dump else 0,
            "log_events": 1 if self.log_events else 0,
            "priority": self.priority,
            "calibration": 1 if self.calibration else 0,
            "harness": self.harness,
            "owner_session": self.owner_session,
            # keys a `jobs` row does not have (docstring):
            "run_cwd": self.run_cwd,
            "log_dir": self.log_dir,
            "model": self.model,
            "endpoint": self.endpoint,
            "base_url": self.base_url,
        }
        # text as it can be stored and sent (7.9c): a lone surrogate from the session becomes
        # U+FFFD here, in the one mapping the row writes and the record are both built from,
        # so neither the database nor a reply's encoder ever refuses a job for its text. The
        # live attributes keep what the session said.
        return {k: db.utf8_clean(v) for k, v in m.items()}

    def _row_update(self) -> bool:
        """This record's state to its row, and the outcome onto the record (story 7.9d): True
        when the UPDATE committed, False when the write was swallowed (either handler — the
        ``[db-error]`` line as today) or the job has no connection. ``_row_stale`` is True
        after a failed write and False after one that landed, so the record always knows
        whether its row holds its latest state; the tick's bounded retry (hub/tick.py) acts
        on that. ``changed()`` keeps returning None for its callers."""
        if self._conn is None:
            return False  # a Job built outside JobStore.new has no row
        try:
            m = self.row_mapping()  # inside the guard: its failure is a swallowed write too
            with db.immediate(self._conn):
                self._conn.execute(
                    f"UPDATE jobs SET {', '.join(f'{c} = ?' for c in self._ROW_UPDATE_COLUMNS)}"
                    " WHERE id = ?",
                    # the mapping's text is already what the database can hold (row_mapping, 7.9c)
                    [m[c] for c in self._ROW_UPDATE_COLUMNS] + [m["id"]],
                )
        except sqlite3.Error as e:
            # the database observes the job; a locked or broken db must never fail the job itself
            self._row_stale = True
            self._log_safe(f"[db-error] job row update: {e}")
            return False
        except Exception as e:  # noqa: BLE001
            # the same rule held to every escape (7.9c): a failure that is not sqlite's — the
            # record_transcript docstring's reason, "an escaping MemoryError or bug would
            # strand the row `running` for good" — is one line too, with the type named
            self._row_stale = True
            self._log_safe(f"[db-error] job row update: {type(e).__name__}: {e}")
            return False
        self._row_stale = False  # the row holds the latest state again
        return True

    def record_tool_call(self, t: float, tool: str, tool_use_id: str, input_text: str | None) -> None:
        """One ``tool_calls`` row per ToolUseBlock. The ``input_text`` follows the current input
        rule (spec; harnesses.claude_code._apply_message builds it): an edit tool stores the path, or NULL when
        the input has none; a tool whose input carries a string ``command`` stores that command
        (Bash: its first derive.COMMAND_CHARS, any other tool: derive.TOOL_INPUT_CHARS); any
        other tool stores the first derive.TOOL_INPUT_CHARS of the input JSON.
        Remembers the rowid so the matching result can set ``finished``/``is_error`` by rowid —
        no index on ``tool_use_id`` needed."""
        if self._conn is None:
            return  # a Job built outside JobStore.new has no rows to write
        try:
            with db.immediate(self._conn):
                cur = self._conn.execute(
                    "INSERT INTO tool_calls (job_id, t, tool, tool_use_id, input, is_error, finished)"
                    " VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                    # the input is the session's text (7.9c): what cannot be encoded is
                    # replaced at the row, the insert happens
                    (self.id, t, tool, tool_use_id, db.utf8_clean(input_text)),
                )
                self._pending_tools[tool_use_id] = cur.lastrowid
        except sqlite3.Error as e:
            self._log_safe(f"[db-error] tool call insert: {e}")

    def record_tool_result(self, tool_use_id: str, t: float, is_error: bool | None) -> None:
        """Set ``finished``/``is_error`` on the call's row by its remembered rowid. A result
        whose call we never saw (or whose insert failed) is not an error: it is ignored."""
        rowid = self._pending_tools.pop(tool_use_id, None)
        if rowid is None or self._conn is None:
            return
        try:
            with db.immediate(self._conn):
                self._conn.execute(
                    "UPDATE tool_calls SET finished = ?, is_error = ? WHERE rowid = ?",
                    (t, 1 if is_error else 0, rowid),
                )
        except sqlite3.Error as e:
            self._log_safe(f"[db-error] tool result update: {e}")

    def record_request(self, rec: dict[str, Any]) -> None:
        """Write one shim request record to the ``requests`` table (shim._log builds ``rec``).

        Column mapping: docs/superpowers/specs/2026-10-29-mcp-sqlite-schema.md. ``model`` is not
        stored: the request's model is the job's. The record's token keys are the API's names."""
        if self._conn is None:
            return  # a Job built outside JobStore.new has no row to reference
        usage = rec.get("usage") or {}
        try:
            with db.immediate(self._conn):
                self._conn.execute(
                    """INSERT INTO requests (job_id, path_id, t, http_status, ms, gen_ms, stream,
                       input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                       messages, tools, bytes, moved_system, folded_text, context_exceeded, error)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (self.id, db.lookup_id(self._conn, "paths", path=rec["path"]), rec["t"],
                     rec.get("status"), rec.get("ms"), rec.get("gen_ms"),
                     (1 if rec["stream"] else 0) if "stream" in rec else None,
                     usage.get("input_tokens"), usage.get("output_tokens"),
                     usage.get("cache_read_input_tokens"), usage.get("cache_creation_input_tokens"),
                     rec.get("messages"), rec.get("tools"), rec.get("bytes"),
                     rec.get("moved_system_messages"), rec.get("folded_tool_result_text"),
                     rec.get("context_exceeded"), rec.get("error")),
                )
        except sqlite3.Error as e:
            # same rule as _row_update: the database observes the job and must never fail it
            self._log_safe(f"[db-error] record_request: {e}")

    def record_transcript(self) -> None:
        """Story 1.12: copy the transcript file's text into the ``transcripts`` row, once, at
        completion (run_job's finally, after the last transcript line and before the row turns
        terminal). INSERT OR REPLACE: a re-finish replaces rather than duplicates. A job with no
        transcript file gets no row — the file is what exists, and readers then say so. Any other
        failure, read or write, is one ``[db-error]`` line and nothing else: same rule as
        record_tool_result — the database observes the job and must never fail it or move its
        status. Not just OSError/sqlite3.Error: the finally sits between two shielded steps, so
        an escaping MemoryError or bug would strand the row `running` for good."""
        if self._conn is None:
            return  # a Job built outside JobStore.new has no row to reference
        try:
            text = (Path(self.log_dir) / "transcript.txt").read_text(errors="replace")
        except OSError:
            return  # no file to record: the readers' note says the file is gone
        except Exception as e:  # noqa: BLE001
            self._log_safe(f"[db-error] transcript: {type(e).__name__}: {e}")
            return
        try:
            with db.immediate(self._conn):
                self._conn.execute(
                    "INSERT OR REPLACE INTO transcripts (job_id, text, bytes, written) VALUES (?, ?, ?, ?)",
                    (self.id, text, len(text.encode()), time.time()),
                )
        except Exception as e:  # noqa: BLE001
            self._log_safe(f"[db-error] transcript: {type(e).__name__}: {e}")

    def _log_safe(self, text: str) -> None:
        """A transcript line that must not raise: a failing write (ENOSPC, a read-only state
        directory) falls back to stderr, and a stderr that cannot take the line either (a
        closed pipe) is swallowed — the fallback is the last carrier, and a raise from it
        would strand what the line sits inside (7.9c: the settle behind
        ``record_transcript``). The one copy (3.11a row 2): the runner's finally steps, the
        server's shim_port line and this store's own error lines all call it."""
        try:
            self.log_text(text)
        except Exception as e:  # noqa: BLE001
            try:
                print(f"localagents: job {self.id}: {text} (transcript write failed: {e})", file=sys.stderr)
            except Exception:  # noqa: BLE001
                pass  # a dead stderr: the line has nowhere left to go, and never a raise

    @property
    def done(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def settled(self) -> bool:
        """run_job's finally has finished: the worktree is finished, the row is final, the record
        complete. ``done`` turns true earlier (the status is set before the finally awaits
        finish_worktree in a thread), so a wait that hands back the record waits on this
        (review of 1.7, finding 1)."""
        return self._done.is_set()

    def summary(self, include_result: bool = True) -> dict[str, Any]:
        """The job's record: the one builder (``derive.summary_from_row``, story 7.3) fed with
        this job's own mapping — so an in-process job reports what memory knows, even when its
        last row write failed (the swallowed-write rule above), and every copy and cut the
        summary has always made (story 1.9 item 1: never the job's own dict) is the builder's
        JSON round trip. A Job built outside ``JobStore.new`` (``_conn is None``) gets the
        same keys with the same empty derivations, the builder's one no-database branch."""
        return derive.summary_from_row(self._conn, self.row_mapping(), include_result=include_result)

    # ----- logging -----
    def log_event(self, obj: Any) -> None:
        """Raw SDK message, one JSON line each. Off unless ``log_events`` (debugging: it carries
        every tool result and was 98% of a 6 GB state directory)."""
        if not self.log_events:
            return
        with open(Path(self.log_dir) / "events.jsonl", "a") as f:
            f.write(json.dumps(obj, default=str) + "\n")

    def log_text(self, text: str) -> None:
        with open(Path(self.log_dir) / "transcript.txt", "a") as f:
            f.write(text.rstrip("\n") + "\n")

    def transcript_tail(self, n_lines: int = 80) -> str:
        """The last ``n_lines`` lines; 0 is the whole transcript (job_log's contract,
        story 1.9 item 7 — stated here too so it is never the ``lines[-0:]`` accident).

        Story 1.12 read order: the ``transcripts`` row when present (the finished job: the text
        as of completion, surviving the file's retention), else the file (a running job, or a
        job from before this change); "" when neither exists. A database failure propagates —
        the readers answer database_error, as they do for their other row reads."""
        if self._conn is not None:
            row = self._conn.execute("SELECT text FROM transcripts WHERE job_id = ?", (self.id,)).fetchone()
            if row is not None:
                lines = row["text"].splitlines()
                return "\n".join(lines[-n_lines:] if n_lines else lines)
        p = Path(self.log_dir) / "transcript.txt"
        if not p.exists():
            return ""
        lines = p.read_text(errors="replace").splitlines()
        return "\n".join(lines[-n_lines:] if n_lines else lines)


class JobStore:
    # describable by describe_server(): server attributes the status line needs that are not known
    # at process start. Names never reach SQL unchecked; pid/owner/started are set by _open alone.
    _SERVER_COLS = ("config", "transport", "shim_port")

    # the columns a job row is born with (the INSERT in new, values from Job.row_mapping —
    # story 7.3, like the UPDATE). The rest (started_at, compactions, the metrics…) stay at
    # their NULL defaults today and must stay out: they have no value at birth.
    _INSERT_COLUMNS = ("id", "mcp_server_id", "endpoint_id", "model_id", "task", "cwd",
                       "isolation", "status", "created_at", "updated", "dump", "log_events",
                       "worktree", "context", "num_turns", "last_activity", "priority",
                       "calibration", "routed_by", "harness", "owner_session")

    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self._conn: sqlite3.Connection | None = None
        self._server_id: str | None = None
        self._closed = False  # this store's row was closed; reopen() revives that row only

    # The database is opened on first use, not at construction: server.py builds the store at
    # import time, and importing the server (tests, `localagents --help`) must not create or
    # write the real database.
    @property
    def conn(self) -> sqlite3.Connection:
        self._open()
        return self._conn  # type: ignore[return-value]

    @property
    def opened_server_id(self) -> str | None:
        """The row's id if the store has opened it, None if not; never opens anything."""
        return self._server_id

    @property
    def server_id(self) -> str:
        self._open()
        return self._server_id  # type: ignore[return-value]

    def _open(self) -> None:
        if self._conn is not None:
            return
        # One row per process (spec: docs/superpowers/specs/2026-10-29-mcp-sqlite-schema.md).
        # config/transport/shim_port are filled by describe_server(), updated beats by
        # heartbeat(), stopped by close(); the story-1.5a sampler and status line drive them.
        conn = db.open_db()
        server_id = db.new_uuid()
        # story 1.14: the build stamp (<version>+<short sha>), so a job run on stale code says
        # so; written once, at the row's birth — the code a process runs never changes under it
        version = db.build_stamp()
        with db.immediate(conn):
            # updated = started: a row with no heartbeat yet must still count as live for its
            # first 60 s (spec Liveness); NULL would make it dead the moment it is written.
            started = time.time()
            # owner: the Claude Code session this server runs under (the same walk the status
            # line does), so its jobs match their session on the line; the parent pid when no
            # claude ancestor exists (story 1.9 item 9)
            conn.execute(
                "INSERT INTO mcp_servers (id, pid, owner, started, updated, cwd, version) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (server_id, os.getpid(), db.session_pid() or os.getppid(), started, started, os.getcwd(), version),
            )
        self._conn, self._server_id = conn, server_id

    # backend and host are required keywords: the endpoints row is keyed on all four values, and
    # a forgotten call site must fail here, not write a wrong endpoints row (DeepSeek review of 1.2)
    def new(self, *, backend: str, host: str,
            on_insert: Callable[[sqlite3.Connection, Job], None] | None = None, **kw: Any) -> Job:
        """Record one job. ``on_insert`` (router 12) runs inside the same transaction, after the
        jobs row is written: the queue entry and a routed job's ticket go in with the job or not
        at all, so no job row can exist without its entry (a job without its entry would be
        counted by nothing and admitted by nothing)."""
        jid = db.new_uuid()
        kw.setdefault("created_at", time.time())  # the field; the INSERT writes it via row_mapping
        # open the database (and this server's row) before anything is made on disk: a failed
        # first open must leave no job directory behind (review of 1.7, finding 7)
        server_id, conn = self.server_id, self.conn
        log_dir = state_dir() / "jobs" / jid
        log_dir.mkdir(parents=True, exist_ok=False)  # an id collision would be a minting bug; don't hide it
        # the task itself is the jobs.task column now (task.txt is dropped)
        try:
            job = Job(id=jid, log_dir=str(log_dir), **kw)
            job.mcp_server_id = server_id
            self.jobs[jid] = job
            job._conn = conn
            with db.immediate(self.conn):
                endpoint_id = db.lookup_id(
                    self.conn, "endpoints",
                    name=job.endpoint, base_url=job.base_url, backend=backend, host=host,
                )
                model_id = db.lookup_id(self.conn, "models", served_id=job.model)
                job.endpoint_id, job.model_id = endpoint_id, model_id
                vals = job.row_mapping()  # the one mapping (story 7.3): the row is born from it
                self.conn.execute(
                    f"INSERT INTO jobs ({', '.join(self._INSERT_COLUMNS)})"
                    f" VALUES ({', '.join('?' for _ in self._INSERT_COLUMNS)})",
                    [vals[c] for c in self._INSERT_COLUMNS],
                )
                if on_insert is not None:
                    on_insert(self.conn, job)
        except BaseException:
            # the job cannot be recorded, so the call fails loudly — but cleanly (story 1.7
            # item 5): no orphan directory, and no in-memory job the database never saw. Any
            # error, not only sqlite's: a TypeError from the arguments orphans the same way.
            shutil.rmtree(log_dir, ignore_errors=True)
            self.jobs.pop(jid, None)
            raise
        return job

    # ----- server-row lifecycle (story 1.5a; spec Liveness) -----

    def set_client(self, client: str) -> None:
        """Epic 6.4: record the client this server answers (6.1: declared, or named at
        initialize) on its row. Never raises: a database error is a line on stderr, the
        handshake goes on."""
        try:
            with db.immediate(self.conn):
                self.conn.execute("UPDATE mcp_servers SET client = ? WHERE id = ?", (client, self.server_id))
        except Exception as e:  # noqa: BLE001
            print(f"localagents: could not record the client on the server row: {e}", file=sys.stderr)

    def describe_server(self, **cols: Any) -> None:
        """Update this server's row with any of config, transport, shim_port (only the keys given)."""
        if not cols:
            return
        bad = set(cols) - set(self._SERVER_COLS)
        if bad:
            raise ValueError(f"describable server columns are {', '.join(self._SERVER_COLS)}; got {', '.join(sorted(bad))}")
        with db.immediate(self.conn):
            self.conn.execute(
                f"UPDATE mcp_servers SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                (*cols.values(), self.server_id),
            )

    def heartbeat(self) -> None:
        """Move this row's ``updated`` to now: the liveness signal the status line and the
        ``lost`` rule read. Runs every LOAD_SAMPLE_S on the asyncio thread (prune's thread must
        not touch this connection)."""
        with db.immediate(self.conn):
            self.conn.execute("UPDATE mcp_servers SET updated = ? WHERE id = ?", (time.time(), self.server_id))

    def reopen(self) -> None:
        """Revive this store's row after its own close: clear stopped and move updated to now.
        A row this store never closed is untouched; the hub's first-open writes stay first-only."""
        if not self._closed or self._conn is None:
            return
        try:
            with db.immediate(self._conn):
                self._conn.execute(
                    "UPDATE mcp_servers SET stopped = NULL, updated = ? WHERE id = ?",
                    (time.time(), self.server_id),
                )
            self._closed = False
        except (sqlite3.Error, db.SchemaError):
            pass  # a later open can retry; a database failure must not fail the session

    def close(self) -> None:
        """Mark this server's row stopped (clean exit). Idempotent and never raises: it runs at
        exit via atexit, where a locked or broken database must not add noise to the shutdown."""
        if self._conn is None:
            return  # never used the database: there is no row to mark and none to create
        try:
            with db.immediate(self._conn):
                self._conn.execute(
                    "UPDATE mcp_servers SET stopped = ? WHERE id = ? AND stopped IS NULL",
                    (time.time(), self.server_id),
                )
            self._closed = True
        except sqlite3.Error:
            pass  # a row left unstopped ages out by heartbeat instead

    def mark_lost_jobs(self, now: float | None = None) -> int:
        """The spec's startup rule, heartbeat first and pid second like ``status.collect``: a
        candidate server (one that is NOT ``live.LIVE_OWNER``: ``stopped`` set, or no heartbeat
        for ``live.SERVER_LIVE_S``) is dead — and its unfinished jobs become ``lost`` — only
        when ``live.sweep_is_dead`` says so, its strict pid reading. A stale heartbeat with a
        live pid is
        a stalled server (a loop wedged on something), not a dead one: sweeping its running jobs
        would lie about work that may still finish. A ``stopped`` row was written by the server
        itself exiting, so its pid is not consulted. This is the only status write to another
        server's jobs (with the worktree note below, the only write of any kind); this server's
        own row was heartbeated moments ago and stays out."""
        now = now if now is not None else time.time()
        with db.immediate(self.conn):
            # candidates are the not-live servers that still have unfinished jobs, never the whole
            # server history: that grows by a row per server start and is never deleted, and an
            # IN list of it hit SQLite's variable limit (review of 1.7, finding 6)
            dead = [
                (now, now, r["id"])
                for r in self.conn.execute(
                    "SELECT DISTINCT s.id, s.pid, s.stopped, s.updated FROM mcp_servers s"
                    " JOIN jobs j ON j.mcp_server_id = s.id"
                    f" WHERE j.status {live.LIVE_STATUS_IN}"
                    f"   AND NOT {live.LIVE_OWNER}",
                    (now - live.SERVER_LIVE_S,),
                ).fetchall()
                if live.sweep_is_dead(r["stopped"], r["updated"], r["pid"], now)
            ]
            if not dead:
                return 0
            # a worktree finish_worktree never reached (no `kept`) may still be on disk: the lost
            # record says so and names it, every other key kept (review of 1.10, P3). A JSON
            # this code cannot read is another writer's and left as it is (_row_summary reports it).
            notes = []
            for _now, _updated, sid in dead:
                for r in self.conn.execute(
                    f"SELECT id, worktree FROM jobs WHERE status {live.LIVE_STATUS_IN}"
                    " AND mcp_server_id = ? AND worktree IS NOT NULL",
                    (sid,),
                ).fetchall():
                    try:
                        wt = json.loads(r["worktree"])
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(wt, dict) or "kept" in wt:
                        continue
                    where = wt.get("root") or wt.get("path")
                    wt["note"] = "the server exited before finishing the worktree" + (f"; check {where}" if where else "")
                    notes.append((json.dumps(wt), r["id"]))
            if notes:
                self.conn.executemany("UPDATE jobs SET worktree = ? WHERE id = ?", notes)
            cur = self.conn.executemany(
                f"""UPDATE jobs SET status = 'lost', error = 'server exited', finished_at = ?, updated = ?
                   WHERE status {live.LIVE_STATUS_IN} AND mcp_server_id = ?""",
                dead,
            )
            return cur.rowcount

    def record_endpoint_load(self, loads: dict[str, str]) -> None:
        """Last-writer-wins compact load text per endpoint (the sampler's; the status line reads
        it back keyed by name). The endpoint row id comes from this store's running jobs — the
        name alone would not identify the row (endpoints is keyed name+base_url+backend+host) and
        the sampler only reports for endpoints that have running jobs anyway."""
        if not loads:
            return
        ids: dict[str, int] = {}
        for j in self.jobs.values():
            if not j.done and j.endpoint_id is not None:
                ids.setdefault(j.endpoint, j.endpoint_id)
        with db.immediate(self.conn):
            for name, text in loads.items():
                eid = ids.get(name)
                if eid is not None:
                    self.conn.execute(
                        "INSERT OR REPLACE INTO endpoint_load (endpoint_id, updated, load) VALUES (?, ?, ?)",
                        (eid, time.time(), text),
                    )

    def get(self, jid: str) -> Job:
        if jid not in self.jobs:
            # the ids, newest first: the id is the job's one handle now, the one list_jobs and a
            # job directory show (3.10f-1, ruling (n))
            if self.jobs:
                newest = sorted(self.jobs.values(), key=oldest_first)[-10:][::-1]
                known = ", ".join(j.id for j in newest)
            else:
                # this server has run nothing, but the shared database holds every other
                # server's jobs and one of them is probably the id the caller meant
                # (review of 1.8). A broken database must not change the unknown_job answer.
                try:
                    rows = self.conn.execute(
                        "SELECT id FROM jobs ORDER BY created_at DESC, rowid DESC LIMIT 10"
                    ).fetchall()
                    known = ", ".join(r["id"] for r in rows)
                except (sqlite3.Error, db.SchemaError):
                    # any failure of the fallback (a newer-schema file raises SchemaError, a
                    # RuntimeError) leaves the plain message (review of 1.8, finding 6)
                    known = ""
            raise KeyError(f"unknown job '{jid}'. Known (newest first): {known or 'none'}")
        return self.jobs[jid]

    async def wait_many(
        self,
        jids: list[str],
        timeout_s: float,
        mode: str = "all",
        progress: Callable[[list[Job]], Awaitable[None]] | None = None,
        interval_s: float | None = None,
        settle: bool = False,
        from_admission: bool = False,
    ) -> list[Job]:
        """Each job gets its own `wait` (the one owner of the cap, the queue phase and the
        settle hold) with the same `timeout_s`, `settle` and `from_admission`; with
        `from_admission` each job's cap counts from its own admission. `mode="all"` returns
        when every job's own wait has ended; `mode="any"` as soon as one job has settled, or
        when every job's own wait has ended without one. Returns the jobs in the order given.
        With `progress`, it is awaited with the jobs every `interval_s` while the call goes on."""
        jobs = [self.get(j) for j in jids]  # raises KeyError before any waiting
        if interval_s is None:
            interval_s = PROGRESS_INTERVAL_S
        pending = {asyncio.ensure_future(self.wait(j.id, timeout_s, interval_s=interval_s, settle=settle,
                                                   from_admission=from_admission)) for j in jobs}
        try:
            # settled, not done: the record is handed back only once run_job's finally has run
            while pending and not (mode == "any" and any(j.settled for j in jobs)):
                ended, pending = await asyncio.wait(pending, timeout=interval_s if progress else None,
                                                    return_when=asyncio.FIRST_COMPLETED)
                for f in ended:
                    f.result()  # a wait's own failure is the caller's
                if not ended and progress is not None:
                    await progress(jobs)
        finally:
            # a cancel of this call, or "any" returning: no per-job wait outlives it
            for f in pending:
                f.cancel()
            if pending:
                await asyncio.wait(pending)
        return jobs

    async def wait(
        self,
        jid: str,
        timeout_s: float,
        progress: Callable[[Job], Awaitable[None]] | None = None,
        interval_s: float | None = None,
        settle: bool = False,
        from_admission: bool = False,
    ) -> Job:
        """Block until the job finishes or `timeout_s` passes; returns the job either way.

        With `progress`, it is awaited every `interval_s` while the wait continues. Claude Code
        aborts an MCP tool call that stays silent for its idle window (30 min on stdio, 5 min on
        HTTP), so a long wait has to say something now and then; a progress notification counts.

        With `from_admission` (the wait tools pass it, design §7 "Accepted"), the cap counts from
        the job's admission: while the job waits in this process's queue (in_queue) the wait goes
        on with no deadline, `progress` every interval, and `timeout_s` starts once it leaves the
        queue (admitted, or settled without a session: dropped, cancelled while queued). A job
        already admitted is waited for `timeout_s` from the call.

        With `settle` (the blocking tools pass it), the wait-cap rule: a job held at the cap
        (held_at_cap: its session has ended, is being torn down, or is the one this wait was
        meant to cover) is waited for until it settles or SETTLE_BACKSTOP_S more passes, with
        progress going on; a job whose session is still inside its own deadline comes back at
        the cap unsettled, as without it. cancel_job passes it with a cap of 0: its wait is the
        settle hold alone.
        """
        job = self.get(jid)
        if interval_s is None:
            interval_s = PROGRESS_INTERVAL_S  # read at call time so tests can shorten it
        if from_admission:
            await wait_through_queue(job, progress, interval_s)
        start = time.monotonic()
        end = start + timeout_s
        held = False
        while not job.settled:  # not job.done: see Job.settled
            now = time.monotonic()
            if not held and now >= end:
                if not (settle and held_at_cap(job, start, timeout_s, now)):
                    break
                held = True
                end = now + SETTLE_BACKSTOP_S  # read at call time so tests can shorten it
            remaining = end - now
            if remaining <= 0:
                break
            step = min(remaining, interval_s) if progress else remaining
            try:
                await asyncio.wait_for(job._done.wait(), timeout=step)
            except asyncio.TimeoutError:
                if progress and not job.settled and time.monotonic() < end:
                    await progress(job)
        return job
