"""The calibration acts' bodies (story 7.10e build 1, spec point 19's 7.10e bullet): the five
store touches of a calibration run that read no config — open, state, result, facts, close.

``calibration_plan`` (the opening checks, the probe, the lookups, the throughput probe) joins
this module in build 2; the SQL moved here has its one home, and ``_row_for``'s reset branch
is this build's one split owner: its no-reset twin still sits in ``router/calibrate.py`` for
the opening that build 2 rewires, and the two re-unite there.

Behaviour is what the runner's own statements were: every row a calibration run writes, in the
order it writes it. Statements moved here moved with their comments; none was rewritten. A
run id that names no row answers what today's statements answered it with — the UPDATE of
nothing, the SELECT of nothing — never a refusal."""

import json
import time

from localagents import db
from localagents.router import scorecard


def open_run(store, request: dict) -> dict:
    """The run row, or the resumption of the newest unfinished one for the row, tier and set
    version (``_open_run`` whole). When ``reset`` is asked the live row is first archived by
    command and a fresh one opened (``_row_for``'s reset branch), which happens after the
    estimate and before the run opens — the order ``run``'s comment pinned ("the archive and
    fresh row happen after the estimate and the busy check, just before the run opens").

    Request: ``endpoint_name``, ``served_id``, ``endpoint_id``, ``model_id`` (the reset
    INSERT), ``reset``, ``tier``, ``set_version``, ``plan_doc`` (the stored ``{"probes":
    [id], "skipped": [[id, why]]}`` document), ``estimate_s``, ``row_id`` (ignored when
    ``reset``). Reply: ``{"run_id", "started", "resumed", "row_id"}`` — ``resumed`` names
    which branch ran, ``row_id`` the row the run opened on (the fresh one after a reset)."""
    conn = store.conn
    if request["reset"]:
        # _row_for's reset half: the live row for the pair; reset archives it by command and
        # opens a fresh one rather than reviving it (get_or_create_row revives an archived
        # pair, which is the swap-back rule, not a reset). Re-united with its no-reset twin
        # in build 2.
        live = conn.execute("SELECT id FROM scorecard_rows WHERE endpoint_name = ? AND served_id = ?"
                            " AND archived IS NULL",
                            (request["endpoint_name"], request["served_id"])).fetchone()
        if live is not None:
            scorecard.archive_row(conn, live["id"], "calibrate --reset")
        with db.immediate(conn):
            conn.execute("INSERT INTO scorecard_rows (endpoint_name, served_id, endpoint_id,"
                         " model_id, created) VALUES (?, ?, ?, ?, ?)",
                         (request["endpoint_name"], request["served_id"], request["endpoint_id"],
                          request["model_id"], time.time()))
        row = scorecard.get_or_create_row(conn, request["endpoint_name"], request["served_id"],
                                          request["endpoint_id"], request["model_id"])
        row_id = row.id
    else:
        row_id = request["row_id"]
    # The newest unfinished run for this row, tier and set version, or a new one. A resumed
    # run keeps its ``started`` (the actual is its whole life, not this invocation).
    existing = conn.execute(
        "SELECT id, started FROM calibration_runs WHERE row_id = ? AND tier = ?"
        " AND set_version = ? AND status != 'complete'"
        " ORDER BY started DESC, rowid DESC LIMIT 1",
        (row_id, request["tier"], request["set_version"])).fetchone()
    if existing is not None:
        return {"run_id": existing["id"], "started": float(existing["started"]),
                "resumed": True, "row_id": row_id}
    run_id = db.new_uuid()
    started = time.time()
    with db.immediate(conn):
        conn.execute("INSERT INTO calibration_runs (id, row_id, tier, set_version, plan,"
                     " estimate_s, started, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'running')",
                     (run_id, row_id, request["tier"], request["set_version"],
                      json.dumps(request["plan_doc"]), request["estimate_s"], started))
    return {"run_id": run_id, "started": started, "resumed": False, "row_id": row_id}


def run_state(store, run_id: str) -> dict:
    """The run's results: one SELECT over ``calibration_results``, every read the loop makes
    after the run row exists answering from it. The loop's four uses (earlier statuses, the
    seconds for the revised estimate, the unreliable set, completeness) are pure functions
    over this reply in ``router/calibrate.py``; ``reason`` is never read back in the loop —
    the report lines use the outcome in hand — so it is not here."""
    rows = store.conn.execute(
        "SELECT probe_id, status, seconds FROM calibration_results WHERE run_id = ?",
        (run_id,)).fetchall()
    return {"results": [{"probe_id": r["probe_id"], "status": r["status"],
                         "seconds": r["seconds"]} for r in rows]}


def write_result(store, run_id: str, result: dict) -> None:
    """One probe's ``calibration_results`` row (``_write_result`` whole). ``result`` is the
    ``ProbeOutcome``'s fields as data: ``probe_id``, ``job_id``, ``status``, ``seconds``,
    ``reason``. The key is ``(run_id, probe_id)``, so a rerun replaces its probe's row; a
    ``job_id`` naming no jobs row fails the write exactly as it does today (the FK is the
    schema's, unchanged by the move)."""
    conn = store.conn
    with db.immediate(conn):
        conn.execute("INSERT OR REPLACE INTO calibration_results"
                     " (run_id, probe_id, job_id, status, seconds, reason)"
                     " VALUES (?, ?, ?, ?, ?, ?)",
                     (run_id, result["probe_id"], result["job_id"], result["status"],
                      result["seconds"], result["reason"]))


def write_facts(store, run_id: str, facts: dict) -> None:
    """The row's thinking/effort facts (the write ``_run_facts`` ended with). Today's UPDATE
    is keyed by the row id, the act is keyed by the run id, so the run's row is resolved
    first; a run id that names no row leaves ``row_id`` None and the UPDATE matches nothing,
    which is what an unknown id's UPDATE was. The whole-reading-or-nothing rule stays job
    side: the caller writes only when all five levers passed."""
    conn = store.conn
    run = conn.execute("SELECT row_id FROM calibration_runs WHERE id = ?", (run_id,)).fetchone()
    row_id = run["row_id"] if run is not None else None
    with db.immediate(conn):
        conn.execute("UPDATE scorecard_rows SET facts = ? WHERE id = ?",
                     (json.dumps(facts), row_id))


def close_run(store, run_id: str, outcome: dict) -> dict:
    """The run's terminal stretch (``run``'s last statements): the run row's status, actual
    and finish, and on ``complete`` the row's set version, the scorecard pass and the fresh
    speed factor. ``finished`` and ``actual_s`` are stamped here from one clock reading and
    the run row's ``started``, as today's pair came from one reading of the runner's clock
    against the ``started`` ``_open_run`` answered.

    ``outcome``: ``{"status": stopped|complete|incomplete, "set_version", "labels"}`` — the
    status is the runner's decision from the pure functions, the labels are
    ``ProbeSet.labels()`` (manifest data riding as data). Reply: ``{"status",
    "speed_factor"}`` — the row's fresh factor, read on the complete branch only (what the
    runner's report line reads today), and the final status beside it for the command's exit
    code and the tool's reply. An unknown run id is every statement's update and select of
    nothing; the complete branch's pass needs the run's row, so with none resolved there is
    no pass to run — still not a refusal, nothing written either way."""
    conn = store.conn
    status = outcome["status"]
    run = conn.execute("SELECT row_id, started FROM calibration_runs WHERE id = ?",
                       (run_id,)).fetchone()
    if run is None:
        return {"status": status, "speed_factor": None}
    row_id, run_started = run["row_id"], float(run["started"])
    finished = time.time()
    with db.immediate(conn):
        conn.execute("UPDATE calibration_runs SET status = ?, actual_s = ?, finished = ?"
                     " WHERE id = ?", (status, finished - run_started, finished, run_id))
    speed = None
    if status == "complete":
        with db.immediate(conn):
            conn.execute("UPDATE scorecard_rows SET set_version = ? WHERE id = ?",
                         (outcome["set_version"], row_id))
        scorecard.run_pass(conn, row_id, probes=outcome["labels"])
        fresh = conn.execute("SELECT speed_factor FROM scorecard_rows WHERE id = ?",
                             (row_id,)).fetchone()
        speed = fresh["speed_factor"] if fresh is not None else None
    return {"status": status, "speed_factor": speed}
