"""The MCP server exposing local-model agent delegation to a coordinator (Claude Code or OpenCode)."""

from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

from . import clients, harnesses, jobs
from .clients import GUIDANCE  # the text's home is clients/ (story 7.7a); the refusals carry it
from . import sampling as sampler
from .jobs import Job, JobStore, prune
from .paths import state_dir
from .registry import Registry, config_path
# the brief's pointer read moved to the front in story 7.7a: the hub never touches the file
# system with a cwd, so resolve_brief (and its refusal dict) are called here, for every job
from .router.decision import BriefUnresolved, resolve_brief
from .hub import waits
from .hub.core import Hub
# the tick's period, whose one definition moved to the hub with the tick (story 7.5); this
# module's beat loop sleeps on it, and monitor/smoke.py reads it here for its own loop
from .hub.tick import LOAD_SAMPLE_S
from .runner import run_job
from .shim import Shim

import logging
logging.getLogger("httpx").setLevel(logging.WARNING)

# the server's instructions and run_agent's description are the client's (Epic 6.1: one module
# per client, the shared text in clients/__init__.py); main() applies the declared client's, and
# this is the default's (Claude Code), which every caller importing the module sees
INSTRUCTIONS = clients.instructions(clients.DEFAULT)

@asynccontextmanager
async def _mcp_lifespan(_mcp_server: MCPServer):
    """The MCP server's startup hook (the low-level Server enters it around every serve): start
    the beat loop here so the mcp_servers heartbeat (and with it the hub's tick) runs from the
    beginning, not from the first job. run_agent still calls _ensure_sampler() as a belt for
    paths that bypass this."""
    _ensure_sampler()
    yield {}


mcp = MCPServer("localagents", instructions=INSTRUCTIONS, lifespan=_mcp_lifespan)
store = JobStore()
# the lambda reads the module global at call time, so the tests that replace server.store per
# test (tests/conftest.py) reach the hub without any change of their own; the reg_of lambda the
# same way, so the tests that patch server._reg reach the hub's tick too (story 7.5); the
# shim_of lambda likewise (story 7.7a): the relay object stays here, submit starts what the
# lambda answers, so patches on server.shim (instance or module) are what the hub starts
hub = Hub(lambda: store, lambda: _reg(), lambda: shim)
shim = Shim(lambda jid: store.jobs.get(jid), endpoint_lookup=lambda name: _reg().endpoints.get(name))


def _reg() -> Registry:
    return Registry.load()


# ---------------------------------------------------------------- models


@mcp.tool()
async def list_models() -> dict[str, Any]:
    """List configured endpoints with live health and what each is serving right now.

    Per endpoint: `up`, `models` (served ids), `context` (real per-request window per served id),
    and slot/queue occupancy where the backend exposes it. Anything listed as served is usable
    immediately via `run_agent`; if nothing suitable is up, ask the user to start a model.
    Every real endpoint also carries our queue's view of it: `sessions` (`capacity`, `ours`,
    `foreign`), `queue` (`count` waiting, `head_priority`), `predicted_speed` (the throughput
    curve's fraction of a lone session's speed for the next session there), `curve_state`
    (`state`: prior | probed | refined, `points` its sample count, `measured` the concurrencies
    measured for the served model, `holds_from` where normal work starts waiting for a measured
    bottleneck, or null), and `pool` (its declared pool or null)
    with `pool_sessions` (`cap`, `used`) when it is in one, and `sampling` (served id: the
    sampler defaults a job there gets, set_sampling) when any apply; `backend_sampling` is the
    server's own, used for any key `sampling` leaves out (llama.cpp, strata, basalt and maya report them).
    An entry declared `backend: detect` shows the kind its server named in `backend`, with
    `detected` (`backend`, and `by`: where the name was read, null when the server named
    nothing and is read as `other`); while it is down `backend` is `detect`.
    A `router` entry serves only its own name: it carries `router: True` and the fleet's
    `context_range` — the smallest and largest real windows probed right now — instead of a
    window of its own, plus `calibrated_rows` (endpoint x served id with a complete core
    calibration), `notices` (per scorecard row) and `pools` (name: cap, members, used).
    `facts_error` names a database failure that left the queue facts out.
    """
    # the listing is the hub's act (story 7.6); this front adds only its own two keys, in
    # today's order: server_cwd is this process's directory and GUIDANCE this server's text
    view = await hub.fleet_view()
    out = {
        "config": view["config"],
        "server_cwd": os.getcwd(),
        "default_model": view["default_model"],
        "endpoints": view["endpoints"],
        "guidance": GUIDANCE,
    }
    if "facts_error" in view:
        out["facts_error"] = view["facts_error"]
    return out


@mcp.tool()
async def register_endpoint(
    name: str,
    base_url: str,
    backend: str = "other",
    host: str = "local",
    notes: str = "",
) -> dict[str, Any]:
    """Add or update an inference endpoint (persisted to models.local.yaml) and probe it.

    `base_url` is the server root that exposes `/v1/messages`, e.g. `http://127.0.0.1:8080`.
    `backend` is one of llama.cpp | vllm | strata | basalt | maya | ollama | other; it selects
    how the context window and occupancy are probed (strata, basalt and maya are
    llama.cpp-compatible but advertise nothing). `detect` reads the kind from the server's own
    name on every probe, for an address whose server is swapped by hand.
    """
    # the act is the whole body (story 7.6): the config write takes the lock, the probe follows
    return await hub.register_endpoint(name, base_url, backend, host, notes)


@mcp.tool()
async def set_sampling(
    endpoint: Annotated[str, Field(description="A configured endpoint's name, or `*` for every endpoint.")],
    model: Annotated[str, Field(description="A served id, an fnmatch glob (`qwen3.8-*`) or `*` (every "
                                            "model on the endpoint).")] = "*",
    sampling: Annotated[dict[str, Any] | None, Field(description=(
        f"Any of {sampler.keys_text()}; it replaces this entry whole. Omitted: the entry is "
        "removed (models.yaml's for the same endpoint and model, if any, applies again)."))] = None,
) -> dict[str, Any]:
    """Set the sampler defaults for a model on an endpoint (persisted to models.local.yaml).

    A job gets every entry that matches its endpoint and served model, the more specific model
    match winning (exact id over glob over `*`) and then the named endpoint over `*`;
    run_agent's and local_complete's `sampling` override per key. Without any, the backend's own
    defaults decide (Strata's are greedy). Returns the entry and what each model served there
    now gets.
    """
    # the act is the whole body (story 7.6), the config-dependent checks included: two of the
    # four bad_argument checks read the config, so they stay with the edit they guard
    return await hub.set_sampling(endpoint, model, sampling)


def _progress_sink(ctx: Context | None):
    """An MCP Context as the hub's progress sink (story 7.4b): the sink is the hub's one
    non-data argument, this is the only place a Context becomes one, and None stays None.
    The hub guards the call of the sink (a client without progress support must not break a
    wait); this adapter just forwards."""
    if ctx is None:
        return None

    async def sink(value: Any, total: Any, text: str) -> None:
        await ctx.report_progress(value, total, text)

    return sink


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
            hub.beat(hub.session_id)
        except Exception:  # noqa: BLE001  the status bar must never take the server down
            pass
        await asyncio.sleep(LOAD_SAMPLE_S)


def _ensure_sampler() -> None:
    global _sampler
    if _sampler is None or _sampler.done():
        _sampler = asyncio.create_task(_beat_loop())


# ---------------------------------------------------------------- agents

# the row statuses that mean the job is over — Job.done's list itself (jobs.TERMINAL_STATUSES).
# Since story 7.4b nothing here reads it (the waits, its last readers, live in the hub, which
# reads jobs.TERMINAL_STATUSES); the name stays because tests/test_3_11a.py and
# tests/test_query_plans.py pin this as one constant with Job.done's list, not two tuples.
_TERMINAL_STATUSES = jobs.TERMINAL_STATUSES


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

    def __init__(self, hub: Hub, job_id: str) -> None:
        self.hub, self.job_id = hub, job_id

    def report(self, events: list[dict[str, Any]]) -> None:
        return self.hub.report(self.job_id, events)

    async def begin(self) -> dict[str, Any]:
        return await self.hub.begin(self.job_id)

    async def finish(self, diff: dict[str, Any] | None) -> None:
        return await self.hub.finish(self.job_id, diff)

    def close(self, ending: dict[str, Any]) -> None:
        return self.hub.close(self.job_id, ending)


async def _queue_then_run(job: Job) -> None:
    """The job's task: the queue first (design §7: admission sits before the session, so the
    runner's ``timeout_s`` wraps the session only), then run_job. The handover is the hub's
    act ``wait_turn``: a job that leaves the queue without a session never reaches run_job
    (the turn answers ``ended`` and the settle has settled it), and nothing may suspend
    between the answer and run_job's first line — the granted answer carries the grant
    itself (7.7c: the session's settings as data, the resolution facts of the admission the
    front's job runs on), so there is nothing to load and no keyword set to assemble. Since
    7.9b the runner takes the grant and these acts and nothing of the record, so the task
    carries the ``Job`` only as its own identity for the acts to be aimed with. Every
    exit of this task — the end without a session, the finished session, and a cancel before
    the first step that runs no line of this coroutine — is the done callback's (start_job
    attaches ``hub.turn_over``): it wakes this process's queued jobs, which is what this
    task's ``finally`` used to do."""
    turn = await hub.wait_turn(job.id)
    if turn.get("turn") != "granted":
        return
    await run_job(turn["grant"], _HubActs(hub, job.id))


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
) -> Job:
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
    never touches), and the job's task.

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
    })
    if "id" not in reply:
        # every refusal dict of before carries no id (the lost-race would_queue names its
        # dropped job in the message only): the absence IS the refusal, as today
        raise JobRefused(reply)
    job = hub.live(reply["id"])
    # The act resolved the session's settings and recorded the relay's port (7.7c): between the
    # reply and this task the front loads no config, adds no relay URL and writes no row — the
    # granted wait_turn brings the grant, and the resolution the session runs on rides the live
    # record (job._resolution, 7.7a; a granted wait_turn replaces it with the one its loop's
    # wake diverted to, 7.7b).
    # Nothing between new() and create_task may raise (that is why the port's failure-prone
    # record is the act's, which guards it); nothing after create_task may raise either: the
    # done callback is what nets the job if the task dies before its session, so it is
    # attached here, at the task's birth, and nowhere else.
    _ensure_sampler()
    task = asyncio.create_task(_queue_then_run(job))
    _tasks[job.id] = task
    task.add_done_callback(lambda _t, jid=job.id: hub.turn_over(jid))
    return job


async def _wait_admitted(job: Job, ctx: Context | None) -> None:
    """The queue phase alone (jobs.wait_through_queue, its one owner), reporting ``queued #n,
    ~m min``. The wait tools do not call this: the hub's wait act runs it from the admission,
    before each job's cap (jobs.wait's from_admission). router/calibrate.py is its last caller.

    The hub-private reporter import is transitional: story 7.7 gives the calibration wait its
    own act and this site stops reaching past Hub (7.4b)."""
    await jobs.wait_through_queue(job, waits._progress_reporter(store, _progress_sink(ctx)))


@mcp.tool()
async def run_agent(
    task: str,
    model: str | None = None,
    endpoint: str | None = None,
    cwd: str | None = None,
    isolation: str = "none",
    wait_s: int = 0,
    permission_mode: str | None = None,
    max_turns: int | None = None,
    allowed_tools: list[str] | None = None,
    system_prompt_append: str | None = None,
    resume_job: str | None = None,
    timeout_s: int | None = None,
    priority: str = "normal",
    admit: str = "queue",
    tolerance: float | None = None,
    avoid_job: str | None = None,
    background_tasks: bool | None = None,
    harness: str | None = None,
    effort: str | None = None,
    sampling: dict[str, Any] | None = None,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Delegate a task to an agent on a local model and (with `wait_s`) wait for the result.

    The description the client reads is clients.RUN_AGENT and each argument's is
    clients.RUN_AGENT_ARGS rendered for the client this server serves (clients.apply); the first
    line above is its first line (the calibration stub, router/stubmcp.py, copies it)."""
    if isolation not in ("none", "worktree"):
        return {"error": "bad_argument", "message": "isolation must be 'none' or 'worktree'"}
    if background_tasks is not None and not isinstance(background_tasks, bool):
        return {"error": "bad_argument", "message": "background_tasks must be true, false or omitted"}
    if harness is not None and harness not in harnesses.names():
        return {"error": "bad_argument", "message": f"harness must be one of {', '.join(harnesses.names())}"}
    work = str(Path(cwd or os.getcwd()).expanduser().resolve())
    if not Path(work).is_dir():
        return {"error": "bad_argument", "message": f"cwd does not exist: {work}"}

    # the preamble of a resume (story 7.7a): every refusal, every inherited value, the
    # router-name rule and the ticket copy are the act's, read from the earlier job's live
    # record there. The one fact it cannot get is the directory: the hub never touches the
    # file system with a cwd, so the front looks at the hub's own record and says the one
    # word back (a record that cannot be read, or names no run directory, passes false and
    # lets the act refuse from the live record, as today's store.get did).
    resume_run_cwd_missing = False
    if resume_job:
        prev_rec = await hub.job_record(resume_job)
        if "run_cwd" in prev_rec:
            resume_run_cwd_missing = not Path(prev_rec["run_cwd"]).is_dir()  # the fact; the act judges it
            if prev_rec.get("cwd"):
                # the record also says where the session was: a pointer brief of a resumed job
                # resolves against ITS cwd today (run_agent rewrote `work` before start_job),
                # and the act overrides the label from the live record with the same value
                work = str(Path(prev_rec["cwd"]).expanduser().resolve())

    try:
        job = await start_job(
            task, model=model, endpoint=endpoint, cwd=work, isolation=isolation,
            permission_mode=permission_mode, max_turns=max_turns,
            allowed_tools=allowed_tools, system_prompt_append=system_prompt_append,
            timeout_s=timeout_s, priority=priority, admit=admit, tolerance=tolerance,
            avoid_job=avoid_job, background_tasks=background_tasks,
            effort=effort, sampling=sampling, harness=harness, owner_session=clients.owner_session(ctx),
            resume_job=resume_job, resume_run_cwd_missing=resume_run_cwd_missing,
        )
    except JobRefused as e:
        return e.reply
    if wait_s > 0:
        # wait_s from the admission (design §7 "Accepted"): the queue phase first, unbounded.
        # The one-job wait's record is this tool's reply, built once (review of 7.4b)
        return await _wait_one(job.id, wait_s, ctx)
    # the final record's derive reads are reads too: their failure is the database's problem,
    # not the caller's traceback (story 1.9a row 1) — hub.job_record answers that case with the
    # same database_error dict here as the site's old own guard did
    return await hub.job_record(job.id)


async def _wait_one(job_id: str, timeout_s: float, ctx: Context | None) -> dict[str, Any]:
    """wait_job's and run_agent's reply: the hub's one-job wait, whose entry carries the full
    record whether the job settled or is still running at the cap; an error reply
    (unknown_job, database_error) is the whole answer."""
    out = await hub.wait([job_id], timeout_s, "all", _progress_sink(ctx), form="job")
    return out if "error" in out else out["jobs"][0]["record"]


# the default client's text: run_agent's description and each argument's in its input schema
# (clients.RUN_AGENT_ARGS); main() applies the declared or the handshaking client's over it
clients.apply(mcp, clients.DEFAULT)


@mcp.tool()
async def wait_job(job_id: str, timeout_s: int = 1800, ctx: Context | None = None) -> dict[str, Any]:
    """Block up to `timeout_s` seconds for a job to finish; returns its status/result either way.

    `timeout_s` counts from the job's admission, as run_agent's wait_s: a queued job is waited
    for through the queue (progress `queued #n, ~m min`) and a job dropped or cancelled there
    returns at once. Any server's job: this server's waits on its settle event, another server's is polled from
    its row in the shared database (story 1.10); only `cancel_job` and `run_agent(resume_job=)`
    still refuse another server's job. Progress is reported every minute while waiting, so a
    long timeout is safe to pass. At `timeout_s`, this server's job whose session has ended
    or run out of time is waited for until its record is final; one whose session is still
    working comes back `running`.
    """
    return await _wait_one(job_id, timeout_s, ctx)


@mcp.tool()
async def wait_jobs(
    job_ids: list[str],
    timeout_s: int = 1800,
    mode: str = "all",
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Block for several jobs: all finished (mode="all"), first finished (mode="any"), or timeout_s.
    Each job's timeout_s counts from its own admission (queue time does not spend it): "all"
    ends when every job is done or past its cap, "any" at the first finish or then.
    Fallback only: prefer one blocking run_agent per job (each notifies on its own finish).
    mode="any" must be re-armed after every return or the rest finish unseen.
    Any server's ids mix (story 1.10): this server's jobs wait on their settle events, another
    server's are polled from their rows.
    Returns done (final records) and running (ids, status, elapsed). Progress every minute.
    At timeout_s, this server's jobs whose session has ended or run out of time are waited
    for until final; jobs whose session is still working come back in running.
    A done job's record is derived from the database: when that read fails, the whole call
    answers database_error — a partial record would be a lie about the jobs it leaves out.
    Likewise a row that disappears mid-wait (nothing deletes job rows; a database rewritten
    under the server would) answers unknown_job for the whole call, not a list entry.
    """
    if mode not in ("all", "any"):
        return {"error": "bad_argument", "message": "mode must be 'all' or 'any'"}
    if not job_ids:
        return {"error": "bad_argument", "message": "job_ids is empty"}
    # the act knows which kind each id is (own event or another process's row), dedups, waits
    # one reporter's line over every id and classifies each by where it stands (story 7.4b);
    # the bad_argument checks above are the tool's own arguments
    out = await hub.wait(job_ids, timeout_s, mode, _progress_sink(ctx), form="jobs")
    if "error" in out:
        return out
    done = [entry["record"] for entry in out["jobs"] if entry["settled"]]
    running = [entry["record"] for entry in out["jobs"] if not entry["settled"]]
    if not running:
        outcome = "all_done"
    elif done:
        outcome = "some_done"
    else:
        outcome = "timeout"
    return {"outcome": outcome, "done": done, "running": running}


@mcp.tool()
async def job_status(job_id: str) -> dict[str, Any]:
    """Current status, last activity, files changed, and result (if finished) of a job.

    `diff_files` is the worktree diff's file list, shell writes included (null for a job with
    no worktree, or before its finish); `files_touched` is only the paths the edit tools were
    given, so it never sees a file written through the shell.

    `tool_mix.read_share` is the share of the job's tool calls that only looked (read, searched,
    listed, inspected git), a classification of each call's stored command line;
    `tool_mix.unclassified` counts the calls it could not place (mostly commands cut in
    storage), so the share is a floor.

    Reads any localagents server's job: an in-process job gets its live summary, otherwise
    the row and its read-time derivations from the shared database."""
    return await hub.job_record(job_id)


@mcp.tool()
async def list_jobs(
    include_finished: bool = True, all: bool = False, limit: int = 50
) -> list[dict[str, Any]] | dict[str, Any]:
    """List jobs (newest last). This server session's; with all=True, every localagents
    server's jobs read from the shared database.

    limit: the newest N jobs only (default 50; 0 = no limit). The database keeps every job
    ever run, so all=True without a limit grows with the whole history."""
    return await hub.list_jobs(all=all, include_finished=include_finished, limit=limit)


@mcp.tool()
async def job_log(job_id: str, tail_lines: int = 80, tools: int = 0) -> dict[str, Any]:
    """Tail of a job's human-readable transcript (assistant text, tool calls, results).

    tail_lines=0 is the whole transcript (as list_jobs(limit=0) is); a negative tail_lines is
    bad_argument. Works for any localagents server's job. tools=N also returns the last N
    recorded tool calls (t, finished, tool, input, is_error), oldest first.

    Story 1.12 read order, in-process and foreign jobs alike: the ``transcripts`` row when
    present (the finished job — its text, surviving the file's retention), else the file (a
    running job, or a job from before this change); the note is said only when neither exists."""
    return await hub.job_log(job_id, tail_lines=tail_lines, tools=tools)


@mcp.tool()
async def cancel_job(job_id: str, ctx: Context | None = None) -> dict[str, Any]:
    """Cancel a running job (ends its agent session).

    A job still waiting in the queue leaves it without a session: `dropped`, error
    `cancelled while queued`, started_at null.
    Returns the final record once the session's teardown has settled it (seconds, up to
    2 minutes), with progress meanwhile; one not settled by then carries a `note` saying so."""
    # the act (7.7b) marks the cancel as asked and drops a queued job there and then; a
    # refusal (unknown_job, foreign_job, database_error) has no "session" key and is the
    # whole answer, as the store.get guard's dict was before
    reply = await hub.cancel(job_id)
    if "session" not in reply:
        return reply
    # No suspension between the answer and the cancel: a session that is running now is
    # stopped now, and a done job's task is left alone (the act's `session` is false for it
    # — its finally is finishing a session nobody asked to stop twice)
    if reply["session"]:
        task = _tasks.get(job_id)
        if task is not None:
            task.cancel()
    # a done job whose finally is still finishing its worktree gets the same wait as a cancelled
    # one: the record handed back is the settled one, with kept/note (DeepSeek review of 6005f94).
    # The wait is the settle hold alone (no cap of its own: 0): a cancelled or done job is held
    # (held_at_cap) until it settles or jobs.SETTLE_BACKSTOP_S passes, the one owner of how long
    # a teardown may take (the SDK's close alone can take ~20 s). The hub's one-job wait form
    # is exactly that hold with this tool's progress line (story 7.4b's reporter, built there).
    t0 = time.monotonic()
    out = await hub.wait([job_id], 0, "all", _progress_sink(ctx), form="job")
    if "error" in out:
        # the record cancel_job waited for cannot be built: answer database_error, not the
        # exception (story 1.9a row 1). No note: the settle is not what failed here, and the
        # reply must stay the plain database_error dict the guard used to give.
        return out
    entry = out["jobs"][0]
    record = entry["record"]
    if not entry["settled"]:
        # the settle wait ran out: say so, with the time it waited — the record is mid-finally
        # and may still move (story 1.9 item 3)
        record["note"] = f"cancel requested; the job had not settled after {round(time.monotonic() - t0)} s"
    return record


# ---------------------------------------------------------------- one-shot

@mcp.tool()
async def local_complete(
    prompt: str,
    model: str | None = None,
    endpoint: str | None = None,
    system: str | None = None,
    max_tokens: int = 4096,
    temperature: Annotated[float | None, Field(description="sampling's temperature, as a shorthand.")] = None,
    effort: Annotated[str | None, Field(description=f"Reasoning effort: {sampler.efforts_text()} (unset: "
                                                    "the model's default).")] = None,
    sampling: Annotated[dict[str, Any] | None, Field(description=(
        "Sampler settings, laid over the defaults set_sampling gave the model on its endpoint: "
        f"any of {sampler.keys_text()}. A key set to null drops its default for this call."))] = None,
) -> dict[str, Any]:
    """One-shot completion on a local model, no tools, no agent loop. Cheap offload for
    summaries, drafts, classification, translation, boilerplate. Returns the text."""
    if (bad_effort := sampler.effort_refusal(effort)) is not None:
        return {"error": "bad_argument", "message": bad_effort}
    if sampling is not None and not isinstance(sampling, dict):
        # checked before `temperature` is folded in, which would otherwise replace it unseen
        return {"error": "bad_argument", "message": "; ".join(sampler.check(sampling))}
    call = dict(sampling) if sampling is not None else None
    if temperature is not None:
        call = call or {}
        if call.get("temperature", temperature) != temperature:
            return {"error": "bad_argument",
                    "message": "temperature and sampling.temperature disagree; pass one"}
        call["temperature"] = temperature
    if call is not None and (bad_sampling := sampler.check(call, allow_none=True)):
        return {"error": "bad_argument", "message": "; ".join(bad_sampling)}
    # the act does the rest (story 7.6): resolve, body, levers, headers, the POST and its
    # error shapes, the reply. Everything above is the call's own — checks that need no
    # config, and temperature folded into sampling — and stays here.
    return await hub.complete({"prompt": prompt, "model": model, "endpoint": endpoint,
                               "system": system, "max_tokens": max_tokens, "effort": effort,
                               "sampling": call})


def _startup_writes(store: JobStore, config: str, transport: str) -> dict[str, Any]:
    """The session opens here (story 7.5): the hub's ``open_session`` fills the row the status
    line hangs its jobs on (config, transport) and, on this first call, sweeps the jobs a
    crashed server left behind (spec's lost rule — the only status write to another server's
    jobs), each write guarded independently exactly as this function always guarded them — a
    locked or broken database costs the write that failed, never the server (story 1.7 item 4,
    finding 11). Returns the act's ``{"session_id": ...}`` for main's atexit.
    Factor of main(), so a test can drive it without mcp.run(); the hub reaches the store
    through ``store_of`` (this module's ``store`` global), so a test that passes its own store
    binds it to the module first."""
    session = hub.open_session({"config": config, "transport": transport})
    # story 1.7 item 6: the pre-1.5a status/<pid>.json files are dead weight — the tables and
    # the heartbeat replaced them, and no code reads or writes that directory any more
    shutil.rmtree(state_dir() / "status", ignore_errors=True)
    return session


def _close_session() -> None:
    """main's atexit hook: close the session the hub holds AT EXIT, not the id startup got. A
    startup whose database was locked gets no id, and the handshake's open_session may open
    the row a moment later: an id captured at startup would then be refused and the row never
    marked stopped."""
    hub.close_session(hub.session_id)


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="localagents")
    # every subcommand localagents.main dispatches by hand before this parser runs, so that
    # `localagents --help` lists what works (operator 2026-11-04: calibrate was missing)
    ap.add_argument(
        "command", nargs="?", default="serve",
        choices=["serve", "statusline", "check", "smoke", "prune", "seed", "monitor", "d3", "router", "calibrate"],
        help="serve (default): run the MCP server; statusline: running local jobs for a status bar; "
             "check: the install's state, or with --url what serves at an address; "
             "smoke: the monitor's browser smoke; prune: delete old job directories; "
             "seed: an offline monitor database from the fixtures; monitor: the monitor page; "
             "d3: serve the router's decision model; router: the router's MCP server; "
             "calibrate: run the calibration set on an endpoint (each takes --help)",
    )
    ap.add_argument("--config", help="path to models.yaml (or set LOCALAGENTS_CONFIG)")
    ap.add_argument("--transport", default="stdio", choices=["stdio", "streamable-http", "sse"])
    ap.add_argument("--client", choices=sorted(clients.CLIENTS),
                    help="the coordinator this server serves: claude-code or opencode; without it "
                         "a stdio server takes the name the client gives at initialize, and "
                         "falls back to claude-code")
    a = ap.parse_args()
    if a.command == "statusline":  # normally short-circuited in __init__ before this module loads
        from .status import render

        print(render())
        return
    if a.config:
        os.environ["LOCALAGENTS_CONFIG"] = str(Path(a.config).expanduser().resolve())
    # the server row is the status line's spine: the hub opens the session (fill the row, sweep
    # jobs a crashed server left behind — spec's lost rule, the only status write to another
    # server's jobs), and marks the row stopped at exit through the hub's close act
    _startup_writes(store, str(config_path()), a.transport)
    atexit.register(_close_session)
    try:  # retention: old job directories go at startup and after every job (see jobs.prune)
        prune(_reg().defaults.job_retention_days)
    except OSError:
        pass
    if a.client:
        clients.apply(mcp, a.client)
        hub.open_session({"client": a.client})  # Epic 6.4: on the server row
        print(f"localagents: serving {a.client} (declared)", file=sys.stderr)
    elif a.transport == "stdio":
        def named(client: str, info: Any) -> None:
            hub.open_session({"client": client})  # a later call adds facts to the open session
            print(f"localagents: serving {client} (initialize clientInfo {info!r})", file=sys.stderr)

        clients.adapt_at_handshake(mcp, named)
    mcp.run(transport=a.transport)
