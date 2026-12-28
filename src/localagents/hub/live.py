"""One owner for a session's liveness: the window, the live-owner SQL, the three rules
(docs/superpowers/specs/2026-12-26-hub-boundary-design.md, "Single owners").

A server keeps its ``mcp_servers`` row alive with a heartbeat; what it means for that server to
be live is decided here and nowhere else. The window is one constant, the SQL the set reads use
one predicate and the jobs-driven FROM, and the three rules code applies to a row are the three
named functions below, each naming its users.

The job side's half of the same fact lives here too since story 7.11: ``LIVE_STATUSES`` — the
two statuses a job holds while its server owns it — and the one ``IN (...)`` fragment built from
it. ``jobs.py`` owns ``TERMINAL_STATUSES`` and imports THIS module (the sweep's rules), so the
live tuple cannot live beside it there without a cycle: jobs.py re-exports it, and the owner is
here, where every reader of the fragment already imports.

This module imports the standard library and ``localagents.db`` only: the status line loads it
every few seconds and stays under 100 ms and out of the router's import graph (the ``hub``
package itself imports nothing; tests/test_hub_boundary.py).
"""

from __future__ import annotations

from .. import db

# A server's heartbeat (``mcp_servers.updated``) is fresh this long: the spec's Liveness window.
SERVER_LIVE_S = 60.0

# The job is live (story 7.11): the two statuses a job holds while its server owns it — the
# complement of jobs.py's TERMINAL_STATUSES within the schema's status CHECK. The owner is here
# and not beside TERMINAL_STATUSES because of the import direction: jobs.py imports this module
# at its top (the sweep's rules), so this module importing jobs back is a cycle — a process that
# imports jobs or hub.core first dies at load (verified by experiment for this story), and jobs.py
# takes no NEW name from hub/ for the fact either: it re-exports the tuple from the ``live`` name
# it already imports. LIVE_STATUS_IN is the one SQL fragment every "the job is live" statement
# uses, built from the tuple; each statement's final text is byte-identical to the literal it
# replaced. tests/test_jobs.py pins the two tuples against the schema's CHECK read from a fresh
# database, and scans src/ for the literal's text.
LIVE_STATUSES = ("queued", "running")
LIVE_STATUS_IN = "IN (" + ", ".join(f"'{s}'" for s in LIVE_STATUSES) + ")"

# --- the SQL reads ----------------------------------------------------------------------------

# a live owner, with ``s`` the mcp_servers row and one parameter: now - SERVER_LIVE_S. Every
# term is a definite boolean (a NULL heartbeat is dead, never unknown), so NOT (...) is too:
# that is how the queue's stale-owner rule and the lost sweep's candidate rule negate it.
LIVE_OWNER = "(s.stopped IS NULL AND s.updated IS NOT NULL AND s.updated >= ?)"

# Live entries are read FROM THE JOBS SIDE (fix wave 3, P1): entries persist after their jobs
# end (ruling 184), so a read driven from queue_entries walks the endpoint's whole history; the
# jobs still queued or running are a seek of ``jobs_status_finished_at``, and each one's entry
# and owner are primary-key lookups. CROSS JOIN fixes that loop order (SQLite never reorders
# across it) and INDEXED BY names the status index, whatever ANALYZE's statistics say (stat1
# averages rows per status, so after ANALYZE the planner reads 'queued' as half the history and
# scans; the live statuses are in truth a handful). ``j``, ``q``, ``s`` as everywhere here.
# tests/test_query_plans.py pins the plans of the statements built from it.
LIVE_FROM = (" FROM jobs j INDEXED BY jobs_status_finished_at"
             " CROSS JOIN queue_entries q ON q.job_id = j.id"
             " CROSS JOIN mcp_servers s ON s.id = q.owner_server")

# An endpoint's waiting entries: unadmitted, the job still queued, the owner live. ``WAITING``
# is the condition set (for a read that filters otherwise, like the per-endpoint-name count);
# ``WAITING_WHERE`` is one endpoint's, parameters: the endpoint id, now - SERVER_LIVE_S. The
# queue order (``WAITING_ORDER_BY``) is priority rank, then arrival, then insertion.
WAITING = "j.status = 'queued' AND q.admitted IS NULL AND " + LIVE_OWNER
WAITING_WHERE = " WHERE q.endpoint_id = ? AND " + WAITING
WAITING_ORDER_BY = " ORDER BY q.priority_rank, q.enqueued, q.rowid"

# Our admitted sessions on an endpoint: admitted (forced entries count), the job queued or
# running, the owner live. The same two readings and parameters as the waiting set.
SESSIONS = f"j.status {LIVE_STATUS_IN} AND q.admitted IS NOT NULL AND " + LIVE_OWNER
SESSIONS_WHERE = " WHERE q.endpoint_id = ? AND " + SESSIONS


# --- the three rules, as Python decisions -----------------------------------------------------

def beats(stopped: float | None, updated: float | None, now: float) -> bool:
    """The queue's rule: the heartbeat alone — no ``stopped`` written and a beat within
    ``SERVER_LIVE_S`` (inclusive). The queue's set reads apply this as ``LIVE_OWNER`` in SQL;
    this is its Python form, used by ``router.queue.live_owner``."""
    return stopped is None and updated is not None and updated >= now - SERVER_LIVE_S


def beat_then_pid_alive(stopped: float | None, updated: float | None,
                        pid: int | None, now: float) -> bool:
    """The status line's and the monitor's rule: the heartbeat, then the pid alive — in that
    order because pids are reused, so the pid is never consulted for a server whose beat says
    it is gone or stale. The pid reads lenient (``db.pid_alive``'s default reading). Used by
    ``status.collect`` and ``monitor.read._server_live``, and the seed's pick of a live server,
    ``monitor.seed._live_server_pid``. A pid of None (a row that never wrote one) is dead."""
    return beats(stopped, updated, now) and pid is not None and db.pid_alive(pid)


def sweep_is_dead(stopped: float | None, updated: float | None,
                  pid: int | None, now: float) -> bool:
    """The lost-job sweep's rule, the strict pid reading: dead when the heartbeat is out of the
    window (or never beaten, or ``stopped`` written) AND the pid gives no sign of the process:
    a stale heartbeat with a live pid is a stalled server, not a dead one, and a ``stopped``
    row was written by the server itself exiting, so its pid is not consulted. Strict: a pid
    owned by another user means this user's server is gone and the pid was reused (review of
    1.7, finding 5). Used by ``jobs.JobStore.mark_lost_jobs``; the sweep asks only whether a
    candidate is dead, never whether it is live."""
    return not beats(stopped, updated, now) and (
        stopped is not None or pid is None or not db.pid_alive(pid, strict=True))
