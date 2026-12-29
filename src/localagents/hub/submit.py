"""The body of the ``submit`` act (Epic 7, story 7.7a).

What was ``server.start_job``'s decision side — the function lives in ``launch.py`` since
7.10a — moved behind the boundary: the five argument checks, the OpenCode policy refusal,
the router guards and the routing (or the named resolution), the admission facts, the record
with its queue entry and ticket, the first admission and the ``admit='now'`` lost-race drop,
and the levers and resolution kept on the live record the hub hands its task. Like every hub
module this may import the store side freely; the job side reaches it only through the hub
(the boundary test, 1).

A refusal is the exact dict ``JobRefused`` carried before this moved; ``launch.start_job``
re-raises the act's reply as one, so its callers (``run_agent``, calibration) see the same
exception and the same reply dicts. A start answers ``{"id", "admitted"}`` since 7.7c — the
session's settings are no longer the front's to carry: they are resolved here once (hub/grant.py)
onto the live record, and ``wait_turn`` hands the front the grant built on them. The resume
preamble arrived here in 7.7a step 3.

The rule from ``start_job``'s comments survives the move in one piece: nothing between the
job's record and its task may raise — a job without its task stays ``queued`` for good (review
of 1.7, finding 4). The relay port's record came here in 7.7c because it is a step of that
window that can fail: guarded here the same way it was guarded there — a line, never a lost
task. Everything that can raise runs before ``new_job``; everything after it is guarded here
(first admission, lost-race drop, the relay port's record)."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from .. import db
from .. import sampling as sampler
from ..clients import GUIDANCE
from ..jobs import JobStore
from ..registry import ModelUnavailable, Registry
from ..router import dispatch
from ..router import queue as router_queue
from ..router.decision import DecisionUnavailable
from . import grant, look
from .core import _database_error, foreign_or_unknown
from .settle import settle

# 7.7c: the relay port's record moved here with the act (from server.start_job). The port is the
# process's, not the job's, so the flag is the module's — same lifecycle as the global it
# replaced — and conftest resets it per test the way it reset the front's.
_shim_port_recorded = False


class _Refused(Exception):
    """A refusal inside the act, carrying the reply dict; ``submit`` catches it and answers
    the dict, and the front turns a dict without an ``id`` back into the ``JobRefused`` that
    ``start_job`` raised before this moved. (The hub cannot raise ``launch.JobRefused``: the
    dependency runs the other way.)"""

    def __init__(self, reply: dict[str, Any]) -> None:
        super().__init__(reply.get("message") or reply.get("error") or "job refused")
        self.reply = reply


def _bad(message: str) -> _Refused:
    return _Refused({"error": "bad_argument", "message": message})


def _d3_client() -> httpx.AsyncClient | None:
    """The d3 client's transport for a routed job; None lets route() open and close its own
    (a seam for tests, like hub/routing.py's _client — router/mcp.py's moved there in 7.10d)."""
    return None


async def _route(store: JobStore, reg: Registry, router_ep: Any,
                 priority: str, tolerance: float | None, avoided: str | None,
                 brief: dict[str, Any] | None) -> "dispatch.Routed":
    """§4 steps 1-4 for a job aimed at the router entry; every refusal is a ``_Refused``
    carrying the dict run_agent returns (no job exists yet).

    The brief arrives as data (story 7.7a): the front called ``resolve_brief`` — the pointer
    file is read with the job's directory, which is the front's, and the hub never touches the
    file system with a cwd. A ``{"error": ...}`` brief is the ``brief_unresolved`` refusal
    ``dispatch.route`` raised at this point before 7.10b moved the read to the front (route
    reads no file since, so it cannot raise it), and the ``text`` rides through as
    ``brief_text``; a routed request without either is refused (``bad_argument``), so
    ``dispatch.route`` never falls back to reading the pointer here.

    The d3 client's test seam is ``_d3_client`` in this module (it moved here with the
    routing: the hub never imports the front)."""
    if isinstance(brief, dict) and "error" in brief:
        raise _Refused(brief["error"])
    if not isinstance(brief, dict) or not isinstance(brief.get("text"), str):
        raise _bad("a routed job's request carries its brief: {'text': ...} or {'error': ...}")
    client = _d3_client()
    try:
        return await dispatch.route(reg, store.conn, router_ep, priority, tolerance,
                                    avoid_served_id=avoided, client=client,
                                    brief_text=brief["text"])
    except DecisionUnavailable as e:
        raise _Refused(e.to_dict()) from e
    except dispatch.NoRoute as e:
        raise _Refused(e.to_dict()) from e
    except (sqlite3.Error, db.SchemaError, json.JSONDecodeError) as e:
        raise _Refused(_database_error(e)) from e
    finally:
        if client is not None:
            await client.aclose()


async def submit(store: JobStore, reg_of: Callable[[], Registry],
                 shim_of: Callable[[], Any] | None, request: dict[str, Any],
                 look_of: Callable[[], Any] | None = None) -> dict[str, Any]:
    """The act's body, one level under ``Hub.submit`` (which wraps it in the data check): a
    refusal raised anywhere inside is the reply, so the act answers dicts and never raises
    what is a caller's ordinary answer. See ``Hub.submit`` for the request's and the reply's
    shape. ``look_of`` returns the hub's last look, as ``shim_of`` returns its relay; without one
    the gate sees no look (fail closed)."""
    try:
        return await _submit(store, reg_of, shim_of, request, look_of)
    except _Refused as e:
        return e.reply


async def _submit(store: JobStore, reg_of: Callable[[], Registry],
                  shim_of: Callable[[], Any] | None, request: dict[str, Any],
                  look_of: Callable[[], Any] | None = None) -> dict[str, Any]:
    """The moved ``start_job``, line for line: the order below is its order, so every refusal
    answers the same dict in the same order of refusals as today."""
    if shim_of is None:
        # the relay object is the process's and lives in server.py; a hub built without the
        # callable cannot start jobs (only the read acts make sense for one)
        raise RuntimeError("this Hub was given no shim_of; the relay lives in server.py")

    # One config load per act (7.7c): the resume's router-name rule and the decision below read
    # the same object. A load that raises is not remembered: the resume site still leaves
    # `named = None` there, and the decision site loads again and raises what it raises today,
    # at the same point in the order of refusals.
    loaded: list[Registry] = []

    def reg_once() -> Registry:
        if not loaded:
            loaded.append(reg_of())
        return loaded[0]

    task = request["task"]
    brief = request.get("brief")
    model = request.get("model")
    endpoint = request.get("endpoint")
    # cwd is the directory as the front resolved it (a label to here); the parameter's default
    # of before was the server's own directory, resolved the same way
    work = request.get("cwd") or str(Path(os.getcwd()).expanduser().resolve())
    isolation = request.get("isolation", "none")
    permission_mode = request.get("permission_mode")
    max_turns = request.get("max_turns")
    allowed_tools = request.get("allowed_tools")
    system_prompt_append = request.get("system_prompt_append")
    timeout_s = request.get("timeout_s")
    priority = request.get("priority", "normal")
    calibration = request.get("calibration", False)
    admit = request.get("admit", "queue")
    tolerance = request.get("tolerance")
    avoid_job = request.get("avoid_job")
    mcp_servers = request.get("mcp_servers")
    thinking = request.get("thinking")
    effort = request.get("effort")
    sampling = request.get("sampling")
    strict_mcp_config = request.get("strict_mcp_config")
    setting_sources = request.get("setting_sources")
    background_tasks = request.get("background_tasks")
    harness = request.get("harness")
    owner_session = request.get("owner_session")
    resume_job = request.get("resume_job")
    resume_run_cwd_missing = request.get("resume_run_cwd_missing", False)
    look_required = request.get("look_required", False)

    # --- the preamble of a resume (story 7.7a: run_agent's, in today's place and order) ---
    # Everything else about the earlier job comes from its own live record; the one thing the
    # act cannot do is look at a directory, so the front passes resume_run_cwd_missing (true
    # when the record's run_cwd is not a directory; whether that matters is decided below, from
    # the live record's worktree, and nowhere else) and this is where
    # today's cwd refusal sits. A record the front could not read leaves the flag false: the
    # store.get below answers unknown/foreign/database_error exactly as today's did.
    resume_session = None
    run_cwd = None
    worktree = None
    copy_ticket_from = None
    resumed_on: tuple[str, str] | None = None  # the endpoint and served id the session ran on
    if resume_job:
        try:
            prev = store.get(resume_job)
        except KeyError as e:
            raise _Refused(foreign_or_unknown(store, resume_job, e)) from e
        if not prev.settled:
            # settled, not done: a job still in run_job's finally may be removing the very tree
            # the resume would reuse (review of 1.7)
            raise _Refused({
                "error": "job_running",
                "message": f"job {prev.id} has not finished; wait_job for it, then resume",
            })
        if not prev.session_id:
            raise _Refused({"error": "bad_argument", "message": f"job {resume_job} has no session to resume"})
        resume_session = prev.session_id
        resumed_on = (prev.endpoint, prev.model)
        # the resumed session runs as its first run did unless the call says otherwise (None:
        # the earlier record predates 7.7c's resolving at submit and had no resolved value to
        # carry: the config's then). These three ride no column (spec design review, 2): the
        # live record is their one owner.
        if background_tasks is None:
            background_tasks = prev._background_tasks
        if effort is None:
            effort = (prev.levers or {}).get("effort")
        if sampling is None:
            sampling = prev._sampling_call
        # a session resumes in the harness that holds it (Epic 6.4): another harness has no
        # such session to resume
        if harness is not None and harness != prev.harness:
            raise _Refused({"error": "bad_argument",
                            "message": f"job {resume_job} ran in {prev.harness}; a resume runs in the same harness"})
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
            if resume_run_cwd_missing:
                raise _Refused({"error": "bad_argument",
                                "message": f"cwd of job {resume_job} no longer exists: {run_cwd}"})
        # design §4: the session's prefix cache lives on the row that ran it, so a router name
        # passed as model is ignored and the job resumes on that row, its ticket copied
        try:
            named = reg_once().endpoints.get(model) if model else None
        except Exception:  # noqa: BLE001 -- a config the decision below will read again and answer
            named = None
        if named is not None and named.is_router:
            model = None
            endpoint = None if endpoint == named.name else endpoint
        # Continue on the model that ran the session, not on whatever is the default now.
        if model is None:
            model, endpoint = prev.model, endpoint or prev.endpoint
            copy_ticket_from = prev.id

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

    reg = reg_once()
    defaults = reg.defaults  # the 6.8 review: the check and the job read one config, not two
    # Story 7.7c: the session's settings resolved once, here — after the argument checks, before
    # the job exists — for every harness, through the one resolver (hub/grant.py over
    # harnesses/policy.py). The result rides the live record and wait_turn hands it to the front
    # as the grant; run_job and the harnesses read nothing of the config. A mcp_servers argument
    # that is no mapping is refused here in words, where it used to fail the job inside its
    # session (dict() in the resolver would raise): the job is never recorded.
    if mcp_servers is not None and not isinstance(mcp_servers, dict):
        raise _bad("mcp_servers must be a mapping of server name to its configuration")
    session = grant.session_settings(
        defaults, background_tasks=background_tasks, timeout_s=timeout_s,
        resume_session=resume_session, permission_mode=permission_mode, max_turns=max_turns,
        allowed_tools=allowed_tools, system_prompt_append=system_prompt_append,
        mcp_servers=mcp_servers, thinking=thinking, effort=effort,
        strict_mcp_config=strict_mcp_config, setting_sources=setting_sources)
    if (harness or defaults.harness) == "opencode":
        # Epic 6.8: the job's policy in OpenCode's terms; a setting with no equivalent is refused
        # here, before the job exists, never dropped (harnesses/opencode_policy.py). Since 7.7c
        # the check reads the SAME resolved policy the job runs on (the data form of the session
        # settings above, policy.from_data). The refusing part is pure — checked in 7.7a:
        # translate(run_cwd=None) skips instruction_files, the one reader of the file system and
        # git (opencode_policy.py:129).
        from ..harnesses import opencode_policy, policy

        refused = opencode_policy.translate(policy.from_data(session["policy"])).refused
        if refused:
            # a refusal the config's defaults alone produce says so (the 6.8 review: an
            # untranslatable value in models.yaml refused every job with no hint it was the config)
            from_config = set(opencode_policy.translate(policy.resolve(
                defaults, background=session["policy"]["background"])).refused)
            raise _bad("the opencode harness cannot honour: " + "; ".join(
                r + (" (from the config's defaults in models.yaml)" if r in from_config else "") for r in refused))
    avoided = None
    if avoid_job is not None:
        try:
            avoided = dispatch.served_id_of(store.conn, avoid_job)
        except (sqlite3.Error, db.SchemaError) as e:
            raise _Refused(_database_error(e)) from e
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
            raise _Refused({"error": "model_unavailable",
                            "message": f"router entry '{named_router.name}' is not usable: "
                                       f"{named_router.invalid}. Fix models.yaml.",
                            "guidance": GUIDANCE})
        routed = await _route(store, reg, named_router, priority, tolerance,
                              avoided, brief)
        res = routed.resolution
        now = time.time()
    else:
        try:
            res = await reg.resolve(model=model, endpoint=endpoint)
        except ModelUnavailable as e:
            raise _Refused({**e.to_dict(), "guidance": GUIDANCE}) from e
        if res.endpoint.is_router:
            # resolve answers a router entry only when it was named, which the branch above
            # took: kept as the net, so a router entry never reaches the runner as an endpoint
            raise _Refused({"error": "not_routable",
                            "message": f"endpoint '{res.endpoint.name}' is a router; name it as "
                                       "model to route a job",
                            "guidance": GUIDANCE})
        if avoided is not None and res.served_model == avoided:
            raise _bad(f"model '{res.served_model}' is the one avoid_job {avoid_job} ran on; name "
                       "another model, or route with model='auto'")

        # R2: a `run_agent` call must have looked at the fleet shortly before naming a model.
        # The gate sits before the record (and before starting the relay): a refusal writes
        # nothing — no job row, no queue entry, no ticket.
        now = time.time()
        # a resume is exempt exactly when it runs where its session ran: nothing was chosen.
        # Asked of the resolution, not of the arguments: a router's name keeps the row (the
        # preamble above), and an `endpoint` alone can move the session to another one
        resume_in_place = resumed_on == (res.endpoint.name, res.served_model)
        gate_on = (look_required and not calibration and not resume_in_place
                   and defaults.require_look and os.environ.get("LOCALAGENTS_REQUIRE_LOOK") != "0")
        if gate_on:
            try:
                current = look_of() if look_of is not None else None
            except Exception:  # noqa: BLE001 -- a look that cannot be checked is no look
                current = None
            if not look.covers(current, res.endpoint.name, res.served_model, now):
                raise _Refused({
                    "error": "look_first",
                    "message": "call list_models first (brief=true is the short form) and choose from "
                               "what it shows: run_agent starts a job only on a model this server "
                               f"listed in the last {look.LOOK_VALID_S // 60} minutes",
                    "guidance": GUIDANCE,
                })

    # the admission facts, read before the record (probes outside any transaction, §7)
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
                raise _Refused(dispatch.would_queue(q.queued_ahead + 1, q.expected_wait_s,
                                                    dispatch.alternatives(routed.decision), routed.ticket))
            if routed is None:
                admits, position, wait = dispatch.named_wait(store.conn, facts, priority, now)
                if not admits:
                    raise _Refused(dispatch.would_queue(position, wait, [], copied))
    except (sqlite3.Error, db.SchemaError, json.JSONDecodeError) as e:
        raise _Refused(_database_error(e)) from e

    # the sampler settings: the config's defaults for the row the job lands on, then the call's
    resolved = sampler.resolve(reg.sampling, res.endpoint.name, res.served_model, sampling)

    # Everything that can raise runs before new() or cannot raise after it: a job that exists
    # without its task stays `queued` for good (review of 1.7, finding 4). The shim serves every
    # job and does not depend on this one, so it starts first.
    await shim_of().start()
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
        raise _Refused({"error": "database_error", "message": f"the job could not be recorded: {e}"}) from e
    job._route = routed
    job._resolution = res
    job._registry = reg
    # story 7.7c: the session's resolved settings (the grant's submit-time part) and the
    # resolved background ride the live record from here — where run_job set the latter as its
    # first act until this story. A resume of this job inherits the mode its caller asked for
    # even if it never reaches a session.
    job._session = session
    job._background_tasks = session["policy"]["background"]
    # 7.10b: the brief's text rides with the job. The front resolved the pointer at submit and
    # sends it with every request; a routed job's text was checked in _route (an unreadable
    # pointer refused there, a missing one a bad argument), a named job's is not checked at all,
    # as today: the text it carries is what the gates judge, and a brief that is absent,
    # malformed or an error leaves the task — the fallback the gates' read of the file ended
    # in. A resume is a new submit and gets its own.
    text = brief.get("text") if isinstance(brief, dict) else None
    job._brief = text if isinstance(text, str) else task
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
            settle(job, transcript=False)
            reply = dispatch.would_queue(1, job._queue_estimate,
                                         dispatch.alternatives(routed.decision) if routed else [],
                                         routed.ticket if routed else copied)
            reply["message"] += (f"; another admission took the slot between the check and the claim"
                                 f" (job {job.id} is dropped)")
            raise _Refused(reply)
    # router 9d: the levers the caller set, for the shim to write into the relayed body
    levers = {k: v for k, v in (("thinking", thinking), ("effort", effort), ("sampling", resolved or None))
              if v is not None}
    if levers:
        job.levers = levers
    job._sampling_call = sampling
    # the relay's port, once per process (7.7c: moved from server.start_job with the same guard
    # and the same line on failure — the port is the process's, not the job's). It lands here,
    # after the job exists and after the lost-race drop: a refused call records no port, exactly
    # as a refused reply used to reach start_job's JobRefused before its port block. The flag is
    # set only on success: a dropped write is retried by the next job.
    global _shim_port_recorded
    relay = shim_of()
    if not _shim_port_recorded and relay.port:
        # the write may fail (a locked database) and so may the line about it (a full disk, a
        # read-only state directory — _log_safe falls back to stderr): neither may orphan the
        # job, which is why this whole step sits inside the act, before its reply (DeepSeek
        # review of 6005f94).
        try:
            store.describe_server(shim_port=relay.port)  # once: the port is the process's, not the job's
            _shim_port_recorded = True  # only on success: a dropped write is retried by the next job
        except Exception as e:  # noqa: BLE001
            job._log_safe(f"[db-error] shim_port: {type(e).__name__}: {e}")
    return {"id": job.id, "admitted": admitted}
