"""The store read behind the status line (Epic 7, story 7.10c; spec design review 19,
"``status_view()`` (7.10c)", and point 7): ``collect`` — the job entries from every live server
and the endpoint header map — with everything only it and its helpers use, and ``view``, the
same read in the act's ``{"entries", "loads"}`` shape (``Hub.status_view`` takes no caller).

The status line runs every few seconds in its own short process with a 100 ms budget, so this
module imports the standard library, ``localagents.db``, ``localagents.derive``
and the hub's one liveness module (``hub.live``, which itself loads
nothing but ``db``) and NOTHING else of the package: never ``hub.core``, ``jobs``,
``registry``, ``router/`` or ``hub/boot.py``, directly or through another module (the ``hub``
package itself imports nothing; tests/test_hub_boundary.py holds the set). ``status.py``
imports from here BY NAME every name it or an outside caller uses, so ``status.collect``,
``status._job_root``, ``status.read_sample`` and the rest keep resolving for the tick and the
tests — and this module never imports ``status.py`` back (a name import both ways fails at
load). Since story 7.11 the monitor reads ``_job_root`` from here directly, not through
status.py's re-export.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any

from .. import db, derive
from . import live

KEEP_FINISHED_S = 120.0  # a finished job stays on the line this long
# an endpoint LOAD SAMPLE (endpoint_load.updated) is read this long after it was written: the
# sampler's own freshness window, not a server's liveness (hub.live owns that, story 7.1)
LOAD_SAMPLE_FRESH_S = 60.0


def _n(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def with_queued(text: str | None, queued: int) -> str | None:
    """The endpoint's load text with the ``q<n>`` token after it when n jobs wait in our
    queue there (router 14a, design §7 "Exposed"): ``1/1 slots 1 wait q2``, where ``wait`` is
    the server's own count and ``q2`` ours. The token alone when there is no load text; the
    text unchanged when nothing waits."""
    if not queued:
        return text
    return f"{text} q{queued}" if text else f"q{queued}"


# the sample text's format (status-sessions): JSON with this "v". Any other text in
# endpoint_load.load is load_summary's old format, from a server on older code.
SAMPLE_VERSION = 2


def load_sample(sessions: int | None, running: int, waiting: int, ours: int) -> str:
    """The sampler's endpoint_load text (status-sessions): the endpoint's session capacity
    (``Capacity.sessions_capacity``, the number admission gates on; None when the probe could
    not see the endpoint), the server's live requests and its own queue depth, and OUR
    admitted sessions there at the same moment (``queue.occupancy``), so the reader's foreign
    count is one tick's arithmetic, never a 10-s-old request count against a live session
    count. Compact JSON; ``read_sample`` reads it back."""
    return json.dumps({"v": SAMPLE_VERSION, "sessions": sessions, "running": running,
                       "waiting": waiting, "ours": ours}, separators=(",", ":"))


def _count(value: Any) -> int | None:
    """A non-negative int from a sample, else None (a bool is an int to Python; not here)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


_OLD_RUNNING = re.compile(r"(\d+)/\d+ slots\b|(\d+) run\b")
_OLD_WAITING = re.compile(r"\b(\d+) wait\b")


def read_sample(text: str | None) -> dict[str, Any] | None:
    """A stored sample as ``{"sessions", "running", "waiting", "ours"}``, or None when the text
    says nothing this reader can trust. Two shapes (status-sessions): ``load_sample``'s JSON,
    and ``load_summary``'s old text from a server on older code (``1/1 slots 2 wait``, ``2 run
    1 wait kv 34%``), which gives the live requests (busy slots or ``run``) and the server's
    queue depth but no session capacity and no sample-time count of ours: both read as None.
    Never raises."""
    if not isinstance(text, str) or not text:
        return None
    if text.startswith("{"):
        try:
            d = json.loads(text)
        except ValueError:
            return None
        if not isinstance(d, dict) or d.get("v") != SAMPLE_VERSION:
            return None
        running, waiting, ours = _count(d.get("running")), _count(d.get("waiting")), _count(d.get("ours"))
        sessions = d.get("sessions")
        if running is None or waiting is None or ours is None:
            return None
        if sessions is not None and _count(sessions) is None:
            return None
        return {"sessions": sessions, "running": running, "waiting": waiting, "ours": ours}
    m = _OLD_RUNNING.match(text)
    if m is None:
        return None
    w = _OLD_WAITING.search(text)
    return {"sessions": None, "running": int(m.group(1) or m.group(2)),
            "waiting": int(w.group(1)) if w else 0, "ours": None}


def sessions_text(sample: dict[str, Any] | None, ours: int, queued: int = 0) -> str | None:
    """The endpoint's header text (status-sessions; the operator's ruling 2026-11-15: "session
    is the right gate and the right number to report"): ``1/1 sessions`` = our live admitted
    sessions there over the session capacity admission gates on; ``+1 foreign`` when the
    server's live requests exceed ours (``Capacity.admits``' arithmetic, ``max(0, running -
    ours)``, both from the sample's own tick when it carries ours); the server's own ``N wait``
    when non-zero; then ``q<n`` (``with_queued``). A read that could not see never says free:
    with no capacity (no fresh sample, the endpoint down, an old-format sample) the count
    shows without a denominator (``1 session``), and nothing at all when it is zero. None when
    there is nothing to say."""
    parts: list[str] = []
    cap = sample.get("sessions") if sample else None
    if cap is not None:
        parts.append(f"{ours}/{cap} sessions")
    elif ours:
        parts.append(_n(ours, "session"))
    if sample:
        base = sample["ours"] if sample.get("ours") is not None else ours
        foreign = max(0, sample["running"] - base)
        if foreign:
            parts.append(f"+{foreign} foreign")
        if sample["waiting"]:
            parts.append(f"{sample['waiting']} wait")
    return with_queued(" ".join(parts) or None, queued)


def _job_root(j: sqlite3.Row) -> str | None:
    """The job's root for relativising activity paths (story 1.11b): the worktree's ``path``
    when the job runs in one, else its cwd. A corrupt worktree column must not blank the
    whole line (render's promise), so a JSON failure falls back to the cwd."""
    if j["worktree"]:
        try:
            worktree = json.loads(j["worktree"])
        except ValueError:  # JSONDecodeError is a ValueError
            return j["cwd"]
        if isinstance(worktree, dict) and isinstance(worktree.get("path"), str) and worktree["path"]:
            return worktree["path"]
    return j["cwd"]


# the waiting entries per endpoint name: the waiting set (``live.WAITING``, router/queue.py's
# _WAITING_SQL set) counted over plain joins. One parameter, now - live.SERVER_LIVE_S
_QUEUED_SQL = (
    "SELECT e.name, COUNT(*) AS n FROM queue_entries q JOIN jobs j ON j.id = q.job_id"
    " JOIN mcp_servers s ON s.id = q.owner_server JOIN endpoints e ON e.id = q.endpoint_id"
    " WHERE " + live.WAITING +
    " GROUP BY e.name"
)

# our admitted sessions per endpoint name: the session set (``live.SESSIONS`` over
# ``live.LIVE_FROM``, router/queue.py's occupancy set) grouped by name. The endpoints join is a
# CROSS JOIN too, so the planner keeps the jobs-driven order instead of scanning endpoints
# outermost (tests/test_query_plans.py). One parameter, now - live.SERVER_LIVE_S.
_SESSIONS_SQL = (
    "SELECT e.name, COUNT(*) AS n" + live.LIVE_FROM + " CROSS JOIN endpoints e ON e.id = q.endpoint_id"
    " WHERE " + live.SESSIONS +
    " GROUP BY e.name"
)


def _order_key(e: dict[str, Any]) -> tuple:
    """Row order (status-sessions): running and finished rows first, oldest start first; then
    queued rows in queue order (router/queue.py ``_WAITING_SQL``'s ORDER BY: priority rank,
    arrival, the entry's rowid), an admitted one (a session whose task has not started) ahead
    of every waiting one, and a queued job with no entry (counted by nothing) last, by its
    creation. A job queued two hours ago no longer prints above the session it waits behind."""
    if e.get("status") != "queued":
        return (0, e.get("started_at") or 0)
    q = e.get("queue")
    if q is None:
        return (1, 2, 0, e.get("started_at") or 0, 0)
    return (1, 0 if q["admitted"] is not None else 1, q["rank"], q["enqueued"], q["rowid"])


def collect(now: float | None = None, conn: sqlite3.Connection | None = None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Job entries from every live server, each tagged with its server's ``owner``, in row order
    (``_order_key``: running and finished oldest first, then queued in queue order), plus the
    endpoint header map, name -> ``sessions_text`` (spec "Access patterns": the status line's
    budget).

    Live is the status line's rule, ``live.beat_then_pid_alive``: the heartbeat checked in the
    read first, then the lenient pid, because pids are reused. Their jobs are queued/running or
    finished within KEEP_FINISHED_S; the metrics
    are the spec's read-time derivations. Nothing is deleted here: rows are history. A machine
    with no database yet gets empty maps and no file created.
    """
    now = now if now is not None else time.time()
    own_conn = conn is None
    if own_conn:
        if not db.db_path().exists():
            return [], {}
        conn = db.open_db()
    try:
        servers = [
            s for s in conn.execute(  # the heartbeat narrows the read, hub.live owns the rule
                "SELECT id, pid, owner, stopped, updated FROM mcp_servers s"
                f" WHERE {live.LIVE_OWNER}",
                (now - live.SERVER_LIVE_S,),
            ).fetchall()
            if live.beat_then_pid_alive(s["stopped"], s["updated"], s["pid"], now)
        ]
        out: list[dict[str, Any]] = []
        for s in servers:
            for j in conn.execute(
                "SELECT j.*, m.served_id AS model_served, e.name AS endpoint_name,"
                " qe.priority_rank AS q_rank, qe.enqueued AS q_enqueued,"
                " qe.admitted AS q_admitted, qe.rowid AS q_rowid"
                " FROM jobs j LEFT JOIN models m ON m.id = j.model_id"
                " LEFT JOIN endpoints e ON e.id = j.endpoint_id"
                " LEFT JOIN queue_entries qe ON qe.job_id = j.id"
                f" WHERE j.mcp_server_id = ? AND (j.status {live.LIVE_STATUS_IN} OR j.finished_at >= ?)",
                (s["id"], now - KEEP_FINISHED_S),
            ).fetchall():
                ctx = derive.ctx_tokens(conn, j["id"])
                ctx_pct = round(100 * ctx / j["context"]) if ctx and j["context"] else None
                tps = derive.gen_tps(conn, j["id"])
                out.append({
                    "id": j["id"],
                    # LEFT JOIN: a NULL model_id (or endpoint_id) must not drop the job from the
                    # line (story 1.7 item 3); the model renders as ?, the endpoint as no segment
                    "model": j["model_served"] or "?",
                    "endpoint": j["endpoint_name"],
                    "status": j["status"],
                    # router 8: a calibration probe shows its `cal` mark and is not traffic
                    "calibration": bool(j["calibration"]),
                    "harness": j["harness"],  # Epic 6.4
                    "started_at": j["started_at"] or j["created_at"],
                    "finished_at": j["finished_at"],
                    "tool_calls": derive.tool_call_count(conn, j["id"]),
                    "num_turns": j["num_turns"],
                    "compactions": j["compactions"],
                    "files": len(derive.files_touched(conn, j["id"], j["harness"])),
                    "ctx_pct": ctx_pct,
                    "gen_tps": round(tps) if tps else None,
                    # raw: the row relativises against the root and cuts (display_activity),
                    # so the cut can no longer happen here (story 1.11b)
                    "last_activity": j["last_activity"],
                    "root": _job_root(j),
                    "owner": s["owner"],
                    # Epic 6.12: the OpenCode session whose call started the job (null from Claude
                    # Code), what OpenCode's status block scopes by
                    "owner_session": j["owner_session"],
                    # the queue-order key of a queued job's entry (row order, _order_key)
                    "queue": None if j["q_rank"] is None else {
                        "rank": j["q_rank"], "enqueued": j["q_enqueued"] or 0,
                        "admitted": j["q_admitted"], "rowid": j["q_rowid"]},
                })
        samples = {
            r["name"]: read_sample(r["load"])
            for r in conn.execute(
                "SELECT e.name, l.load FROM endpoint_load l JOIN endpoints e ON e.id = l.endpoint_id"
                " WHERE l.updated >= ?",
                (now - LOAD_SAMPLE_FRESH_S,),
            ).fetchall()
        }
        # status-sessions: our admitted sessions per endpoint name, any live session's (the
        # queue's occupancy set), counted when the line renders, so never a sample old
        ours = {r["name"]: r["n"] for r in conn.execute(_SESSIONS_SQL, (now - live.SERVER_LIVE_S,)).fetchall()}
        # router 14a: the jobs waiting in our queue per endpoint name, any live session's (the
        # queue's own waiting set: not admitted, job still queued, owner beating), counted here
        # so the token is as fresh as the line
        queued = {r["name"]: r["n"] for r in conn.execute(_QUEUED_SQL, (now - live.SERVER_LIVE_S,)).fetchall()}
        loads: dict[str, str] = {}
        for name in dict.fromkeys([*samples, *ours, *queued]):
            text = sessions_text(samples.get(name), ours.get(name, 0), queued.get(name, 0))
            if text:
                loads[name] = text
        out.sort(key=_order_key)
        return out, loads
    finally:
        if own_conn:
            conn.close()


def view() -> dict:
    """The act's shape of the same read (spec point 7: ``status_view()`` takes no caller):
    every live session's entries and the endpoint header map, as ``{"entries", "loads"}``.
    ``Hub.status_view`` answers this."""
    entries, loads = collect()
    return {"entries": entries, "loads": loads}
