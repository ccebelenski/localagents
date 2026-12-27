"""One helper for a session (story 7.8b).

Every test that drives the job side (``run_job``, the harnesses) hands it a session now,
and every test that lets a harness finish builds the live record the events land on. Both
sides come from here, through the hub's own body (``hub/report.py``'s ``apply``) — never
by restating what a write does: the session's events must land exactly where the ``Job``
methods put them, and a second derivation in a fixture would pin nothing.

``report_to(job)`` is what ``server._queue_then_run`` passes ``run_job``: the callable that
applies a list of events to that job. ``session_for(job)`` is what a direct harness call
takes: a ``Session`` carrying that job's id, task, run directory, log directory and
``log_events``, reporting into it. A test that asserted on the ``Job`` right after
``_apply_message`` (which sends no state until ``changed()``) calls ``session.flush()``
first, or asserts on the session where the session's own value is what the test is about."""

from localagents.harnesses.session import Session
from localagents.hub import report as hub_report


def report_to(job):
    """The ``report=`` argument of ``run_job`` for this job: the hub act's own body, aimed
    at the live record (the server's lambda is the same call through the act)."""
    return lambda events: hub_report.apply(job, events)


def session_for(job, **overrides):
    """A ``Session`` for this job, reporting into it: the four facts the grant's ``job``
    entry carries (id, task, log_events) plus the log and run directories, read off the
    job now. ``overrides`` replaces any of them for a test that needs a different fact."""
    return Session(id=job.id, task=job.task, run_cwd=job.run_cwd, log_dir=job.log_dir,
                   log_events=job.log_events, report=report_to(job), **overrides)
