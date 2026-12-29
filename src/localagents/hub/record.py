"""Each served model's recent record of finished jobs (R1).

One statement over the whole fleet's window, keyed by the same identity as the scorecard's
evidence reads — endpoint name x served id — so a changed base URL keeps a model's record and
a retired build has no row in the listing's probe to attach one to. ``hub.live`` owns what
counts as finished; this module adds only the window, the session and calibration filters, and
the Python tally of the fetched rows.
"""

from __future__ import annotations

import sqlite3
import statistics
from typing import Any

from . import live

RECORD_DAYS = 30

# One read for every counted job of the fleet. Never select j.result (a large text): the `empty`
# flag carries the only fact the record needs from it. Schema v13's
# jobs_endpoint_model_finished is not the driving index here: the window on created_at is the
# only range predicate over the whole fleet, served by jobs_created_at.
_RECORD_SQL = (
    "SELECT e.name AS endpoint, m.served_id AS served_id, j.status, j.started_at,"
    " j.finished_at, j.compactions, (j.result IS NULL OR j.result = '') AS empty,"
    " v.accepted"
    " FROM jobs j"
    " JOIN endpoints e ON e.id = j.endpoint_id"
    " JOIN models m ON m.id = j.model_id"
    " LEFT JOIN verdicts v ON v.job_id = j.id"
    f" WHERE j.created_at > ? AND j.started_at IS NOT NULL"
    f" AND j.status NOT {live.LIVE_STATUS_IN} AND j.calibration = 0"
)


def records(conn: sqlite3.Connection, now: float) -> dict[tuple[str, str], dict[str, Any]]:
    """The recent finished-job record per (endpoint name, served id), over ``RECORD_DAYS``
    days ending at ``now``: counts of jobs, succeeded and each other finished status, empty results,
    compactions, accepted/rejected verdicts, the median duration of succeeded jobs in minutes,
    and the age in days of the newest counted job's start. Zero-valued counts and a missing
    median are left out; a key with no counted job is absent. Values are ints or floats only,
    so the hub's data-only check passes the reply."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    durations: dict[tuple[str, str], list[float]] = {}
    newest: dict[tuple[str, str], float] = {}
    for r in conn.execute(_RECORD_SQL, (now - RECORD_DAYS * 86400,)):
        key = (r["endpoint"], r["served_id"])
        d = out.get(key)
        if d is None:
            d = out[key] = {"jobs": 0, "succeeded": 0}
        d["jobs"] += 1
        status = r["status"]
        if status == "succeeded":
            d["succeeded"] += 1
            if r["empty"]:
                d["empty"] = d.get("empty", 0) + 1
            if r["started_at"] is not None and r["finished_at"] is not None:
                durations.setdefault(key, []).append((r["finished_at"] - r["started_at"]) / 60)
        else:
            # every other finished status under its own name, so the status counts of a
            # record sum to `jobs` (a cancelled job that had a session is still one of them)
            d[status] = d.get(status, 0) + 1
        if r["compactions"] > 0:
            d["compacted"] = d.get("compacted", 0) + 1
        if r["accepted"] == 1:
            d["accepted"] = d.get("accepted", 0) + 1
        elif r["accepted"] == 0:
            d["rejected"] = d.get("rejected", 0) + 1
        started = r["started_at"]
        if key not in newest or started > newest[key]:
            newest[key] = started
    for key, d in out.items():
        if key in durations:
            d["median_minutes"] = round(statistics.median(durations[key]))
        # never below zero: a start ahead of this clock (another machine's) reads as today
        d["last_days"] = round(max(0.0, now - newest[key]) / 86400, 1)
    return out
