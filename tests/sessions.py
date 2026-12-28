"""One helper for a session, and one for the acts (stories 7.8b and 7.9b).

Every test that drives the job side (``run_job``, the harnesses) hands it a session now,
and every test that lets a harness finish builds the live record the events land on. Both
sides come from here, through the hub's own bodies (``hub/report.py``'s ``apply``,
``hub/run.py``'s three) — never by restating what a write does: the session's events must
land exactly where the ``Job`` methods put them, and a second derivation in a fixture
would pin nothing.

``report_to(job)`` is the report act alone: the callable that applies a list of events to
that job. ``session_for(job)`` is what a direct harness call takes: a ``Session`` carrying
that job's id, task, run directory, log directory and ``log_events``, reporting into it. A
test that asserted on the ``Job`` right after ``_apply_message`` (which sends no state
until ``changed()``) calls ``session.changed()`` first (7.9b: ``flush`` went with the
runner's own ending step), or asserts on the session where the session's own value is what
the test is about.

``acts_for(job)`` is the whole of what ``run_job`` takes beside the grant (7.9b, spec
design review 18): the four acts aimed at that job. ``grant_for(job, defaults, res)``
builds the matching grant with the hub's own builders, the record's facts read off the
record, so the two always say the same thing; ``hub_facts(job, res)`` writes the two
fields ``begin`` and ``finish`` read off the live record (the resolution of the admission,
and the session settings whose only read there is the probe timeout) — what ``submit``
does on the real path, handed in here once."""

from localagents.harnesses.session import Session
from localagents.hub import report as hub_report
from localagents.hub import run as hub_run


def report_to(job):
    """The ``report`` act's own body aimed at this job (the server's method is the same
    call through the act)."""
    return lambda events: hub_report.apply(job, events)


class _Acts:
    """run_job's four acts aimed at one live record, composed from the hub's bodies — the
    same code ``Hub`` wraps (server.py builds the ones over the acts); ``run_job`` sees the
    same shape either way."""

    def __init__(self, job) -> None:
        self.job = job

    def report(self, events):
        hub_report.apply(self.job, events)

    async def begin(self):
        return await hub_run.begin(self.job)

    async def finish(self, diff):
        return await hub_run.finish(self.job, diff)

    def close(self, ending):
        hub_run.close(self.job, ending)


def acts_for(job):
    """The ``acts`` argument of ``run_job`` for this job (story 7.9b)."""
    return _Acts(job)


def hub_facts(job, resolution, probe_timeout_s=1.0):
    """The two facts of the live record the hub's ``begin``/``finish`` read (7.9b): the
    resolution of the admission they probe and judge on, and the session settings whose
    only read there is ``probe_timeout_s``. ``submit`` writes both on the real path; a
    hand-driven test hands them in here once, before running the job."""
    job._resolution = resolution
    job._session = {"probe_timeout_s": probe_timeout_s}
    return job


def grant_for(job, defaults, resolution, **caller):
    """The grant ``wait_turn`` would answer for this record: the hub's own two builders
    (``grants.make_grant``, which is them), with every fact of the ``job`` entry read off
    the record now so the grant and the record never disagree. ``caller`` carries the
    session values (``timeout_s``, ``relay_url``, a ``background_tasks`` override, ...)."""
    from grants import make_grant
    return make_grant(defaults, resolution,
                      job_id=job.id, task=job.task, log_events=job.log_events,
                      log_dir=job.log_dir, cwd=job.cwd, run_cwd=job.run_cwd,
                      isolation=job.isolation, harness=job.harness, worktree=job.worktree,
                      **caller)


def session_for(job, **overrides):
    """A ``Session`` for this job, reporting into it: the four facts the grant's ``job``
    entry carries (id, task, log_events) plus the log and run directories, read off the
    job now. ``overrides`` replaces any of them for a test that needs a different fact."""
    return Session(id=job.id, task=job.task, run_cwd=job.run_cwd, log_dir=job.log_dir,
                   log_events=job.log_events, report=report_to(job), **overrides)
