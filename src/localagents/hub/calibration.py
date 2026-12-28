"""The calibration acts' bodies (story 7.10e build 1, spec point 19's 7.10e bullet): the five
store touches of a calibration run that read no config — open, state, result, facts, close —
and, from build 2, the two that read the config: ``calibration_plan`` (the opening checks, the
opening probe, the lookups, the scorecard row unless a reset is asked, the capacity curve and
the throughput probe that fills it, the resumed run and its finished probes, and the two
config values the probes need) and ``endpoint_load``'s neighbour ``calibration_running`` (the
tool's "already running" read). ``_row_for``'s two halves are re-united here in build 2: the
reset branch in ``open_run``, the no-reset branch in ``plan``.

Behaviour is what the runner's own statements were: every row a calibration run writes, in the
order it writes it. Statements moved here moved with their comments; none was rewritten. A
run id that names no row answers what today's statements answered it with — the UPDATE of
nothing, the SELECT of nothing — never a refusal."""

import asyncio
import json
import statistics
import time

import httpx

from localagents import db
from localagents.registry import backend_kind
from localagents.router import capacity, scorecard

# The throughput probe (§10: "from the throughput probe, run first, which needs the endpoint
# quiet"): a short completion to warm the box and one 2k-token completion alone, then two
# concurrently (the calibration-set spec §7's curves are shapes; the probe replaces the prior's
# shape with this box's). The warm-up is discarded, never measured: a cold box pays prompt setup
# and slot warm-up inside its first completion's wall time, and a single measured that way sits
# low enough to push the concurrency-2 curve point past 1.0 on a two-slot box.
THROUGHPUT_WARMUP_TOKENS = 32
THROUGHPUT_MAX_TOKENS = 2000
THROUGHPUT_PROMPT = "Count upward from 1, one number per line."


class EndpointBusy(Exception):
    """The throughput probe refuses to measure an endpoint someone else is using (§10)."""


async def _completion(ep, served_id: str, max_tokens: int) -> tuple[int, float]:
    """One non-streaming completion on the endpoint's own ``/v1/messages`` route, with the
    generated tokens and the wall time it took. ``localagents.server``'s ``local_complete`` is
    the completion path this mirrors."""
    body = {"model": served_id, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": THROUGHPUT_PROMPT}]}
    headers = {**ep.auth_headers(), "anthropic-version": "2023-06-01"}
    t0 = time.monotonic()
    async with httpx.AsyncClient(timeout=600.0) as client:
        response = await client.post(f"{ep.url}/v1/messages", json=body, headers=headers)
    elapsed = time.monotonic() - t0
    response.raise_for_status()
    data = response.json()
    tokens = int((data.get("usage") or {}).get("output_tokens") or 0)
    return tokens, elapsed


async def throughput_probe(reg, ep, served_id: str, conn) -> tuple[capacity.Curve, float]:
    """This box's throughput curve and its single-session tokens/s. Refuses an endpoint that is
    serving anything (``EndpointBusy``). One short completion runs first and is discarded; the
    single figure is the completion after it, so the baseline both ratios divide by is a warm
    box's own rate. Point 2 is the median of the two concurrent completions' own tokens/s over
    the single's: one session's share of the batched run, read per session (the batch as a whole
    says nothing about what a routed session gets). The point is recorded as measured and never
    clamped: above 1.0 is the box's own signal, and the estimate line carries it onward. The
    curve is saved as ``probed`` with n = 2 and both points marked measured (§6: a measured
    point is one the throughput probe wrote)."""
    live = await reg.probe(ep)
    load = live.get("load") or {}
    slots = live.get("slots") or {}
    if int(load.get("requests_running") or 0) > 0 or int(slots.get("busy") or 0) > 0:
        raise EndpointBusy(f"endpoint {ep.name!r} is serving requests; run when quiet")
    await _completion(ep, served_id, THROUGHPUT_WARMUP_TOKENS)  # warms the box; never measured
    single_tokens, single_s = await _completion(ep, served_id, THROUGHPUT_MAX_TOKENS)
    if single_tokens <= 0 or single_s <= 0:
        raise EndpointBusy(f"endpoint {ep.name!r} returned no measurable completion")
    tps_single = single_tokens / single_s
    pair = await asyncio.gather(_completion(ep, served_id, THROUGHPUT_MAX_TOKENS),
                                _completion(ep, served_id, THROUGHPUT_MAX_TOKENS))
    shares = [tokens / seconds for tokens, seconds in pair if tokens > 0 and seconds > 0]
    ratio = statistics.median(shares) / tps_single if shares else 1.0
    # both points are the probe's own measurement, taken on this served model: §6's
    # bottleneck rule may hold on point 2, and only for this model
    curve = capacity.Curve({1: 1.0, 2: ratio}, "probed", 2, frozenset({1, 2}), served_id)
    endpoint_id = db.lookup_id(conn, "endpoints", name=ep.name, base_url=ep.url,
                               backend=ep.backend, host=ep.host)
    # the schema's own kind list (partitioned | pooled | unknown), read from the live probe
    # exactly as the capacity model reads it
    kind = capacity.from_probe(ep, live, served_id, curve).kind
    capacity.save_capacity(conn, endpoint_id, kind, curve)
    # the endpoint's speed samples folded onto the new probe at once (the fold re-derives from
    # the probe's points), so a re-probe over a refined row loses no sample-measured point
    capacity.fold_samples(conn, endpoint_id, served_id,
                          db.lookup_id(conn, "models", served_id=served_id),
                          backend_kind(ep.backend))
    return curve, tps_single


async def plan(store, reg_of, request: dict) -> dict:
    """Everything ``run`` does before the estimate that touches the config, the endpoint or
    the store, in today's order, and the facts the estimate is computed from (story 7.10e
    build 2, spec point 19's 7.10e bullet). The manifest stays job side: the request carries
    the tier's plan as data (``probes``, ``skipped``), so ``no_probes`` is answered at the
    point in the order where ``run`` refuses it today — before any write — from what it was
    sent.

    Request: ``endpoint``, ``tier``, ``reset``, ``set_version``, ``probes``
    (``[{"id", "nominal_s", "kind"}]``), ``skipped`` (``[[id, reason]]``). Reply:
    ``served_id``, ``endpoint_id``, ``model_id``, ``row`` (``{"id", "speed_factor"}`` or None
    when a reset is asked), ``curve`` (the capacity curve as data — points under their JSON
    string keys — or None), ``tps_single``, ``resumed`` (``{"id", "finished_probes"}`` or
    None), ``defaults`` (``allowed_tools`` and ``max_turns``, the two config values the probes
    need). A refusal is ``{"error": <name>, "detail": <today's words after the name>}``:
    ``unknown_endpoint``, ``not_calibratable``, ``model_unavailable``, ``no_probes``,
    ``endpoint_busy``; ``config_error`` carries the tool's ``message`` wording when the hub's
    config cannot be loaded.

    What it writes is exactly what an estimate writes today and no more: the endpoints/models
    lookup rows, the scorecard row when no reset is asked — including on the ``endpoint_busy``
    path, which today writes the row before the refusal — the capacity curve and the folded
    speed samples when the probe ran, and no run row: ``calibration_open`` keeps the reset and
    the run opening."""
    conn = store.conn
    try:
        reg = reg_of()
    except Exception as e:  # a config file is operator input; the tool's wording today
        return {"error": "config_error", "message": f"{type(e).__name__}: {e}"}
    endpoint = request["endpoint"]
    ep = reg.endpoints.get(endpoint)
    if ep is None:
        return {"error": "unknown_endpoint", "detail": f"no endpoint named {endpoint!r}"}
    if ep.is_router:
        return {"error": "not_calibratable", "detail": f"endpoint {endpoint!r} is a router"}
    live = await reg.probe(ep)
    models = live.get("models") or []
    if not live.get("up") or not models:
        return {"error": "model_unavailable",
                "detail": f"endpoint {endpoint!r} is down or serves nothing"}
    served_id = str(models[0])
    # an empty tier has measured nothing and a run of it could never complete: refused before
    # any row, curve or run is written, with the skip reasons (final review M6) — the plan
    # facts ride the request, so the refusal precedes this act's writes
    if not request["probes"]:
        detail = "; ".join(f"{pid}: {why}" for pid, why in request["skipped"])
        return {"error": "no_probes",
                "detail": ("tier " + repr(request["tier"]) + " has nothing to run"
                           + (f" ({detail})" if detail else ""))}
    endpoint_id = db.lookup_id(conn, "endpoints", name=ep.name, base_url=ep.url,
                               backend=ep.backend, host=ep.host)
    model_id = db.lookup_id(conn, "models", served_id=served_id)
    # _row_for's no-reset half, re-united with its reset twin (open_run's reset branch) in
    # build 2. A reset is not applied yet: an estimate or a refusal must leave the row as it
    # was, so the archive and fresh row happen after the estimate and the busy check, just
    # before the run opens; the factor reads the live row when there is one to read (no reset:
    # the row the run will use; reset: nothing is written, and a fresh row has no speed factor)
    row = None if request["reset"] else scorecard.get_or_create_row(
        conn, ep.name, served_id, endpoint_id, model_id)
    # the probe runs whenever this model has no probe points on the endpoint: no row, a row
    # the speed-sample fold made (no probe), or a probe taken on another served model
    curve = capacity.load_capacity(conn, endpoint_id, served_id)
    tps_single = None
    if curve is None or not curve.probe_points(served_id):
        try:
            curve, tps_single = await throughput_probe(reg, ep, served_id, conn)
        except EndpointBusy as e:
            return {"error": "endpoint_busy", "detail": str(e)}
    resumed = None
    if row is not None:
        # a resume has already paid for its finished probes: the estimate line and the twice
        # rule below both speak of the remaining ones, so the lookup calibration_open makes
        # again runs first here (final review M10)
        r = conn.execute(
            "SELECT id FROM calibration_runs WHERE row_id = ? AND tier = ? AND set_version = ?"
            " AND status != 'complete' ORDER BY started DESC, rowid DESC LIMIT 1",
            (row.id, request["tier"], request["set_version"])).fetchone()
        if r is not None:
            finished = [x["probe_id"] for x in conn.execute(
                "SELECT probe_id FROM calibration_results WHERE run_id = ?"
                " AND status IN ('pass', 'fail')", (r["id"],))]
            resumed = {"id": r["id"], "finished_probes": finished}
    defaults = reg.defaults
    return {
        "served_id": served_id,
        "endpoint_id": endpoint_id,
        "model_id": model_id,
        "row": None if row is None else {"id": row.id, "speed_factor": row.speed_factor},
        "curve": None if curve is None else {
            # the job side reads only ``points``, and JSON turns Curve's int keys to strings:
            # the runner's curve-point annotation reads "2"
            "points": {str(k): v for k, v in curve.points.items()},
            "state": curve.state, "n": curve.n, "measured": sorted(curve.measured or ())},
        "tps_single": tps_single,
        "resumed": resumed,
        "defaults": {"allowed_tools": list(defaults.allowed_tools),
                     "max_turns": getattr(defaults, "max_turns", None)},
    }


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


def running_run(store, endpoint: str) -> dict:
    """The endpoint's unfinished run's id — ``_open_run_of``'s SQL whole (story 7.10e build 2,
    moved from ``router/mcp.py`` with its comment): the tool's "already running" pre-check
    reads it through this act and applies the lock half itself (``calibrate.lock_held``, job
    side — a stale lock is not an open run, and the row alone cannot tell). It writes nothing;
    a stale lock (the holder crashed) is not this act's business — it answers the row, the
    caller decides."""
    row = store.conn.execute(
        "SELECT r.id FROM calibration_runs r JOIN scorecard_rows s ON s.id = r.row_id"
        " WHERE s.endpoint_name = ? AND r.status = 'running'"
        " ORDER BY r.started DESC, r.rowid DESC LIMIT 1", (endpoint,)).fetchone()
    return {"run_id": row["id"] if row is not None else None}


def run_state(store, run_id: str) -> dict:
    """The run's results: one SELECT over ``calibration_results``, every read the loop makes
    after the run row exists answering from it. The loop's four uses (earlier statuses, the
    seconds for the revised estimate, the unreliable set, completeness) are pure functions
    over this reply in ``calibrate.py`` (the package root); ``reason`` is never read back in
    the loop — the report lines use the outcome in hand — so it is not here."""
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
