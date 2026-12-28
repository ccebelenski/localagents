"""The one settle (Epic 7, story 7.7b, spec point 15).

The one place a queue-side path marks the live record over: it ends a turn that was not
granted and sets the event the waits hold on, and it writes the transcript row when its
caller says so. The callers (spec, "One settle"): ``router.dispatch.end_queued`` (so also
``Hub.cancel``'s drop and ``Hub.turn_over``'s net, which run through it) and
``router.dispatch._settle_from_row`` write one; the cancelled ``wait_turn`` and ``submit``'s
lost-race drop do not, exactly as their sites before the move. ``run_job``'s own settle is
not a queue-side path and stays in the runner.

Like ``hub/live.py`` this imports nothing of the front and nothing at load beyond the
standard library (tests/test_hub_boundary.py keeps that pin on the package); every caller
already holds the ``Job`` it settles."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..jobs import Job


def settle(job: Job, *, transcript: bool) -> None:
    """End a turn that was not granted, write the transcript row when told, set the event.

    A granted turn stays granted: the handover happened, and what the front does with a
    granted turn that then dies before ``run_job``'s first line is the settle's and the
    turn's own story (spec point 15: ``wait_turn`` is the only writer of ``waiting`` and
    ``granted``, this the only writer of ``ended``).

    The done event is set on every path out (7.9c): ``record_transcript`` reports its own
    failures but keeps a last resort that can itself fail, and a waiter left hanging past
    this call runs to its timeout over a job that is over. An exception may still propagate
    after the event, to the callers that know what to do with one (``hub/run.py``'s ``close``
    turns it into a line, the dispatch ones log it and their loops read the settled record)."""
    if job._turn != "granted":
        job._turn = "ended"
    try:
        if transcript:
            job.record_transcript()
    finally:
        job._done.set()
