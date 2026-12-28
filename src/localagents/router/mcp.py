"""The router's command-and-control MCP surface (docs/superpowers/specs/2026-11-02-router-design.md
§11), served by ``localagents router`` as a second, small MCP server: ``definitions`` (get, set,
dry run), ``preflight`` (what dispatch would decide now, router 12), ``calibrate``,
``scorecard``, ``verdict``, ``explain`` (a job's ticket) and ``queue`` (the queues per endpoint,
and the hand ``drop``). Nothing on this surface dispatches work.

The router entry is the config's first ``backend: router`` endpoint; its ``decision_*`` fields are
the d3 client's arguments. Every failure is a dict, never a raised exception: the caller is a
model reading the answer, not a stack trace.

Story 7.10d (design review 19): six of the tools keep their argument checks, their reads of the
caller's files and their replies' wording, and call acts of the process's hub
(``boot.local()``); the bodies moved to ``hub/routing.py`` as they were. ``calibrate`` followed
in story 7.10e build 2. Its pre-check, its start-up and its run go through the hub's acts and
the calibration runner, and this module's own database connection went with them."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

# the pointer read's canonical home (7.10a): decision re-exports both names for the
# router-side importers that still name them there
from localagents.brief import BriefUnresolved, resolve_brief
from localagents.hub import boot
# the definitions document's shape check lives in shared.py since story 7.10e build 2: the
# definitions tool keeps its argument check job side, and shared is the both-sides home
from localagents.shared import validate

INSTRUCTIONS = (
    "Command and control for the localagents router: read and edit the dimension definitions "
    "(every edit through a dry run over briefs), preflight a brief to see what dispatch would "
    "decide right now (the scores, every row's shortfall or filter, the chosen endpoint and "
    "served id), start and resume a calibration run (calibrate), read the scorecard "
    "(scorecard), record your verdict on a finished job (verdict), read a routed job's ticket "
    "(explain), and read or hand-drop the queues (queue). Nothing on this surface dispatches "
    "work; jobs run through the localagents server."
)

# §4's priorities (select.PRIORITIES is the same tuple)
PRIORITIES = ("urgent", "normal", "background")

mcp = MCPServer("localagents-router", instructions=INSTRUCTIONS)


@mcp.tool()
async def definitions(
    action: str = "get",
    document: dict | None = None,
    dry_run: bool = False,
    briefs: list[str] | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    """Read or write the router's dimension definitions (the questions d3 asks of every brief).

    `get` (default): the current version and document. `set`: validate `document` and append it
    as the next version. `set` with `dry_run`: score `briefs` (paths, relative to `cwd` or this
    server's cwd) under both the saved and the proposed document without saving anything, and
    report the dimensions whose value or determined-ness moved plus the undetermined rate of
    each document. Every definitions edit should pass a dry run first (the calibration set
    spec's §6: an axis that never clears its bar is treated as always undetermined, and this is
    the live-briefs view of exactly that).
    """
    if action not in ("get", "set"):
        return {"error": "bad_argument", "message": "action must be 'get' or 'set'"}
    hub = boot.local()
    if action == "get":
        return await hub.definitions_get()
    try:
        validate(document)
    except ValueError as e:
        # validate's own complaints about the document the caller passed in
        return {"error": "invalid_document", "message": str(e)}
    if not dry_run:
        return await hub.definitions_save(document)
    if not briefs:
        return {"error": "no_briefs", "message": "a dry run scores briefs; pass briefs=[paths]"}
    # the caller's files FIRST (7.10d, spec "Deliberate changes" item 5): every brief is read
    # and pointer-resolved here — relative to `cwd` or this server's cwd — and the act gets the
    # texts; the config and store checks follow inside it
    base = Path(cwd).expanduser() if cwd else Path(os.getcwd())
    texts: list[list[str]] = []  # one [name, text] per entry of the caller's list, repeats kept
    for b in briefs:
        p = Path(b).expanduser()
        if not p.is_absolute():
            p = base / p
        try:
            raw = p.read_text()
        except OSError as e:
            return {
                "error": "brief_unresolved",
                "message": f"the brief at {p} cannot be read ({e.strerror or type(e).__name__})",
                "path": str(p),
            }
        try:
            # a brief file may itself hold a pointer brief; dispatch follows it (§4 step 1)
            texts.append([b, resolve_brief(raw, str(base))])
        except BriefUnresolved as e:
            return e.to_dict()
    return await hub.dry_run(document, texts)


@mcp.tool()
async def preflight(
    task: str,
    priority: str = "normal",
    cwd: str | None = None,
    avoid_job: str | None = None,
) -> dict[str, Any]:
    """What dispatch would decide for a brief right now; no job is created.

    The scores (`scores` per determined dimension, `confidences`, `undetermined` axes, neutral
    to routing, the `truncated` mark, `defs_version`), the `priority` echoed (urgent | normal |
    background), the `decision` (every row in `considered` with its shortfall or the filter
    that removed it, the chosen row, a divert, the row it would queue for with the position and
    expected wait, the one-line reason, or the refusal `reason`), and `chosen` {endpoint,
    served_id} or None, so a brief can be sized to the model. `avoid_job` filters the model
    that job ran on, as run_agent does. A pointer brief ("cat <path> and follow it") is read
    first, against `cwd` or this server's cwd.
    """
    if priority not in PRIORITIES:
        return {"error": "bad_argument",
                "message": f"priority must be one of {', '.join(PRIORITIES)}"}
    # the caller's file FIRST (7.10d, spec "Deliberate changes" item 5): a pointer brief is
    # read against `cwd` or this server's cwd before the hub is asked anything
    base = str(Path(cwd).expanduser() if cwd else Path(os.getcwd()))
    try:
        text = resolve_brief(task, base)
    except BriefUnresolved as e:
        return e.to_dict()
    return await boot.local().preflight({"text": text, "priority": priority,
                                         "avoid_job": avoid_job})


# Calibration runs started in the background by this server process. The set keeps the tasks
# referenced (Python may garbage-collect an unreferenced task mid-flight); a task that ends
# discards itself. A run outlives the tool call that started it and drives on to its own end.
_RUN_TASKS: set[asyncio.Task] = set()


@mcp.tool()
async def calibrate(
    endpoint: str,
    tier: str = "core",
    reset: bool = False,
    estimate_only: bool = False,
    keep_going: bool = False,
) -> dict[str, Any]:
    """Run a tier of the calibration set against an endpoint, the same runner as the CLI.

    A run is far longer than a tool call should block: the call starts it as a background
    task of this server and answers at once with the run id and the estimate line. Progress
    reads back through the scorecard tool's `latest_run`. A second call while a run of that
    endpoint is live answers ``run_in_progress`` with the open run's id (the runner's lock
    file is the cross-process backstop). `estimate_only` stays synchronous: it stops after
    the estimate and writes no run. A router entry or an unknown endpoint answers its refusal
    dict. The report lines go to the server's stderr: a background run's caller is long gone,
    and stdout carries this server's protocol.
    """
    from localagents import launch
    from localagents.hub import boot
    from localagents.router import calibrate as calibrate_mod

    lines: list[str] = []

    def report(line: str) -> None:
        lines.append(line)
        print(line, file=sys.stderr, flush=True)

    hub = boot.local()
    try:
        if not estimate_only:
            # the "already running" pre-check (story 7.10e build 2): the act's SQL -- which
            # writes nothing, as today's pre-check wrote nothing -- plus the job-side lock
            # half. A stale lock (the holder crashed) is not an open run: a fresh call will
            # resume that run and take the lock over, which is what a crashed run's resume is
            running = await hub.calibration_running(endpoint)
            open_run = running["run_id"]
            if open_run is not None and calibrate_mod.lock_held(open_run):
                return {"error": "run_in_progress", "run_id": open_run}
        # the front's start (intended difference 1 names the consequence): the session row
        # opens through the hub -- which fills the config path itself and, on the first open,
        # sweeps the jobs a crashed server left -- then the sampler beat. No shim start:
        # submit starts the relay at the first job (intended difference 2)
        hub.open_session({"transport": "calibrate"})
        launch.keep_alive()

        if estimate_only:
            # it stops after the estimate and opens no run: nothing to wait for in the background
            result = await calibrate_mod.run(endpoint, tier=tier,
                                             reset=reset, estimate_only=True,
                                             keep_going=keep_going, report=report)
        else:
            opened: asyncio.Future = asyncio.get_running_loop().create_future()

            def on_open(run_id: str) -> None:
                if not opened.done():
                    opened.set_result(("opened", run_id))

            async def drive() -> None:
                try:
                    result = await calibrate_mod.run(endpoint,
                                                     tier=tier, reset=reset,
                                                     estimate_only=estimate_only,
                                                     keep_going=keep_going, report=report,
                                                     on_open=on_open)
                except Exception as e:  # the tool answers a dict, never a stack trace
                    if not opened.done():
                        opened.set_result(("failed", f"{type(e).__name__}: {e}"))
                    return
                if not opened.done():
                    # a refusal or the estimate stop: nothing opened, the answer is the return
                    opened.set_result(("returned", result))

            task = asyncio.create_task(drive())
            _RUN_TASKS.add(task)
            task.add_done_callback(_RUN_TASKS.discard)
            kind, value = await opened
            if kind == "opened":
                return {"run_id": value, "status": "started",
                        "estimate": next((ln for ln in lines if ln.startswith("estimate:")),
                                         None)}
            if kind == "failed":
                return {"error": "calibrate_failed", "message": value}
            result = value
    except Exception as e:  # the tool answers a dict, never a stack trace
        return {"error": "calibrate_failed", "message": f"{type(e).__name__}: {e}"}
    # run's settled return (story 7.10e build 2): ``outcome`` is today's string -- the run id,
    # a refusal's name or ``estimate`` -- with the final status, the refused run's id and the
    # config failure's message riding beside it when they exist. The replies below are the
    # tool's dicts of today: the pre-check's and the start-up's refusals, the run refusals'
    # ``lines``, the estimate's and the finished run's
    outcome = result["outcome"]
    if outcome == "run_in_progress":  # the runner's cross-process lock answered, not our pre-check
        return {"error": "run_in_progress", "run_id": result["run_id"]}
    if outcome == "config_error":
        return {"error": "config_error", "message": result["message"]}
    if outcome == "unknown_endpoint":
        return {"error": "unknown_endpoint", "message": f"unknown endpoint {endpoint!r}"}
    if outcome == "not_calibratable":
        return {"error": "not_calibratable",
                "message": f"endpoint {endpoint!r} is a router; a router entry is not calibratable"}
    if outcome in ("model_unavailable", "endpoint_busy", "no_probes"):
        return {"error": outcome, "lines": lines}
    if outcome == "estimate":
        return {"run_id": None, "status": "estimate", "lines": lines}
    return {"run_id": outcome, "status": result["status"], "lines": lines}


@mcp.tool()
async def scorecard(
    endpoint: str | None = None,
    history: bool = False,
    recompute: bool = False,
) -> dict[str, Any]:
    """The scorecard's live rows: identity, set version, speed factor, core completeness, the
    two notices, the row's facts, its latest calibration run (id, tier, status, planned and
    the pass/fail/skipped/unreliable tally — a background run's progress reads here) and every
    cell of its latest pass.

    `endpoint` narrows the rows to that name; `history` adds every pass's cells, so a swap
    reads as a before and after; `recompute` runs a pass over the installed set's labels
    first, which is what the operator uses to replay the log after a constants change.
    """
    from localagents.router import calibrate as calibrate_mod

    # the probe set is the caller's file: it stays with the tool, and the two facts the act
    # needs from it ride in the request (7.10d)
    try:
        installed_set = calibrate_mod.load_set()
    except Exception as e:  # a malformed manifest is operator input; answer, never raise
        return {"error": "probe_set_error", "message": f"{type(e).__name__}: {e}"}
    return await boot.local().scorecard_view({
        "endpoint": endpoint, "recompute": recompute, "history": history,
        "installed": installed_set.version,
        "labels": installed_set.labels() if recompute else None,
    })


@mcp.tool()
async def verdict(
    job_id: str,
    accepted: bool,
    dimensions: dict | None = None,
    correction: dict | None = None,
) -> dict[str, Any]:
    """Record your verdict on a finished job: evidence for the scorecard's next pass, never a
    cell (a pass is run by `scorecard` with `recompute`).

    `accepted` is the job-level verdict. `dimensions` optionally asserts it per axis
    (software_dev, tool_use, computer_use, complexity, judgement): 1 accepted, -1 rejected,
    0 as the job-level verdict; an axis the ticket left undetermined adds no observation and is
    listed in `no_observation`. `correction` optionally gives the brief's true scores
    ({dimension: band or option}) when d3 mis-scored it; it is logged with the ticket's
    definitions version. One verdict per job: a second replaces the first. A job run on a
    named model has no ticket: its brief is scored by d3 now so its demand bands exist. Answers
    `recorded` with the row's notices, or a refusal dict that wrote nothing.
    """
    from localagents.router import calibrate as calibrate_mod

    try:
        set_version = calibrate_mod.load_set().version
    except Exception:  # noqa: BLE001 -- a malformed manifest only silences the set-upgrade notice
        set_version = None
    hub = boot.local()
    # 7.10d: the pointer read is the caller's. job_brief answers whether the job has a ticket,
    # and the tool reads the brief when the job has none OR the verdict carries a correction —
    # the two branches that resolved it in apply_verdict before the move — and sends the text
    # or the refusal as data; the act reads no file.
    jb = await hub.job_brief(job_id)
    if "error" in jb:
        return jb  # unknown_job: the dict this tool answered for one before the move
    brief = None
    if not jb["ticketed"] or correction is not None:
        try:
            brief = {"text": resolve_brief(jb["task"] or "", jb["cwd"] or os.getcwd())}
        except BriefUnresolved as e:
            brief = {"error": e.to_dict()}
    return await hub.verdict({"job_id": job_id, "accepted": accepted,
                              "dimensions": dimensions, "correction": correction,
                              "brief": brief, "set_version": set_version})


@mcp.tool()
async def explain(job_id: str) -> dict[str, Any]:
    """A job's routing ticket (design §4): the dimension scores with confidences and the
    undetermined axes, every row with its shortfall or the filter that removed it, the chosen
    row, the priority, a divert and when, the wait expected at enqueue, the pass whose cells
    were used, the admission, and the truncated/resumed/stalled/row_down marks; with the
    record's real endpoint, model and `routed_by`. A job named directly has no ticket (until a
    verdict scores it) and answers `no_ticket`."""
    return await boot.local().explain(job_id)


@mcp.tool()
async def queue(endpoint: str | None = None, drop: str | None = None) -> dict[str, Any]:
    """The queues (design §7, §11): per real endpoint (or the one named), the sessions
    (capacity, ours running, foreign), the pool, our running sessions, the queued entries in
    order with positions and expected waits, and the live probe. `drop` (a job id) removes a
    stale or stuck entry by hand instead: a still-queued job becomes `dropped` ("dropped by the
    queue tool"); a running session keeps its status and stops being counted."""
    hub = boot.local()
    if drop is not None:  # the drop-first order of before the move: a drop never reads the config
        return await hub.drop(drop)
    return await hub.queue_view({"endpoint": endpoint})


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(
        prog="localagents router",
        description="the router's command-and-control MCP server (definitions, preflight, "
                    "calibrate, scorecard, verdict, explain, queue); nothing here dispatches work",
    )
    ap.add_argument("--config", help="path to models.yaml (or set LOCALAGENTS_CONFIG)")
    ap.add_argument("--transport", default="stdio", choices=["stdio"],
                    help="stdio (the only transport this build serves)")
    a = ap.parse_args(argv)
    if a.config:
        os.environ["LOCALAGENTS_CONFIG"] = str(Path(a.config).expanduser().resolve())
    mcp.run(transport=a.transport)
