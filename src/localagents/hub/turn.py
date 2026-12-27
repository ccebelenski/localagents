"""The bodies of the three turn acts (Epic 7, story 7.7b, spec point 15).

The turn is the queue handover and nothing else: ``wait_turn`` answers ``granted`` (the
session is the front's to run) or ``ended`` (the job left without one), ``cancel`` marks
the cancel as asked and drops a queued job there and then, ``turn_over`` is the front's
done callback for every job: it wakes the queue and nets a task that is gone while its job
is still ``queued`` and not settled. ``dispatch.admit_or_wait`` stays the loop's one owner
(this module only calls it); ``hub.settle.settle`` is the one writer of ``ended`` (reached
through ``end_queued``, ``_settle_from_row`` and the two ``transcript=False`` paths)."""

from __future__ import annotations

import asyncio
import sys
from typing import Any, Callable

from ..jobs import JobStore
from ..router import dispatch
from . import grant, observe
from .core import foreign_or_unknown


async def wait_turn(store: JobStore, job_id: str, shim_of: Callable[[], Any] | None) -> dict[str, Any]:
    """``Hub.wait_turn``: the front's turn at the queue. ``{"turn": "granted", "grant": ...}``
    (the session's settings as plain data — hub/grant.py, spec design review 1) or
    ``{"turn": "ended"}`` (the front treats any answer but ``granted`` as "no session"), or
    today's unknown/foreign refusals.

    For a job ``submit`` admitted (``_admitted`` set — there is no second flag) the answer
    is ``granted`` with no suspension — building the grant is a plain sync read of the live
    record and the relay's URL f-string, so it stays one. Otherwise the call is today's
    ``admit_or_wait`` loop, with the turn marked ``waiting`` around it; the grant is built from
    the resolution the wake admitted (``job._resolution``, set just before), so a diverted job
    gets the grant of the admission its session runs on. On both granted paths the grant is
    built BEFORE ``_turn = "granted"`` is written: building must not be able to leave a job
    granted with no answer. Both install the job's request observer where they build (story
    7.8a, hub/observe.py): a granted turn is a session that will make requests. A call for a job whose turn is not ``pending`` is refused and
    changes nothing (a job dropped between ``submit`` and this call is that case: the settle
    wrote ``ended``). A cancelled call ends the turn inside ``admit_or_wait`` as before it did;
    an error out of the loop outside the wake the loop already retries drops the job with the
    error's words, where the task would have ended and left the job ``queued``.

    ``shim_of`` is the relay callable ``submit`` takes: the relay URL is the relay's f-string,
    ``base_url_for(job_id)``, and the relay is started by the time any job can reach a turn."""
    if shim_of is None:
        raise RuntimeError("this Hub was given no shim_of; the relay lives in server.py")
    try:
        job = store.get(job_id)
    except KeyError as e:
        return foreign_or_unknown(store, job_id, e)
    if job._turn != "pending":
        return {"error": "bad_argument",
                "message": f"job {job_id} has no turn to wait for (its turn is {job._turn})"}
    if job._admitted.is_set():
        g = grant.build(job, shim_of().base_url_for(job_id))
        observe.install(job)  # the job's request observer goes on the record with the grant (7.8a)
        job._turn = "granted"
        return {"turn": "granted", "grant": g}
    job._turn = "waiting"
    job._turn_call = asyncio.current_task()  # cancel's handle on this call, while it waits
    try:
        res = await dispatch.admit_or_wait(store, store.conn, job, job._registry)
    except Exception as e:  # noqa: BLE001 -- CancelledError is BaseException and is already
        # answered inside admit_or_wait (it returns None); anything else is the drop's words
        dispatch.end_queued(store.conn, job, f"{type(e).__name__}: {e}")
        return {"turn": "ended"}
    finally:
        job._turn_call = None
    if res is None or job.settled:
        # settled while a wake was in flight (turn_over's net on a call still alive, or a
        # cancel whose stop of this call was swallowed): the settle's ``ended`` stands,
        # whatever that wake went on to answer. ``_wake`` checks the same after its own
        # suspensions; this is the last word before a session.
        return {"turn": "ended"}
    job._resolution = res
    g = grant.build(job, shim_of().base_url_for(job_id))
    observe.install(job)  # the job's request observer goes on the record with the grant (7.8a)
    job._turn = "granted"
    return {"turn": "granted", "grant": g}


async def cancel(store: JobStore, job_id: str) -> dict[str, Any]:
    """``Hub.cancel``: ``{"session": <bool>}`` or today's unknown/foreign refusals. The body
    contains no suspension: the front goes from the answer straight to its own task.

    It marks the cancel as asked (fix wave 3, N1: this cancel is the operator's). A job
    still ``queued`` and not settled is dropped there and then, through the one settle —
    both of ``cancel_job``'s drops today (the pre-cancel drop and the one after the task's
    cancel landed) collapse into it: the front no longer cancels the task of a job that has
    no session, so the drop cannot be left to the task at all, and the queue is woken here
    for what the task's ``finally`` used to wake. ``session`` is true only for a job whose
    status is ``running``: ``run_job`` sets ``running`` before its first suspension, so
    ``queued`` means no line of it ran and ``running`` means a session the front can stop;
    a done job in its teardown answers false and its task is left alone."""
    try:
        job = store.get(job_id)
    except KeyError as e:
        return foreign_or_unknown(store, job_id, e)
    if not job.done:
        job._cancel_requested = True
        if job.status == "queued" and not job.settled:
            # router 12: a job waiting in our queue leaves it without a session, here and now
            # (design §7 "Accepted"); a task cancelled before its first step never runs a
            # line of its loop, so the drop was never the task's to make
            dispatch.end_queued(store.conn, job, dispatch.CANCELLED_WHILE_QUEUED)
            # stop the wait_turn call still inside admit_or_wait where it stands: a wake
            # suspended in a probe would otherwise run on and could admit or divert the job
            # just dropped (cancel_job's task cancel did this before 7.7b; in one process the
            # waiting call IS the front's task, in step 2 it is the hub's own). Then wake the
            # others, which that task's finally used to do.
            if job._turn_call is not None:
                job._turn_call.cancel()
            dispatch.notify()
    return {"session": job.status == "running"}


def turn_over(store: JobStore, job_id: str) -> None:
    """``Hub.turn_over``: the front's done callback for every job's task. It wakes the queue
    (today's ``dispatch.notify()`` in the task's ``finally``) and nets a task that is gone
    while its job is still ``queued`` and not settled, whatever the turn says: the job ends
    as a cancelled ``wait_turn`` would (``cancelled while queued`` in the row when a cancel
    was asked, the in-memory ``server exited while queued`` otherwise, the row left for the
    stale-owner rule). A callback and not a ``finally``, because a task cancelled before its
    first step runs no line of its coroutine; such a task now settles its job in memory
    where it used to leave it ``queued`` with a dead task, and the queue wakes for it where
    nothing did.

    Never raises: asyncio swallows a done callback's exception, so a raise here would be
    silent — the line is said on stderr instead."""
    try:
        dispatch.notify()
        try:
            job = store.get(job_id)
        except KeyError:
            return  # a job of a store this hub no longer holds: nothing to net
        if job.status == "queued" and not job.settled:
            if job._cancel_requested:
                dispatch.end_queued(store.conn, job, dispatch.CANCELLED_WHILE_QUEUED)
            else:
                dispatch.end_server_exited(job)
    except Exception as e:  # noqa: BLE001 -- never at the caller, never in silence
        print(f"localagents: turn_over {job_id}: {type(e).__name__}: {e}", file=sys.stderr)
