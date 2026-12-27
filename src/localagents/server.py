"""The MCP server exposing local-model agent delegation to a coordinator (Claude Code or OpenCode)."""

from __future__ import annotations

import asyncio
import atexit
import json
import math
import os
import shutil
import sqlite3
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

from . import clients, db, harnesses, jobs, status
from . import sampling as sampler
from .jobs import Job, JobStore, prune, state_dir
from .registry import ModelUnavailable, Registry, config_path, local_path
from .router import dispatch
from .router import queue as router_queue
from .router import scorecard
from .router.capacity import from_probe, prior_curve
from .router.decision import BriefUnresolved, DecisionUnavailable
from .hub import waits
from .hub.core import Hub, _database_error, is_database_error
from .runner import run_job
from .shim import Shim, _apply_levers

import logging
logging.getLogger("httpx").setLevel(logging.WARNING)

# the server's instructions and run_agent's description are the client's (Epic 6.1: one module
# per client, the shared text in clients/__init__.py); main() applies the declared client's, and
# this is the default's (Claude Code), which every caller importing the module sees
INSTRUCTIONS = clients.instructions(clients.DEFAULT)

# Returned inside tool results too: server instructions are far back in the prompt by the time a
# model is chosen, and the served list is whatever the user left running, vetted by nobody.
GUIDANCE = (
    "Served models are whatever is running, not a curated list. Verify and validate unknown or "
    "novel models before delegating to them, and confirm with the user that using one is appropriate. "
    "Prefer instruct/coder ids with context >= 128k; a context_warning means the window is too small "
    "for an agent session. Say which served model you are using."
)

@asynccontextmanager
async def _mcp_lifespan(_mcp_server: MCPServer):
    """The MCP server's startup hook (the low-level Server enters it around every serve): start
    the load sampler here so the mcp_servers heartbeat runs from the beginning, not from the
    first job. run_agent still calls _ensure_sampler() as a belt for paths that bypass this."""
    _ensure_sampler()
    yield {}


mcp = MCPServer("localagents", instructions=INSTRUCTIONS, lifespan=_mcp_lifespan)
store = JobStore()
# the lambda reads the module global at call time, so the tests that replace server.store per
# test (tests/conftest.py) reach the hub without any change of their own
hub = Hub(lambda: store)
shim = Shim(lambda jid: store.jobs.get(jid), endpoint_lookup=lambda name: _reg().endpoints.get(name))


def _reg() -> Registry:
    return Registry.load()


# ---------------------------------------------------------------- models

async def _exposed_endpoints(reg: Registry, conn: sqlite3.Connection, probes: dict[str, dict],
                             now: float) -> tuple[dict[str, dict], dict[str, dict]]:
    """Router 14a (design §7 "Exposed", "Accepted"): every real endpoint's admission facts as
    the queue reads them, from the probes already taken (no second probe, nothing inside a
    transaction), and the declared pools. Per endpoint: ``sessions`` (capacity, ours, foreign;
    the capacity model of its first served id), ``queue`` (the waiting entries and the head's
    priority), ``predicted_speed`` (the curve at the session a new job would be, ours + foreign
    + 1; None when the endpoint is down and no session can start), ``curve_state`` and
    ``pool`` with ``pool_sessions`` when the pool is declared. A pool's ``used`` is the sum
    over its members of ours plus foreign, the count its cap is compared with."""
    per: dict[str, dict] = {}
    used: dict[str, int] = {}
    for n, e in reg.endpoints.items():
        if e.is_router:
            continue
        probe = probes[n]
        served = (probe.get("models") or [""])[0]
        f = await dispatch.endpoint_facts(reg, conn, e, served, now, probes=probes)
        cap = f.capacity
        foreign = max(0, cap.requests_running - f.ours)
        waiting = router_queue.waiting(conn, f.endpoint_id, now) if f.endpoint_id is not None else []
        per[n] = {
            "sessions": {"capacity": cap.sessions_capacity, "ours": f.ours, "foreign": foreign},
            "queue": {"count": len(waiting),
                      "head_priority": (dispatch.queue_priority(waiting[0]["priority_rank"])
                                        if waiting else None)},
            "predicted_speed": (round(cap.curve.predict(f.ours + foreign + 1), 3)
                                if probe.get("up") else None),
            "curve_state": {"state": cap.curve.state, "points": cap.curve.n,
                            "measured": sorted(cap.curve.measured),
                            "holds_from": cap.curve.first_hold()},
            "pool": f.pool,
        }
        if f.pool is not None:
            used[f.pool] = used.get(f.pool, 0) + f.ours + foreign
    pools = {name: {"cap": spec["max_concurrent"],
                    "members": [m.name for m in reg.pool_members(name)],
                    "used": used.get(name, 0)}
             for name, spec in reg.pools.items()}
    for d in per.values():
        if d["pool"] is not None:
            d["pool_sessions"] = {"cap": pools[d["pool"]]["cap"], "used": pools[d["pool"]]["used"]}
    return per, pools


def _exposed_router(conn: sqlite3.Connection, pools: dict[str, dict]) -> dict[str, Any]:
    """Router 14a (design §4, §8 "Notices, not triggers"): the router entry's scorecard facts.
    ``calibrated_rows`` are the live rows with a complete core run; ``notices`` the rows whose
    notices are not empty, each with them; ``pools`` every declared pool. A probe set that
    cannot be read is named as ``probe_set_error``: the set-upgrade notice needs its version,
    so the listing says it could not look rather than reading as no notice."""
    from .router import calibrate

    out: dict[str, Any] = {}
    try:
        installed = calibrate.load_set().version
    except Exception as e:  # noqa: BLE001  the manifest is operator input: named, never raised
        installed = None
        out["probe_set_error"] = f"{type(e).__name__}: {e}"
    live = scorecard.rows(conn)
    out["calibrated_rows"] = [{"endpoint": r.endpoint_name, "served_id": r.served_id}
                              for r in live if scorecard.core_complete(conn, r.id)]
    notices = []
    for r in live:
        got = scorecard.notices(conn, r.id, installed)
        if got:
            notices.append({"endpoint": r.endpoint_name, "served_id": r.served_id, "notices": got})
    out["notices"] = notices
    out["pools"] = pools
    return out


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
    reg = _reg()
    probes = await reg.probe_all()
    # the fleet's window span over the real endpoints' probed windows; [] when none answered
    windows = [
        w
        for n, e in reg.endpoints.items()
        if not e.is_router
        for w in (probes[n].get("context") or {}).values()
    ]
    context_range = [min(windows), max(windows)] if windows else []
    # router 14a: the queue's facts, read after every probe; a database failure leaves them out
    # and says so, and the live listing stands
    facts_error = None
    exposed: dict[str, dict] = {}
    router_facts: dict[str, Any] = {}
    try:
        conn = store.conn
        exposed, pools = await _exposed_endpoints(reg, conn, probes, time.time())
        router_facts = _exposed_router(conn, pools)
    except (sqlite3.Error, db.SchemaError) as e:
        exposed, router_facts = {}, {}
        facts_error = f"{type(e).__name__}: {e}"
    endpoints = {}
    for n, e in reg.endpoints.items():
        d = {"base_url": e.url, "backend": e.backend, "host": e.host, "notes": e.notes, **probes[n]}
        if e.is_router:
            d["router"] = True
            d["context_range"] = context_range
            d.update(router_facts)
        else:
            d.update(exposed.get(n, {}))
            defaults = {m: v for m in probes[n].get("models") or []
                        if (v := sampler.defaults_for(reg.sampling, n, m))}
            if defaults:
                d["sampling"] = defaults
            # `backend_sampling` (the server's own defaults, from the probe) is already in d
        endpoints[n] = d
    out = {
        "config": str(reg.path),
        "server_cwd": os.getcwd(),
        "default_model": reg.defaults.model,
        "endpoints": endpoints,
        "guidance": GUIDANCE,
    }
    if facts_error is not None:
        out["facts_error"] = facts_error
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
    reg = _reg()
    reg.local.setdefault("endpoints", {})[name] = {
        k: v for k, v in dict(base_url=base_url, backend=backend, host=host, notes=notes).items() if v
    }
    reg.save()
    reg = _reg()
    probe = await reg.probe(reg.endpoints[name])
    return {"ok": True, "endpoint": name, "probe": probe, "config": str(local_path(reg.path))}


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
    reg = _reg()
    if endpoint != "*":
        ep = reg.endpoints.get(endpoint)
        if ep is None:
            return {"error": "bad_argument", "message": f"no endpoint '{endpoint}' in the config "
                    f"(one of {', '.join(sorted(reg.endpoints))}, or '*')"}
        if ep.is_router:
            return {"error": "bad_argument", "message": f"'{endpoint}' is a router entry and serves no "
                    "model; set the defaults on the real endpoints (or '*')"}
    if not isinstance(model, str) or not model:
        return {"error": "bad_argument", "message": "model must be a served id, a glob or '*'"}
    if sampling is not None and (bad := sampler.check(sampling)):
        return {"error": "bad_argument", "message": "; ".join(bad)}

    block = reg.local.get("sampling")
    block = block if isinstance(block, dict) else {}
    entries = block.get(endpoint)
    entries = entries if isinstance(entries, dict) else {}
    if sampling is None:
        entries.pop(model, None)
    else:
        entries[model] = dict(sampling)
    if entries:
        block[endpoint] = entries
    else:
        block.pop(endpoint, None)
    if block:
        reg.local["sampling"] = block
    else:
        reg.local.pop("sampling", None)
    reg.save()

    reg = _reg()
    scope = [e for e in reg.real_endpoints() if endpoint in ("*", e.name)]
    probes = await asyncio.gather(*(reg.probe(e) for e in scope))
    effective = {
        e.name: {m: sampler.defaults_for(reg.sampling, e.name, m) for m in (p.get("models") or [])}
        for e, p in zip(scope, probes)
    }
    return {"ok": True, "endpoint": endpoint, "model": model, "entry": sampling,
            "effective": effective, "config": str(local_path(reg.path))}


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


LOAD_SAMPLE_S = 10.0
_sampler: asyncio.Task | None = None
_shim_port_recorded = False  # shim.port is the process's: describe_server(shim_port=...) runs once


async def _sample_tick() -> None:
    """One sampler tick (fold 2): heartbeat this server's row (jobs or not: the status line
    reads liveness from it); probe the endpoints of RUNNING sessions only — a queued job is
    not a running session, its endpoint is probed by its own admission wake, not here — and
    write each one's sample to endpoint_load (``_load_sample``: the session capacity, live
    requests, the server's queue depth and our sessions; idle servers write no load rows: old
    ones age out by ``updated``); run the stall scan here (§7 "Stalled sessions": once per stall
    episode, nothing cancelled), independent of the queue, so a stalled session is flagged
    even while nothing is queued behind it; and repair this process's settled jobs whose drop
    write failed at the drop, before the phantom queue entry blocks its endpoint for good."""
    store.heartbeat()
    running = [j for j in store.jobs.values() if j.status == "running"]
    reg = _reg()
    if running:
        loads: dict[str, str] = {}
        for name in dict.fromkeys(j.endpoint for j in running):
            ep = reg.endpoints.get(name)
            if ep is None:
                continue
            probe = await reg.probe(ep)
            mine = [j for j in running if j.endpoint == name]
            try:
                loads[name] = _load_sample(ep, probe, [j.model for j in mine],
                                           next((j.endpoint_id for j in mine if j.endpoint_id is not None), None))
            except Exception:  # noqa: BLE001 -- a probe value from_probe cannot read (or a locked
                continue       # read) writes no sample: the line shows no capacity, and the stall
                               # scan and the drop repair below still run this tick
        store.record_endpoint_load(loads)
    await dispatch.stall_scan(store, store.conn, reg, time.time())
    _repair_settled_drops()


def _load_sample(ep, probe: dict, served_ids: list[str], endpoint_id: int | None) -> str:
    """One endpoint's endpoint_load text (status-sessions; ``status.load_sample``): the
    session capacity admission gates on (``capacity.from_probe``, the entry's max_concurrent
    applied; a pooled model's count depends on its window, so with several served ids running
    here the smallest, never the largest), None when the probe could not see the endpoint (a
    read that could not see never says free); the live requests ``from_probe`` reads; the
    server's own queue depth; and our admitted sessions now (``queue.occupancy``), so the
    status line's foreign count is this tick's ``Capacity.admits`` arithmetic."""
    caps = [from_probe(ep, probe, sid, prior_curve("other")) for sid in dict.fromkeys(served_ids)]
    up = bool(probe.get("up")) and bool(caps)
    sessions = min(c.sessions_capacity for c in caps) if up else None
    running = caps[0].requests_running if up else 0
    waiting = (probe.get("load") or {}).get("requests_waiting") if up else 0
    ours = router_queue.occupancy(store.conn, [endpoint_id], time.time()) if endpoint_id is not None else 0
    return status.load_sample(sessions, running, int(waiting or 0), ours)


def _repair_settled_drops() -> None:
    """Fold 2 (Task 12 review, probe 4B): a drop whose writes failed (a locked database at
    the moment of the drop) settled the job `dropped` in memory and told the caller so, but
    left the row `queued` and the queue entry alive — a phantom that heads its endpoint's
    queue and blocks every later entry, capacity freed or not. This process repairs its own
    settled jobs: every job it holds that is `dropped` and settled in memory but whose row
    still reads `queued` (or still has a queue entry) gets its `mark_dropped` retried with
    the error it settled with. A foreign job is the other server's (or a restart's) to
    repair; the retry never raises — the next tick tries again."""
    conn = store.conn
    for j in list(store.jobs.values()):
        if j.status != "dropped" or not j.settled or j._conn is None:
            continue
        try:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (j.id,)).fetchone()
            entry = conn.execute("SELECT 1 FROM queue_entries WHERE job_id = ?",
                                 (j.id,)).fetchone()
        except (sqlite3.Error, db.SchemaError):  # the database is having its own bad day
            continue
        if row is None or (row["status"] != "queued" and entry is None):
            continue  # no phantom: the drop's writes landed, or another process ended the row
        try:
            router_queue.mark_dropped(conn, j.id, j.error or "dropped", time.time())
            j._log_safe(f"[queue-repair] retried the failed drop: {j.error or 'dropped'}")
            dispatch.notify()  # a blocked head may have freed: the waiting loops wake now
        except Exception as e:  # noqa: BLE001 -- the tick must not die on a locked database
            j._log_safe(f"[queue-repair] retry failed: {type(e).__name__}: {e}")


async def _sample_endpoint_load() -> None:
    """The LOAD_SAMPLE_S loop around one tick: the tick itself never takes the server down."""
    while True:
        try:
            await _sample_tick()
        except Exception:  # noqa: BLE001  the status bar must never take the server down
            pass
        await asyncio.sleep(LOAD_SAMPLE_S)


def _ensure_sampler() -> None:
    global _sampler
    if _sampler is None or _sampler.done():
        _sampler = asyncio.create_task(_sample_endpoint_load())


# ---------------------------------------------------------------- agents

# the row statuses that mean the job is over — Job.done's list itself (jobs.TERMINAL_STATUSES).
# Since story 7.4b nothing here reads it (the waits, its last readers, live in the hub, which
# reads jobs.TERMINAL_STATUSES); the name stays because tests/test_3_11a.py and
# tests/test_query_plans.py pin this as one constant with Job.done's list, not two tuples.
_TERMINAL_STATUSES = jobs.TERMINAL_STATUSES


def _foreign_job_error(job_id: str) -> dict[str, str] | None:
    """The id exists in the shared database but not in this process: another server's job.
    cancel_job and run_agent(resume_job=) act on the process and keep refusing it (spec "Tool
    contract decisions", corrected for the waits by story 1.10); job_status, job_log, list_jobs
    and now the waits read any server's rows instead."""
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


def _foreign_or_unknown(job_id: str, e: KeyError) -> dict[str, Any]:
    """The unknown-job answer shared by cancel/resume (the waits grew their own answer in
    story 1.10): another server's job if the shared row says so, plain unknown_job if it does
    not exist. A row read that fails answers
    database_error — "not found" would be a lie when the finding itself failed, so
    _foreign_job_error's error propagates here and is answered (story 1.9 item 6)."""
    try:
        foreign = _foreign_job_error(job_id)
    except (sqlite3.Error, db.SchemaError) as db_e:
        return _database_error(db_e)
    return foreign or {"error": "unknown_job", "message": e.args[0]}


class JobRefused(Exception):
    """A start_job refusal, carrying the dict run_agent's tool returns: a router guard, a
    resolution failure, a bad argument or a failed job record."""

    def __init__(self, reply: dict[str, Any]) -> None:
        super().__init__(reply.get("message") or reply.get("error") or "job refused")
        self.reply = reply


def _bad(message: str) -> JobRefused:
    return JobRefused({"error": "bad_argument", "message": message})


async def _route(reg: Registry, router_ep: Any, task: str, work: str, priority: str,
                 tolerance: float | None, avoided: str | None) -> "dispatch.Routed":
    """§4 steps 1-4 for a job aimed at the router entry; every refusal is a JobRefused carrying
    the dict run_agent returns (no job exists yet)."""
    client = _d3_client()
    try:
        return await dispatch.route(reg, store.conn, router_ep, task, work, priority, tolerance,
                                    avoid_served_id=avoided, client=client)
    except BriefUnresolved as e:
        raise JobRefused(e.to_dict()) from e
    except DecisionUnavailable as e:
        raise JobRefused(e.to_dict()) from e
    except dispatch.NoRoute as e:
        raise JobRefused(e.to_dict()) from e
    except (sqlite3.Error, db.SchemaError, json.JSONDecodeError) as e:
        raise JobRefused(_database_error(e)) from e
    finally:
        if client is not None:
            await client.aclose()


def _d3_client() -> httpx.AsyncClient | None:
    """The d3 client's transport for a routed run_agent; None lets route() open and close its
    own (a seam for tests, like router.mcp._client)."""
    return None


async def _queue_then_run(job: Job, reg: Registry, res: Any, admitted: bool,
                          run_kw: dict[str, Any]) -> None:
    """The job's task: the queue first (design §7: admission sits before the session, so the
    runner's ``timeout_s`` wraps the session only), then run_job. A job that leaves the queue
    without a session never reaches run_job; admit_or_wait has settled it. Every session that
    ends here wakes this process's queued jobs."""
    try:
        if not admitted:
            res = await dispatch.admit_or_wait(store, store.conn, job, reg)
            if res is None:
                return
        await run_job(job, reg, res, **run_kw)
    finally:
        dispatch.notify()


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
    copy_ticket_from: str | None = None,
    mcp_servers: dict[str, Any] | None = None,
    thinking: bool | None = None,
    effort: str | None = None,
    sampling: dict[str, Any] | None = None,
    strict_mcp_config: bool | None = None,
    setting_sources: list[str] | None = None,
    resume_session: str | None = None,
    run_cwd: str | None = None,
    worktree: dict[str, Any] | None = None,
    background_tasks: bool | None = None,
    harness: str | None = None,
    owner_session: str | None = None,
) -> Job:
    """Record one job, pass it through admission and start its task: run_agent's dispatch
    between the tool's arguments and the running job (router 8, router 12).

    A caller that cannot start a job gets ``JobRefused`` carrying the dict run_agent returns
    for the same refusal. A job aimed at the router entry (``model`` or ``endpoint`` naming it,
    or ``defaults.model``) is routed (design §4): the brief is scored and a REAL row chosen; the
    record names that row's endpoint and served id and carries ``routed_by`` and a ticket. Every
    job, routed or named, gets a queue entry in the transaction that records it, and one
    admission attempt here before its task starts; a job that cannot admit waits in its task
    (``dispatch.admit_or_wait``) and the runner starts only at admission. ``admit``: ``queue``
    waits, ``now`` refuses with ``would_queue`` and creates no job, ``force`` writes an admitted
    entry and skips the wait (§7). ``avoid_job`` filters that job's served id from the routed
    choice and refuses a named model serving it (§7 "Decided"). ``copy_ticket_from`` is a
    resumed routed job's previous job (its ticket is copied, marked resumed). ``priority`` and
    ``calibration`` are the caller's (§4, §10); ``mcp_servers``, ``thinking``, ``effort``,
    ``strict_mcp_config``, ``setting_sources`` and ``background_tasks`` are handed to run_job
    (which resolves a None against the config); ``resume_session``,
    ``run_cwd`` and ``worktree`` carry a resumed job's state, run_agent owns that preamble.
    ``harness`` (None: the config's ``defaults.harness``) is recorded on the job and runs its
    session; ``owner_session`` is the calling client's session id, when it sent one (Epic 6.4).
    ``sampling`` is the caller's sampler settings, laid over the config's defaults for the row
    the job lands on (sampling.resolve) and written into each request by the shim.
    """
    if priority not in ("urgent", "normal", "background"):
        raise _bad("priority must be 'urgent', 'normal' or 'background'")
    if admit not in ("queue", "now", "force"):
        raise _bad("admit must be 'queue', 'now' or 'force'")
    if tolerance is not None and (isinstance(tolerance, bool) or not isinstance(tolerance, (int, float))
                                  or not math.isfinite(tolerance) or tolerance < 0):
        raise _bad("tolerance must be a number of 0 or more")
    if (bad_effort := sampler.effort_refusal(effort)) is not None:
        raise _bad(bad_effort)
    if sampling is not None and (bad_sampling := sampler.check(sampling, allow_none=True)):
        raise _bad("; ".join(bad_sampling))

    reg = _reg()
    defaults = reg.defaults  # the 6.8 review: the check and the job read one config, not two
    if (harness or defaults.harness) == "opencode":
        # Epic 6.8: the job's policy in OpenCode's terms; a setting with no equivalent is refused
        # here, before the job exists, never dropped (harnesses/opencode_policy.py)
        from .harnesses import SessionSpec, opencode_policy, policy

        def spec(**caller: Any) -> SessionSpec:
            return SessionSpec(defaults=defaults, shim_base_url="", background=(
                defaults.background_tasks if background_tasks is None else background_tasks), **caller)

        refused = opencode_policy.translate(policy.resolve(spec(
            permission_mode=permission_mode, max_turns=max_turns, allowed_tools=allowed_tools,
            system_prompt_append=system_prompt_append, mcp_servers=mcp_servers, thinking=thinking,
            effort=effort, strict_mcp_config=strict_mcp_config, setting_sources=setting_sources))).refused
        if refused:
            # a refusal the config's defaults alone produce says so (the 6.8 review: an
            # untranslatable value in models.yaml refused every job with no hint it was the config)
            from_config = set(opencode_policy.translate(policy.resolve(spec())).refused)
            raise _bad("the opencode harness cannot honour: " + "; ".join(
                r + (" (from the config's defaults in models.yaml)" if r in from_config else "") for r in refused))
    work = str(Path(cwd or os.getcwd()).expanduser().resolve())
    avoided = None
    if avoid_job is not None:
        try:
            avoided = dispatch.served_id_of(store.conn, avoid_job)
        except (sqlite3.Error, db.SchemaError) as e:
            raise JobRefused(_database_error(e)) from e
        if avoided is None:
            raise _bad(f"avoid_job names no job with a recorded model: '{avoid_job}'")

    # A router entry named by model, by endpoint, or by defaults.model routes the job (the M1
    # guard's reading, before resolve: resolve probes the fleet for nothing).
    pinned = reg.endpoints.get(endpoint) if endpoint else None
    # fold 2: a router entry named as `endpoint` routes the job itself, so a real `model`
    # named alongside it was silently ignored (the router won). It is a contradiction: refuse,
    # naming both. The router named as `endpoint` alone routes exactly like `model=<router>`.
    if pinned is not None and pinned.is_router and model and model != pinned.name:
        raise _bad(f"endpoint '{pinned.name}' is a router entry: it routes the job itself, so a "
                   f"real model cannot be named with it (model '{model}'). Pass the router as "
                   "endpoint alone (or as model), or name one model with a real endpoint.")
    wanted = model or getattr(reg.defaults, "model", None)
    named_router = pinned if pinned is not None and pinned.is_router else (
        reg.endpoints.get(wanted) if wanted and wanted in reg.endpoints else None)
    # the consumer's live acceptance (2026-11-04, job ff8db6cb): the mirror case, a router
    # named as `model` with a REAL `endpoint` forced beside it, silently dropped the endpoint
    # and routed. Same contradiction, same answer: refuse, naming both. A steering argument
    # is never lost in silence.
    if (named_router is not None and named_router.is_router and pinned is not None
            and not pinned.is_router):
        raise _bad(f"model '{named_router.name}' is a router entry: it picks the endpoint itself, "
                   f"so a real endpoint cannot be forced with it (endpoint '{pinned.name}'). Route "
                   "with the router alone, or name one model with a real endpoint.")
    routed = None
    if named_router is not None and named_router.is_router:
        if named_router.invalid:
            raise JobRefused({"error": "model_unavailable",
                              "message": f"router entry '{named_router.name}' is not usable: "
                                         f"{named_router.invalid}. Fix models.yaml.",
                              "guidance": GUIDANCE})
        routed = await _route(reg, named_router, task, work, priority, tolerance, avoided)
        res = routed.resolution
    else:
        try:
            res = await reg.resolve(model=model, endpoint=endpoint)
        except ModelUnavailable as e:
            raise JobRefused({**e.to_dict(), "guidance": GUIDANCE}) from e
        if res.endpoint.is_router:
            # resolve answers a router entry only when it was named, which the branch above
            # took: kept as the net, so a router entry never reaches the runner as an endpoint
            raise JobRefused({"error": "not_routable",
                              "message": f"endpoint '{res.endpoint.name}' is a router; name it as "
                                         "model to route a job",
                              "guidance": GUIDANCE})
        if avoided is not None and res.served_model == avoided:
            raise _bad(f"model '{res.served_model}' is the one avoid_job {avoid_job} ran on; name "
                       "another model, or route with model='auto'")

    # the admission facts, read before the record (probes outside any transaction, §7)
    now = time.time()
    try:
        if routed is not None:
            facts = routed.facts
        else:
            facts = await dispatch.endpoint_facts(reg, store.conn, res.endpoint, res.served_model, now)
        copied = None
        routed_by = None
        if copy_ticket_from is not None and routed is None:
            prev = dispatch.read_ticket(store.conn, copy_ticket_from)
            if prev is not None:
                copied = dispatch.resumed_ticket(prev, copy_ticket_from, priority=priority)
                prev_job = store.jobs.get(copy_ticket_from)
                routed_by = prev_job.routed_by if prev_job is not None else None
        if admit == "now":
            if routed is not None and routed.decision.queue_for is not None:
                q = routed.decision.queue_for
                raise JobRefused(dispatch.would_queue(q.queued_ahead + 1, q.expected_wait_s,
                                                      dispatch.alternatives(routed.decision), routed.ticket))
            if routed is None:
                admits, position, wait = dispatch.named_wait(store.conn, facts, priority, now)
                if not admits:
                    raise JobRefused(dispatch.would_queue(position, wait, [], copied))
    except (sqlite3.Error, db.SchemaError, json.JSONDecodeError) as e:
        raise JobRefused(_database_error(e)) from e

    # the sampler settings: the config's defaults for the row the job lands on, then the call's
    resolved = sampler.resolve(reg.sampling, res.endpoint.name, res.served_model, sampling)

    # Everything that can raise runs before new() or cannot raise after it: a job that exists
    # without its task stays `queued` for good (review of 1.7, finding 4). The shim serves every
    # job and does not depend on this one, so it starts first.
    await shim.start()
    try:
        # the jobs row, its queue entry and a routed job's ticket: one transaction (router 12)
        job = dispatch.new_job(
            store,
            priority=priority,
            forced=admit == "force",
            routed=routed,
            copy_ticket=copied,
            task=task,
            model=res.served_model,
            endpoint=res.endpoint.name,
            base_url=res.endpoint.url,
            cwd=work,
            run_cwd=run_cwd or work,
            isolation=isolation,
            backend=res.endpoint.backend,
            host=res.endpoint.host,
            worktree=worktree,
            dump=reg.defaults.dump_requests,
            log_events=reg.defaults.log_events or os.environ.get("LOCALAGENTS_LOG_EVENTS") == "1",
            context=res.context,
            calibration=calibration,
            harness=harness or reg.defaults.harness,
            owner_session=owner_session,
            **({"routed_by": routed_by} if routed is None and routed_by is not None else {}),
        )
    except (sqlite3.Error, db.SchemaError) as e:
        # a refusal like the others, not a bare tool error: the SDK keeps an exception's text out
        # of the reply, and the caller should see "database is locked" (review of 1.7, finding 8).
        # The store opens lazily, so this new() is often the first use and a newer-schema file
        # raises db.SchemaError (a RuntimeError) here too — the guard must take it (1.9a review)
        raise JobRefused({"error": "database_error", "message": f"the job could not be recorded: {e}"}) from e
    job._route = routed
    # Nothing between new() and create_task may raise: each step below is guarded, and a failed
    # first admission leaves the job to its task's loop, never without a task.
    admitted = admit == "force"
    if admitted:
        job._log_safe("[queue] admitted at once: admit='force' (the entry is counted)")
    else:
        try:
            admitted = dispatch.try_admit_now(store.conn, job, facts, time.time())
            if not admitted:
                dispatch.note_queued(store.conn, job, facts, time.time())
        except Exception as e:  # noqa: BLE001 -- the loop retries what this attempt could not do
            job._log_safe(f"[queue-error] first admission: {type(e).__name__}: {e}")
    if not admitted and admit == "now":
        # the check above (try_admit's own predicate, fix wave 3) saw room and another admission
        # took it first: the caller asked not to wait, so the job leaves the queue (dropped,
        # never ran) and the call says would_queue
        try:
            dropped = router_queue.mark_dropped(store.conn, job.id, dispatch.ADMIT_NOW_LOST_RACE,
                                                time.time())
        except Exception as e:  # noqa: BLE001
            job._log_safe(f"[queue-error] admit='now' drop: {type(e).__name__}: {e}")
            dropped = False
        if dropped:
            job.status, job.error, job.finished_at = "dropped", dispatch.ADMIT_NOW_LOST_RACE, time.time()
            job._done.set()
            reply = dispatch.would_queue(1, job._queue_estimate,
                                         dispatch.alternatives(routed.decision) if routed else [],
                                         routed.ticket if routed else copied)
            reply["message"] += (f"; another admission took the slot between the check and the claim"
                                 f" (job {job.id} is dropped)")
            raise JobRefused(reply)
    global _shim_port_recorded
    if not _shim_port_recorded and shim.port:
        # Nothing between new() and create_task may raise: a job without its task stays `queued`
        # for good. So any failure here is a line, and the line itself may fail (a full disk, a
        # read-only state directory): stderr then (DeepSeek review of 6005f94).
        try:
            store.describe_server(shim_port=shim.port)  # once: the port is the process's, not the job's
            _shim_port_recorded = True  # only on success: a dropped write is retried by the next job
        except Exception as e:  # noqa: BLE001
            job._log_safe(f"[db-error] shim_port: {type(e).__name__}: {e}")
    _ensure_sampler()
    # router 9d: the levers the caller set, for the shim to write into the relayed body
    levers = {k: v for k, v in (("thinking", thinking), ("effort", effort), ("sampling", resolved or None))
              if v is not None}
    if levers:
        job.levers = levers
    job._sampling_call = sampling
    job._task = asyncio.create_task(_queue_then_run(job, reg, res, admitted, dict(
        permission_mode=permission_mode,
        max_turns=max_turns,
        allowed_tools=allowed_tools,
        system_prompt_append=system_prompt_append,
        resume_session=resume_session,
        timeout_s=timeout_s,
        shim_base_url=shim.base_url_for(job.id),
        mcp_servers=mcp_servers or {},
        thinking=thinking,
        effort=effort,
        strict_mcp_config=strict_mcp_config,
        setting_sources=setting_sources,
        background_tasks=background_tasks,
    )))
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

    run_cwd = work
    resume_session = None
    worktree: dict[str, Any] | None = None
    copy_from = None
    if resume_job:
        try:
            prev = store.get(resume_job)
        except KeyError as e:
            return _foreign_or_unknown(resume_job, e)
        if not prev.settled:
            # settled, not done: a job still in run_job's finally may be removing the very tree
            # the resume would reuse (review of 1.7)
            return {
                "error": "job_running",
                "message": f"job {prev.id} has not finished; wait_job for it, then resume",
            }
        if not prev.session_id:
            return {"error": "bad_argument", "message": f"job {resume_job} has no session to resume"}
        resume_session = prev.session_id
        # the resumed session runs as its first run did unless the call says otherwise (None:
        # the first run never reached run_job, which resolves it: the config's then)
        if background_tasks is None:
            background_tasks = prev._background_tasks
        if effort is None:
            effort = (prev.levers or {}).get("effort")
        if sampling is None:
            sampling = prev._sampling_call
        # a session resumes in the harness that holds it (Epic 6.4): another harness has no
        # such session to resume
        if harness is not None and harness != prev.harness:
            return {"error": "bad_argument",
                    "message": f"job {resume_job} ran in {prev.harness}; a resume runs in the same harness"}
        harness = prev.harness
        # Continue where the session was. A worktree job keeps its tree: if the tree is gone
        # (removed because the job changed nothing) run_job recreates it at the same path, so
        # the paths the session remembers still resolve.
        work, run_cwd = prev.cwd, prev.run_cwd
        if prev.worktree:
            isolation = "worktree"
            worktree = {k: prev.worktree[k] for k in ("repo", "path", "root", "branch", "base")}
        else:
            isolation = "none"
            if not Path(run_cwd).is_dir():
                return {"error": "bad_argument", "message": f"cwd of job {resume_job} no longer exists: {run_cwd}"}
        # design §4: the session's prefix cache lives on the row that ran it, so a router name
        # passed as model is ignored and the job resumes on that row, its ticket copied
        try:
            named = _reg().endpoints.get(model) if model else None
        except Exception:  # noqa: BLE001 -- a config start_job will read again and answer
            named = None
        if named is not None and named.is_router:
            model = None
            endpoint = None if endpoint == named.name else endpoint
        # Continue on the model that ran the session, not on whatever is the default now.
        if model is None:
            model, endpoint = prev.model, endpoint or prev.endpoint
            copy_from = prev.id

    try:
        job = await start_job(
            task, model=model, endpoint=endpoint, cwd=work, isolation=isolation,
            permission_mode=permission_mode, max_turns=max_turns,
            allowed_tools=allowed_tools, system_prompt_append=system_prompt_append,
            timeout_s=timeout_s, resume_session=resume_session, run_cwd=run_cwd,
            worktree=worktree, priority=priority, admit=admit, tolerance=tolerance,
            avoid_job=avoid_job, copy_ticket_from=copy_from, background_tasks=background_tasks,
            effort=effort, sampling=sampling, harness=harness, owner_session=clients.owner_session(ctx),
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
    try:
        job = store.get(job_id)
    except KeyError as e:
        return _foreign_or_unknown(job_id, e)
    if not job.done and job._task:
        # fix wave 3 (N1): this cancel is the operator's, so the queue loop's CancelledError
        # writes `cancelled while queued`; a cancel without the mark is the server exiting
        job._cancel_requested = True
        if job.status == "queued" and not job._admitted.is_set():
            # router 12: a job waiting in our queue leaves it without a session, here and now
            # (design §7 "Accepted": dropped, "cancelled while queued"): a task cancelled before
            # its first step never runs a line of its loop, so the drop cannot be left to it
            dispatch.end_queued(store.conn, job, dispatch.CANCELLED_WHILE_QUEUED)
        job._task.cancel()
        if job.status == "queued":
            await asyncio.sleep(0)  # let the cancel land
            if job._task.done() and not job.settled:
                # admitted, but the task was cancelled before run_job's first line: no session
                # was ever started, so it is the same never-ran drop
                dispatch.end_queued(store.conn, job, dispatch.CANCELLED_WHILE_QUEUED)
    # a done job whose finally is still finishing its worktree gets the same wait as a cancelled
    # one: the record handed back is the settled one, with kept/note (DeepSeek review of 6005f94).
    # The wait is the settle hold alone (no cap of its own: 0): a cancelled or done job is held
    # (held_at_cap) until it settles or jobs.SETTLE_BACKSTOP_S passes, the one owner of how long
    # a teardown may take (the SDK's close alone can take ~20 s)
    t0 = time.monotonic()
    # the hub-private reporter import is transitional: story 7.7 moves this settle hold into
    # the hub's own `cancel` act (7.4b)
    await store.wait(job_id, 0, progress=waits._progress_reporter(store, _progress_sink(ctx)), settle=True)
    out = await hub.job_record(job.id)
    if is_database_error(out):
        # the record cancel_job waited for cannot be built: answer database_error, not the
        # exception (story 1.9a row 1) — hub.job_record returns that dict where the old helper
        # raised into this site's own guard. No note: the settle is not what failed here, and
        # the reply must stay the plain database_error dict the guard used to give.
        return out
    if not job.settled:
        # the settle wait ran out: say so, with the time it waited — the record is mid-finally
        # and may still move (story 1.9 item 3)
        out["note"] = f"cancel requested; the job had not settled after {round(time.monotonic() - t0)} s"
    return out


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
    reg = _reg()
    try:
        # real_only: this posts to /v1/messages itself, and a router entry serves no such
        # route — the routing layer is a run_agent story, not a one-shot.
        res = await reg.resolve(model=model, endpoint=endpoint, real_only=True)
    except ModelUnavailable as e:
        return e.to_dict()
    body: dict[str, Any] = {
        "model": res.served_model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if system:
        body["system"] = system
    resolved = sampler.resolve(reg.sampling, res.endpoint.name, res.served_model, call)
    _apply_levers(body, {"effort": effort, "sampling": resolved}, messages_api=True)
    headers = {**res.endpoint.auth_headers(), "anthropic-version": "2023-06-01"}
    try:
        async with httpx.AsyncClient(timeout=reg.defaults.timeout_s) as c:
            r = await c.post(f"{res.endpoint.url}/v1/messages", json=body, headers=headers)
    except httpx.HTTPError as e:
        return {
            "error": "backend_error", "endpoint": res.endpoint.name, "base_url": res.endpoint.url,
            "message": f"{type(e).__name__}: {e}",
        }
    if r.status_code != 200:
        return {"error": "backend_error", "status": r.status_code, "body": r.text[:2000]}
    try:
        data = r.json()
    except ValueError:
        return {"error": "backend_error", "status": r.status_code, "body": r.text[:2000], "message": "response was not JSON"}
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    return {
        "model": res.served_model,
        "endpoint": res.endpoint.name,
        "text": text,
        "stop_reason": data.get("stop_reason"),
        "usage": data.get("usage"),
        **({"sampling": resolved} if resolved else {}),
    }


def _startup_writes(store: JobStore, config: str, transport: str) -> None:
    """The two startup writes to this server's row and the crashed servers' jobs: fill the row
    the status line hangs its jobs on, then sweep jobs a crashed server left behind (spec's lost
    rule — the only status write to another server's jobs). A locked or broken database costs
    the write that failed, never the server: the spec accepts a dropped update, not a dropped server (story 1.7
    item 4). Factor of main(), so a test can drive it without mcp.run()."""
    # two tries: the writes are independent, and a failed describe must not skip the sweep
    # (review of 1.7, finding 11)
    # Both writes touch store.conn, which is the store's first use of the database: a file at
    # a newer schema raises db.SchemaError (a RuntimeError, not a sqlite3.Error) out of migrate
    # through it, and that is the same dropped write, not a crash (review of 1.9a, row 1).
    try:
        store.describe_server(config=config, transport=transport)
    except (sqlite3.Error, db.SchemaError) as e:
        print(f"localagents: startup server-row write skipped: {e}", file=sys.stderr)
    try:
        store.mark_lost_jobs()
    except (sqlite3.Error, db.SchemaError) as e:
        print(f"localagents: startup lost-job sweep skipped: {e}", file=sys.stderr)
    # story 1.7 item 6: the pre-1.5a status/<pid>.json files are dead weight — the tables and
    # the heartbeat replaced them, and no code reads or writes that directory any more
    shutil.rmtree(state_dir() / "status", ignore_errors=True)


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
    # the server row is the status line's spine: fill it, sweep jobs a crashed server left
    # behind (spec's lost rule — the only status write to another server's jobs), mark stopped at exit
    _startup_writes(store, str(config_path()), a.transport)
    atexit.register(store.close)
    try:  # retention: old job directories go at startup and after every job (see jobs.prune)
        prune(_reg().defaults.job_retention_days)
    except OSError:
        pass
    if a.client:
        clients.apply(mcp, a.client)
        store.set_client(a.client)  # Epic 6.4: on the server row
        print(f"localagents: serving {a.client} (declared)", file=sys.stderr)
    elif a.transport == "stdio":
        def named(client: str, info: Any) -> None:
            store.set_client(client)
            print(f"localagents: serving {client} (initialize clientInfo {info!r})", file=sys.stderr)

        clients.adapt_at_handshake(mcp, named)
    mcp.run(transport=a.transport)
