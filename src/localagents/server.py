"""The MCP server exposing local-model agent delegation to a coordinator (Claude Code or OpenCode)."""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

from . import clients, harnesses
from .clients import GUIDANCE  # the text's home is clients/ (story 7.7a); the refusals carry it
from . import sampling as sampler
from .paths import state_dir
# since 7.10a the brief's pointer read and the job's task live in launch.py, the one job-side
# launch module (design review 19): this front keeps the tools and calls it
from . import launch
# R3: the verdict's front steps, shared with the router server's verdict tool (verdicts.py)
from . import verdicts
from .hub import boot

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
    beginning, not from the first job. launch.start_job still calls launch.keep_alive() as a
    belt for paths that bypass this (the loop is launch.py's since 7.10a)."""
    launch.keep_alive()
    yield {}


mcp = MCPServer("localagents", instructions=INSTRUCTIONS, lifespan=_mcp_lifespan)
# the store, the relay, the config loader and the hub are built by hub/boot.py (story 7.10a,
# design review 19 "Who builds the hub"), where the hub-side processes reach them too. This is
# the ONE name left here on purpose: every tool below calls ``hub.<act>``.
hub = boot.local()


# ---------------------------------------------------------------- models


@mcp.tool()
async def list_models(brief: bool = False) -> dict[str, Any]:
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
    Every real endpoint that is up also carries `record`, each served id's finished-job record over
    30 days with `jobs`, `succeeded`, `timeout`, `failed`, `lost`, `cancelled`, `dropped`,
    `empty`, `compacted`, `median_minutes`, `last_days`, `accepted` and `rejected` (zero counts
    and a missing median are omitted, and a served id with no jobs reads `jobs`: 0).
    Beside it, `calibration` gives each served id's `state` (`none`, `calibrated`,
    `needs_recalibration` or `calibrating`) and `at`, when its last completed core run finished.
    A `router` entry serves only its own name: it carries `router: True` and the fleet's
    `context_range` — the smallest and largest real windows probed right now — instead of a
    window of its own, plus `calibrated_rows` (endpoint x served id with a complete core
    calibration), `notices` (per scorecard row) and `pools` (name: cap, members, used).
    `facts_error` names a database failure that left the queue facts out.
    `brief=True` returns the short form (`models`, `down`, `valid_s`, and `facts_error` when set)
    with one entry per served id and its window, free slots, queue count, recent record and
    calibration.
    Repeat this short form shortly before `run_agent`: it is the cheap look that lets it name a model.
    """
    # the listing is the hub's act (story 7.6); this front adds only its own two keys, in
    # today's order: server_cwd is this process's directory and GUIDANCE this server's text
    if brief:
        return await hub.fleet_brief()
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


# ---------------------------------------------------------------- agents
#
# start_job, its task, the table of the job tasks, the acts object, JobRefused and the beat loop
# moved to launch.py in story 7.10a (spec design review 19, "Launching a job is one job-side
# module"): the calibration runner and the smoke launch jobs too, and reached them through this
# MCP front. This module keeps the tools and calls ``launch.start_job``.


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
        # 7.10a: launch.start_job answers the id, not the live record (Hub.live is gone)
        job_id = await launch.start_job(
            task, model=model, endpoint=endpoint, cwd=work, isolation=isolation,
            permission_mode=permission_mode, max_turns=max_turns,
            allowed_tools=allowed_tools, system_prompt_append=system_prompt_append,
            timeout_s=timeout_s, priority=priority, admit=admit, tolerance=tolerance,
            avoid_job=avoid_job, background_tasks=background_tasks,
            effort=effort, sampling=sampling, harness=harness, owner_session=clients.owner_session(ctx),
            resume_job=resume_job, resume_run_cwd_missing=resume_run_cwd_missing,
            look_required=True,
        )
    except launch.JobRefused as e:
        return e.reply
    if wait_s > 0:
        # wait_s from the admission (design §7 "Accepted"): the queue phase first, unbounded.
        # The one-job wait's record is this tool's reply, built once (review of 7.4b)
        return await _wait_one(job_id, wait_s, ctx)
    # the final record's derive reads are reads too: their failure is the database's problem,
    # not the caller's traceback (story 1.9a row 1) — hub.job_record answers that case with the
    # same database_error dict here as the site's old own guard did
    return await hub.job_record(job_id)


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
async def verdict(job_id: str, accepted: bool) -> dict[str, Any]:
    """Record your verdict on a finished job: accepted or rejected.

    One verdict per job: a second replaces the first. It is counted in `list_models`' `record`
    for the served model (`accepted` / `rejected`), and it feeds the scorecard when the job's
    brief could be scored — `scored` in the reply says which, and `unscored` names why not (no
    router entry to score with, an unreadable brief, or d3 not answering). An unscored verdict
    is recorded all the same. The router server's `verdict` takes per-axis marks and
    corrections beside these two arguments.
    """
    # the front steps are the router server's verdict tool's too (R3): one shared function
    return await verdicts.record_verdict(hub, job_id, accepted)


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
    # No suspension between the answer and the cancel: a session that is running now is
    # stopped now, and a done job's task is left alone (the act's `session` is false for it
    # — its finally is finishing a session nobody asked to stop twice). launch.cancel is the
    # pair's one owner.
    reply = await launch.cancel(job_id)
    if "session" not in reply:
        return reply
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


def _startup_writes(transport: str) -> dict[str, Any]:
    """The session opens here (story 7.5): the hub's ``open_session`` fills the row the status
    line hangs its jobs on (transport; the config path too, which the hub reads from the
    registry itself since 7.10a) and, on this first call, sweeps the jobs a crashed server
    left behind (spec's lost rule — the only status write to another server's jobs), each
    write guarded independently exactly as this function always guarded them — a locked or
    broken database costs the write that failed, never the server (story 1.7 item 4,
    finding 11). Returns the act's ``{"session_id": ...}`` for main's atexit.
    Factor of main(), so a test can drive it without mcp.run(); the hub reaches the store
    through ``store_of`` (``boot.store``), so a test that needs its own store binds it as
    ``boot.store`` first (the store parameter went with story 7.11: the body never read it)."""
    session = hub.open_session({"transport": transport})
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
        choices=["serve", "statusline", "list", "check", "smoke", "prune", "seed", "monitor", "d3", "router", "calibrate"],
        help="serve (default): run the MCP server; statusline: running local jobs for a status bar; "
             "list: which endpoints are up and what they serve; "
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
    # server's jobs), and marks the row stopped at exit through the hub's close act. Retention
    # needs no startup call of its own since 7.10a: the hub tick prunes on its first sweep
    # (hub/tick.py, _prune_if_due), which the beat loop starts as soon as this serves.
    _startup_writes(a.transport)
    atexit.register(_close_session)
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
