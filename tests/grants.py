"""One helper for a grant (story 7.7c).

Every test that drives the job side (``run_job``, the harnesses, ``build_env``,
``opencode.config``) needs a grant, and it builds one here — through the hub's own two builders
(hub/grant.py), never by hand: a second derivation of the grant is the very thing this story
removes from the src, and the boundary test watches ``src/``, not ``tests/``. The arguments are
what the moved call sites already had: the ``Defaults`` their fake registry carried, the
``Resolution`` they built, and the caller's values; the live record ``build`` reads is the four
attributes it reads."""

from types import SimpleNamespace

from localagents.hub import grant as hub_grant


def make_grant(defaults, resolution, *, background_tasks=None, timeout_s=None,
               resume_session=None, relay_url="http://relay.test/job/j", levers=None,
               log_dir="/state/jobs/j", job_id="j", task="the brief", log_events=False,
               **caller):
    """The whole grant the ``defaults``, the ``resolution`` and the caller's values produce:
    ``session_settings`` (what ``submit`` resolves) then ``build`` (what ``wait_turn`` answers).
    ``relay_url`` and ``log_dir`` are the two facts the act reads from the process and the row;
    tests that care pass their own. ``job_id``, ``task`` and ``log_events`` are the three facts
    of the live record the ``job`` entry carries (7.8b): a test driving a session for its own
    recorded job passes its own three."""
    session = hub_grant.session_settings(
        defaults, background_tasks=background_tasks, timeout_s=timeout_s,
        resume_session=resume_session, **caller)
    record = SimpleNamespace(_session=session, _resolution=resolution, levers=levers,
                             log_dir=log_dir, id=job_id, task=task, log_events=log_events)
    return hub_grant.build(record, relay_url)
