"""Launching a job is one job-side module (story 7.10a, spec design review 19): what
``run_agent``'s dispatch grew into, shared by the three fronts that start jobs — the server, the
calibration runner and the monitor's smoke.

The decision is the hub's act ``submit``; what this module keeps is the process's own: the cwd
resolution, the brief's pointer read, the table of the job tasks and the beat loop that keeps
this process's server row alive. The hub is reached with ``boot.local()`` at CALL time and never
as a module-level name, because the tests replace what ``boot`` holds."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

# the brief's pointer read moved to the front in story 7.7a: the hub never touches the file
# system with a cwd, so resolve_brief (and its refusal dict) are called here, for every job;
# since 7.10a the read itself lives in brief.py, the shared module (design review 19)
from .brief import BriefUnresolved, resolve_brief
from .hub import boot
# the tick's period, whose one definition moved to the hub with the tick (story 7.5); this
# module's beat loop sleeps on it
from .hub.tick import LOAD_SAMPLE_S
from .runner import run_job


class JobRefused(Exception):
    """A start_job refusal, carrying the dict run_agent's tool returns: a router guard, a
    resolution failure, a bad argument or a failed job record."""

    def __init__(self, reply: dict[str, Any]) -> None:
        super().__init__(reply.get("message") or reply.get("error") or "job refused")
        self.reply = reply


# the front's own table of the job tasks, keyed by job id (story 7.7b: Job._task is gone —
# the queue handover is the hub's turn, and this table is where the front keeps what it and
# only it can stop). Entries are not removed: the store keeps every Job for the process's
# life in the same way, so the table outlives no job and forgets no task.
_tasks: dict[str, asyncio.Task] = {}


class _HubActs:
    """The four acts ``run_job`` works through (story 7.9b, spec design review 18), aimed at
    one job: the hub's own acts, each with the job id already in it. Nothing else crosses the
    boundary — the runner holds no ``Job``, no store, no resolution (the boundary test keeps it
    that way); the start is ``begin``, the session's writes ride ``report``, the ending is
    ``finish`` then ``close``. Async where the hub act is, plain where it is not."""

    def __init__(self, hub, job_id: str) -> None:
        self.hub, self.job_id = hub, job_id

    def report(self, events: list[dict[str, Any]]) -> None:
        return self.hub.report(self.job_id, events)

    async def begin(self) -> dict[str, Any]:
        return await self.hub.begin(self.job_id)

    async def finish(self, diff: dict[str, Any] | None) -> None:
        return await self.hub.finish(self.job_id, diff)

    def close(self, ending: dict[str, Any]) -> None:
        return self.hub.close(self.job_id, ending)


async def _queue_then_run(job_id: str) -> None:
    """The job's task: the queue first (design §7: admission sits before the session, so the
    runner's ``timeout_s`` wraps the session only), then run_job. The handover is the hub's
    act ``wait_turn``: a job that leaves the queue without a session never reaches run_job
    (the turn answers ``ended`` and the settle has settled it), and nothing may suspend
    between the answer and run_job's first line — the granted answer carries the grant
    itself (7.7c: the session's settings as data, the resolution facts of the admission the
    front's job runs on), so there is nothing to load and no keyword set to assemble. Since
    7.9b the runner takes the grant and these acts and nothing of the record, and since 7.10a
    ``start_job`` answers the id rather than the record, so the task carries the job's id and
    nothing else of it, the id being all the acts are aimed with. Every
    exit of this task — the end without a session, the finished session, and a cancel before
    the first step that runs no line of this coroutine — is the done callback's (start_job
    attaches ``hub.turn_over``): it wakes this process's queued jobs, which is what this
    task's ``finally`` used to do."""
    hub = boot.local()
    turn = await hub.wait_turn(job_id)
    if turn.get("turn") != "granted":
        return
    await run_job(turn["grant"], _HubActs(hub, job_id))


async def start_job(
    task: str,
    model: str | None = None,
    endpoint: str | None = None,
    cwd: str | None = None,
    isolation: str = "none",
    permission_mode: str | None = None,
    max_turns: int | None = None,
    allowed_tools: list[str] | None = None,
    system_prompt_append: str | None = None,
    timeout_s: int | None = None,
    *,
    priority: str = "normal",
    calibration: bool = False,
    admit: str = "queue",
    tolerance: float | None = None,
    avoid_job: str | None = None,
    mcp_servers: dict[str, Any] | None = None,
    thinking: bool | None = None,
    effort: str | None = None,
    sampling: dict[str, Any] | None = None,
    strict_mcp_config: bool | None = None,
    setting_sources: list[str] | None = None,
    background_tasks: bool | None = None,
    harness: str | None = None,
    owner_session: str | None = None,
    resume_job: str | None = None,
    resume_run_cwd_missing: bool = False,
    look_required: bool = False,
) -> str:
    """Record one job, pass it through admission and start its task: run_agent's dispatch
    between the tool's arguments and the running job (router 8, router 12).

    Since story 7.7a the decision is the hub's act ``hub.submit``: the five argument checks,
    the OpenCode policy refusal, the router guards and the routing or the named resolution,
    the admission facts, the record with its queue entry and ticket, the first admission and
    the ``admit='now'`` lost-race drop answer there as data, in the same order as they were
    decided here. Since 7.7c the act also resolves the session's settings onto the live record
    and records the relay's port; the job's task hands them to ``run_job`` as the grant of
    ``hub.wait_turn``. This front keeps what is the process's: the cwd resolution and the
    brief's pointer read (the pointer file is read with the job's directory, which the hub
    never touches), and the job's task. Since 7.10a the answer is the id ``submit`` recorded:
    the live record stays on the hub side (``Hub.live`` is gone with this move), and an id is
    everything a caller of this module reads.

    A caller that cannot start a job gets ``JobRefused`` carrying the dict run_agent returns
    for the same refusal — the act's reply has no ``id`` exactly when the refusal does, and
    that is the turn. A job aimed at the router entry (``model`` or ``endpoint`` naming it,
    or ``defaults.model``) is routed (design §4): the brief is scored and a REAL row chosen;
    the record names that row's endpoint and served id and carries ``routed_by`` and a ticket. Every
    job, routed or named, gets a queue entry in the transaction that records it, and one
    admission attempt before its task starts; a job that cannot admit waits in its task on
    the hub's ``wait_turn`` act and the runner starts only at admission. ``admit``: ``queue``
    waits, ``now`` refuses with ``would_queue`` and creates no job, ``force`` writes an admitted
    entry and skips the wait (§7). ``avoid_job`` filters that job's served id from the routed
    choice and refuses a named model serving it (§7 "Decided"). ``priority`` and
    ``calibration`` are the caller's (§4, §10); ``mcp_servers``, ``thinking``, ``effort``,
    ``strict_mcp_config``, ``setting_sources`` and ``background_tasks`` are resolved by the act
    against the config (7.7c) and reach the session as the grant. ``resume_job`` names the job to continue: the
    act reads its live record and does the whole resume preamble there (7.7a) — the refusals,
    the inherited values, the router-name rule, the ticket copy;
    ``resume_run_cwd_missing`` is the one fact of it the front alone can tell (the earlier job's
    run directory is gone; the act ignores it for a worktree job), read from the hub's own record before the
    call. ``harness`` (None: the config's ``defaults.harness``) is recorded on the job and runs its
    session; ``owner_session`` is the calling client's session id, when it sent one (Epic 6.4).
    ``sampling`` is the caller's sampler settings, laid over the config's defaults for the row
    the job lands on (sampling.resolve) and written into each request by the shim.
    ``look_required`` marks a call from the ``run_agent`` tool, where a named model must have
    appeared in one of this server's recent ``list_models`` listings (story R2).
    """
    work = str(Path(cwd or os.getcwd()).expanduser().resolve())
    # the brief's pointer is resolved here (story 7.7a): reading it touches the job's directory,
    # and to the hub a cwd is only a label. Every job resolves; only a routed job's unreadable
    # pointer refuses — with this same dict, at the hub's routing step — and a named job with
    # one starts, as today.
    try:
        brief = {"text": resolve_brief(task, work)}
    except BriefUnresolved as e:
        brief = {"error": e.to_dict()}
    hub = boot.local()
    reply = await hub.submit({
        "task": task, "brief": brief, "model": model, "endpoint": endpoint, "cwd": work,
        "isolation": isolation, "permission_mode": permission_mode, "max_turns": max_turns,
        "allowed_tools": allowed_tools, "system_prompt_append": system_prompt_append,
        "timeout_s": timeout_s, "priority": priority, "calibration": calibration,
        "admit": admit, "tolerance": tolerance, "avoid_job": avoid_job,
        "mcp_servers": mcp_servers, "thinking": thinking, "effort": effort,
        "sampling": sampling, "strict_mcp_config": strict_mcp_config,
        "setting_sources": setting_sources, "background_tasks": background_tasks,
        "harness": harness, "owner_session": owner_session,
        # the resume travels as the id and the one fact the act cannot read for itself (7.7a)
        "resume_job": resume_job, "resume_run_cwd_missing": resume_run_cwd_missing,
        "look_required": look_required,
    })
    if "id" not in reply:
        # every refusal dict of before carries no id (the lost-race would_queue names its
        # dropped job in the message only): the absence IS the refusal, as today
        raise JobRefused(reply)
    job_id = reply["id"]
    # The act resolved the session's settings and recorded the relay's port (7.7c): between the
    # reply and this task the front loads no config, adds no relay URL and writes no row — the
    # granted wait_turn brings the grant, and the resolution the session runs on rides the live
    # record (job._resolution, 7.7a; a granted wait_turn replaces it with the one its loop's
    # wake diverted to, 7.7b).
    # Nothing between new() and create_task may raise (that is why the port's failure-prone
    # record is the act's, which guards it); nothing after create_task may raise either: the
    # done callback is what nets the job if the task dies before its session, so it is
    # attached here, at the task's birth, and nowhere else.
    keep_alive()
    task = asyncio.create_task(_queue_then_run(job_id))
    _tasks[job_id] = task
    task.add_done_callback(lambda _t, jid=job_id: hub.turn_over(jid))
    return job_id


async def cancel(job_id: str) -> dict[str, Any]:
    """Stop a job this front launched: the hub's ``cancel`` act marks the cancel as asked and
    drops a queued job there and then; when it answers that a session is running, the job's
    task is cancelled with no suspension between the answer and the cancel. Answers the act's
    reply (a refusal has no ``session`` key and is the whole answer). The one owner of the
    pair for every front: the server's cancel tool and the smoke's give-up both call it."""
    reply = await boot.local().cancel(job_id)
    if reply.get("session"):
        task = _tasks.get(job_id)
        if task is not None:
            task.cancel()
    return reply


_sampler: asyncio.Task | None = None  # the beat loop's task (story 7.5: the tick is the hub's)
# (story 7.7c: the relay port's once-flag went with its record into the submit act)


async def _beat_loop() -> None:
    """The loop the sampler grew into (story 7.5): every LOAD_SAMPLE_S, ``hub.beat`` — move
    this server row's ``updated`` and start the hub's tick if it is not running, which does
    the tick work that used to follow the heartbeat inside the sampler's own tick.

    One tick's work is unchanged; it is now two timers with the same period where it was one,
    and that is not a behaviour change: the heartbeat still lands every LOAD_SAMPLE_S (the
    beat is the only thing that writes ``mcp_servers.updated``), and every tick writes its
    state-to-state facts (the compact ``endpoint_load`` text, one stall notice per episode,
    the retried drop) at least once per LOAD_SAMPLE_S — nothing counts ticks, nothing sums
    across them, and the beat of a period fires before that period's tick, so no sample ever
    ages past the period it aged past before. A stall notice or a repaired drop lands on the
    first tick after the condition, as it did on the first tick that held the heartbeat."""
    while True:
        try:
            hub = boot.local()
            hub.beat(hub.session_id)
        except Exception:  # noqa: BLE001  the status bar must never take the server down
            pass
        await asyncio.sleep(LOAD_SAMPLE_S)


def keep_alive() -> None:
    """Start the beat loop if it is not running, and never twice (7.10a: the front's private
    ``_ensure_sampler`` named, because every process that opens a session has to beat it — the
    calibration command borrowed the server's starter until the loop had a public name)."""
    global _sampler
    if _sampler is None or _sampler.done():
        _sampler = asyncio.create_task(_beat_loop())
