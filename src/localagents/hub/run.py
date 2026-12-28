"""The bodies of the three ending acts (Epic 7, story 7.9b, spec "Settled by the design
review", 18): ``begin``, ``finish`` and ``close`` — what ``run_job`` did on the live record
itself before this story, now performed by the hub on the runner's behalf.

Three bodies (``begin(job)``, ``finish(job, diff)``, ``close(job, ending)``, the ``Job``
methods and the hub's own reads restating none of them) and three ``(store, job_id, ...)``
wrappers the ``Hub`` acts call. The bodies are also what a caller that *is* the hub composes
its acts from directly (``monitor/smoke.py``, ``tests/sessions.py``).

The rule these three keep (spec, "THE ENDING NEVER STRANDS A JOB"): ``begin`` raises what
``fetch_metrics`` raises (the runner's ``try`` turns it into a failed job, as before the
move); ``finish`` and ``close`` never raise — their failures are transcript lines — and
``close`` sets the done event even when the transcript row or the row write fails, so the
job's waits and the terminal row arrive whatever went wrong.
"""

from __future__ import annotations

import copy
import json
import time
from typing import TYPE_CHECKING, Any

from ..registry import backend_kind, fetch_metrics, metrics_delta
from ..router import feedback
from . import report, settle

if TYPE_CHECKING:
    from ..jobs import Job, JobStore


async def begin(job: "Job") -> dict[str, Any]:
    """The job's session starts: exactly what ``run_job``'s first lines did before this moved,
    in their order — status ``running``, ``started_at``, the row write — and then the
    endpoint's counters as they stand, kept on the live record for ``finish``'s delta.

    Answers ``{"started_at": ...}``, which the runner's timeout and cancel wording reads.
    Nothing suspends between ``wait_turn``'s answer and this function's first line, as nothing
    did before the status was set (spec point 18); the metrics read is the first suspension,
    and a cancel landing in it lands in the runner's ``try``, as now. What ``fetch_metrics``
    raises, ``begin`` raises: the runner's ``except`` makes it a failed job, as today."""
    job.status = "running"
    job.started_at = time.time()
    job.changed()
    job._metrics_before = await fetch_metrics(job._resolution.endpoint,
                                              job._session["probe_timeout_s"])
    return {"started_at": job.started_at}


async def finish(job: "Job", diff: dict[str, Any] | None) -> None:
    """The finish step's hub half (spec point 18): the metrics delta with its ``[metrics]`` /
    ``[metrics-error]`` lines, then the gates, the speed sample and the curve through
    ``feedback.on_finish`` with the diff facts the runner read from its own tree (one of the
    four shapes design review 18 names; None when the job has no tree). The worktree is the
    job side's: it is finished after this returns, where these lines end.

    Never raises. The metrics block keeps its own guard exactly as written before the move (a
    KeyError from ``metrics_delta`` once stranded a job); ``on_finish`` guards itself; the
    outer guard here is the promise itself — any other failure is one transcript line."""
    try:
        if job._metrics_before:
            # Server-wide counters: with other jobs on the same endpoint the delta is shared.
            # the backend decides the arithmetic: vLLM's prompt_tokens already includes cached
            # tokens, and its /metrics sometimes lacks the prefix-cache series (review of 1.8).
            # Guarded (review of 1.8, construct-it: a KeyError from metrics_delta stranded a job).
            try:
                job.metrics = metrics_delta(
                    job._metrics_before,
                    await fetch_metrics(job._resolution.endpoint, job._session["probe_timeout_s"]),
                    backend=backend_kind(job._resolution.endpoint.backend),
                )
                if job.metrics:
                    job._log_safe(f"[metrics] {json.dumps(job.metrics)}")
            except Exception as e:  # noqa: BLE001
                job.metrics = None
                job._log_safe(f"[metrics-error] {type(e).__name__}: {e}")
        # router 13 (design §9): gates and the speed sample, evidence only (on_finish never
        # raises and never moves the status or error). After the metrics, whose generate_tps
        # the sample reads.
        await feedback.on_finish(job, job._resolution, diff=diff)
    except Exception as e:  # noqa: BLE001 -- the ending must not strand the job
        job._log_safe(f"[finish-error] {type(e).__name__}: {e}")


def _decide(job: "Job", ending: dict[str, Any]) -> None:
    """The ending's decision onto the live record, so that ``close`` alone ends a job (race
    review of 7.9b, D1: the ``ended`` report was the decision's only carrier, and when that
    call failed ``close`` wrote a ``running`` row and the job held its slot for good). An
    ending that names one of the runner's four statuses is applied through the ``ended``
    event's own function, whatever that event did or did not deliver. One that names none
    leaves a record that is already over as it stands, and ends one that is not as
    ``failed``: a caller's bug must not strand the job either."""
    status = ending.get("status")
    if status in report.ENDED_STATUSES:
        report.ended(job, status, ending.get("error"), ending.get("finished_at"))
    elif not job.done:
        report.ended(job, "failed",
                     f"the runner closed the job without one of its ending statuses (got {status!r})",
                     time.time())


def close(job: "Job", ending: dict[str, Any]) -> None:
    """The runner's last act: the decision, the worktree's final record and the tail. The
    ending's ``status``, ``error`` and ``finished_at`` are set on the live record first
    (``_decide``: the same three the ``ended`` event carried, so a lost event costs nothing
    but the state that rode beside it). When ``ending``'s
    ``worktree`` is a dict the live record's becomes a copy of it (None leaves the record's
    own — the finish thread ran on a tree the record never had, or there was none); then the
    tail in the order the runner wrote it before this moved — the one settle with its
    transcript row and the done event (a granted turn stays granted; ``hub/settle.py``), then
    the row write — so the terminal row arrives only after the finish step's lines, the
    absorbed ``[cancel]`` lines and the transcript row (``hub/waits.py`` reads that order).

    Never raises, and the done event is set even when the transcript row or the row write
    fails: the inner ``finally`` reaches the settle and the row write through any failure, and
    what escapes is one transcript line. A job whose tail stops early stays ``running`` in
    its row — that is the stranding this promise is against; a row write that failed here
    is retried by the hub's tick a bounded number of times (hub/tick.py, story 7.9d)."""
    if not isinstance(ending, dict):
        ending = {}  # a caller's bug: decided as an ending that names no status
    try:
        try:
            try:
                _decide(job, ending)
            finally:
                wt = ending.get("worktree")
                if wt is not None:
                    job.worktree = copy.deepcopy(wt)
        finally:
            try:
                settle.settle(job, transcript=True)
            finally:
                job.changed()
    except Exception as e:  # noqa: BLE001 -- never past the tail (jobs.py, the record's rule)
        job._log_safe(f"[close-error] {type(e).__name__}: {e}")


# ---------------- the (store, job_id, ...) wrappers the Hub acts call ----------------

async def begin_act(store: "JobStore", job_id: str) -> dict[str, Any]:
    """``Hub.begin``: the store's own ``KeyError`` (naming the known ids) for a job this
    store does not hold — a caller's bug, like ``report``'s — then ``begin``."""
    return await begin(store.get(job_id))


async def finish_act(store: "JobStore", job_id: str, diff: dict[str, Any] | None) -> None:
    """``Hub.finish``: the same unknown-job answer, then ``finish``."""
    await finish(store.get(job_id), diff)


def close_act(store: "JobStore", job_id: str, ending: dict[str, Any]) -> None:
    """``Hub.close``: the same unknown-job answer, then ``close``."""
    close(store.get(job_id), ending)
