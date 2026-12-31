"""One owner for "is this endpoint's model calibrated"
(docs/superpowers/specs/2026-12-30-calibration-indicator-design.md, "The four states"): the
answer behind ``list_models``, ``localagents list`` and the monitor's dot.

It decides no rule of its own. "Calibrated" is ``scorecard.core_complete``, "needs
recalibration" is the notice ``scorecard.notices`` writes, and a server is live by
``live.beats``. That rule and not ``beat_then_pid_alive``: the question is the heartbeat's
alone, as the queue's is, and a pid means nothing to a reader on another machine.
"""

from __future__ import annotations

import sqlite3

from ..router import scorecard
from . import live

STATES = ("none", "calibrated", "needs_recalibration", "calibrating")
NONE = {"state": "none", "at": None}

# One row's runs in one line: the start of its earliest run not complete, when any run last
# ended, and when a core run last completed. Not complete, rather than marked running:
# ``calibration.open_run`` resumes a stopped or incomplete run without touching its status.
_RUNS_SQL = (
    "SELECT MIN(CASE WHEN status != 'complete' THEN started END) AS unfinished,"
    " MAX(finished) AS ended,"
    " MAX(CASE WHEN tier = 'core' AND status = 'complete' THEN finished END) AS at"
    " FROM calibration_runs WHERE row_id = ?"
)

# The server of the pair's newest calibration job after a moment (strictly: a job made at the
# very moment a run ended is that run's own, review of the build). ``jobs.mcp_server_id`` is the
# link: the session that launched the job. Walks jobs_created_at from the newest back to the
# moment and stops at the first match (tests/test_query_plans.py).
_NEWEST_JOB_SERVER_SQL = (
    "SELECT s.stopped, s.updated FROM jobs j INDEXED BY jobs_created_at"
    " JOIN endpoints e ON e.id = j.endpoint_id"
    " JOIN models m ON m.id = j.model_id"
    " LEFT JOIN mcp_servers s ON s.id = j.mcp_server_id"
    " WHERE j.created_at > ? AND j.calibration = 1 AND e.name = ? AND m.served_id = ?"
    " ORDER BY j.created_at DESC LIMIT 1"
)


def _run_is_live(conn: sqlite3.Connection, row: scorecard.Row, runs: sqlite3.Row, now: float) -> bool:
    """An unfinished run is live while the server of its newest job beats: a crashed run stays
    unfinished for good. Only a job newer than every finished run counts, because a session (the
    router server's ``calibrate`` tool) outlives its runs, and an earlier run's job under a
    server that still beats says nothing about this one."""
    if runs["unfinished"] is None:
        return False
    since = max(runs["unfinished"], runs["ended"] or 0.0)
    job = conn.execute(_NEWEST_JOB_SERVER_SQL, (since, row.endpoint_name, row.served_id)).fetchone()
    return job is not None and live.beats(job["stopped"], job["updated"], now)


def states(conn: sqlite3.Connection, installed_set_version: str | None,
           now: float) -> dict[tuple[str, str], dict]:
    """``(endpoint name, served id)`` to ``{"state", "at"}`` for every live scorecard row:
    ``state`` one of ``STATES``, ``at`` when its newest completed core run finished (None
    without one). A pair with no row is absent; ``of`` answers for it."""
    out = {}
    for row in scorecard.rows(conn):
        runs = conn.execute(_RUNS_SQL, (row.id,)).fetchone()
        if _run_is_live(conn, row, runs, now):
            state = "calibrating"
        elif not scorecard.core_complete(conn, row.id):
            state = "none"
        elif "needs recalibration" in scorecard.notices(conn, row.id, installed_set_version):
            state = "needs_recalibration"
        else:
            state = "calibrated"
        out[(row.endpoint_name, row.served_id)] = {"state": state, "at": runs["at"]}
    return out


def of(states: dict[tuple[str, str], dict], endpoint: str, served_id: str | None) -> dict:
    """One pair's answer from ``states``: ``NONE`` for a pair with no row, and for no model."""
    return states.get((endpoint, served_id), NONE)
