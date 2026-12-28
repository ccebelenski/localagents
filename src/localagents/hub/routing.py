"""The bodies of the router's tools' acts (Epic 7, story 7.10d).

Six of the seven tools of ``router/mcp.py`` keep their argument checks that need no store or
config, their reads of the caller's files and their replies' wording, and call acts whose
bodies are here: every step that touches the store, the config, the scorecard or an endpoint,
moved as it is (spec design review 19, "The router's tools call acts (7.10d)"). Like every hub
module this may import the store side freely; the job side reaches it only through the hub
(the boundary test, 1). An act takes plain data and answers plain data; every refusal is the
exact dict the tool answered before the move, and the ``database_error`` wording is
``core._database_error`` — the one owner it always had. The seventh tool, ``calibrate``, is
7.10e's and stays in ``router/mcp.py`` untouched."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable

import httpx

from .. import db
from ..jobs import JobStore
from ..registry import Registry
from ..router import definitions
from ..router import dispatch
from ..router import feedback
from ..router import queue as router_queue
from ..router import scorecard
from ..router.decision import DecisionUnavailable, score
from .core import _database_error


def _client() -> httpx.AsyncClient:
    """The d3 client's transport; a seam so tests can hand back a MockTransport. (Moved here
    with the scoring in story 7.10d: it was ``router/mcp.py``'s, and the acts are the tools'
    scoring side now.)"""
    return httpx.AsyncClient()


def _router_entry(reg: Registry):
    """The config's first usable ``backend: router`` entry, or None. Any failure of
    ``Registry.load`` rides out here (a config file is operator input); callers answer
    config_error. An entry validate marked invalid is skipped: returning it would hand the
    caller a None decision_url (I2: marked entries stay out of the way until fixed)."""
    for ep in reg.endpoints.values():
        if ep.is_router and not ep.invalid:
            return ep
    return None


def _no_router_entry() -> dict[str, Any]:
    return {"error": "no_router_entry", "message": "add a backend: router entry to models.yaml"}


# --- the definitions tool's get and set --------------------------------------------------------

async def definitions_get(store: JobStore) -> dict[str, Any]:
    """The ``definitions`` tool's ``get`` branch after the tool's own action check: the newest
    version and its document. A stored document that is not JSON is a broken database, not the
    caller's edit (JSONDecodeError is a ValueError, and the tool's ``invalid_document`` arm is
    validate's alone, in the front)."""
    try:
        defs = definitions.load(store.conn)
    except (sqlite3.Error, db.SchemaError, json.JSONDecodeError) as e:
        return _database_error(e)
    return {"version": defs.version, "document": defs.document}


async def definitions_save(store: JobStore, document: dict) -> dict[str, Any]:
    """The ``definitions`` tool's ``set`` branch (not the dry run) after the tool's own
    ``validate``: seed the default first (a set over a fresh store appends v2), then append the
    proposed document as the next version."""
    try:
        definitions.load(store.conn)  # seed the default first: a set over a fresh store appends v2
        saved = definitions.save(store.conn, document)
    except (sqlite3.Error, db.SchemaError, json.JSONDecodeError) as e:
        return _database_error(e)
    return {"version": saved.version, "document": saved.document}


# --- the definitions tool's dry run --------------------------------------------------------------

async def dry_run(store: JobStore, reg_of: Callable[[], Registry], document: dict,
                  briefs: list[list[str]]) -> dict[str, Any]:
    """Score every brief twice through the d3 server, once under the saved document and once
    under the proposed one (which is not saved). A move is a dimension whose value or
    determined-ness differs between the two scorings; undetermined axes count as the neutral
    value None, matching §6. The undetermined rate counts cells over briefs x dimensions, so
    the dry run says how often each document leaves an axis neutral. The two scorings pair
    per brief, briefs in the caller's order, dimensions in DIMENSIONS order.

    ``briefs`` is a list of ``[name, text]`` pairs in the caller's order, a repeated name
    scored once per occurrence: the texts the tool read and pointer-resolved from the
    caller's files before this call (7.10d — the tool's reads stay with the tool, and the
    precedence flip they bring is the spec's "Deliberate changes" item 5). The router-entry
    check, the definitions load, the scoring and the moved/undetermined computation are the
    act's."""
    try:
        ep = _router_entry(reg_of())
    except Exception as e:  # a config file is operator input: any failure to read it is a config error
        return {"error": "config_error", "message": f"{type(e).__name__}: {e}"}
    if ep is None:
        return _no_router_entry()
    try:
        current = definitions.load(store.conn)
    except (sqlite3.Error, db.SchemaError, json.JSONDecodeError) as e:
        return _database_error(e)
    proposed = definitions.Definitions(current.version, document)

    moved: list[dict[str, Any]] = []
    und = {"current": 0, "proposed": 0}
    client = _client()
    try:
        for b, text in briefs:
            try:
                under = {}
                for tag, defs in (("current", current), ("proposed", proposed)):
                    under[tag] = await score(
                        client, ep.decision_url, ep.decision_model, text, defs,
                        timeout_s=ep.decision_timeout_s, max_tokens=ep.decision_max_tokens,
                    )
            except DecisionUnavailable as e:
                return e.to_dict()
            for name in definitions.DIMENSIONS:
                cur, prop = under["current"], under["proposed"]
                frm = None if name in cur.undetermined else cur.values.get(name)
                to = None if name in prop.undetermined else prop.values.get(name)
                if name in cur.undetermined:
                    und["current"] += 1
                if name in prop.undetermined:
                    und["proposed"] += 1
                if frm != to:
                    moved.append({"brief": b, "dimension": name, "from": frm, "to": to})
    finally:
        await client.aclose()
    cells = len(briefs) * len(definitions.DIMENSIONS)
    return {
        "current_version": current.version,
        "moved": moved,
        "undetermined_rate": {
            "current": round(und["current"] / cells, 3),
            "proposed": round(und["proposed"] / cells, 3),
        },
    }


# --- the preflight tool --------------------------------------------------------------------------

async def preflight(store: JobStore, reg_of: Callable[[], Registry],
                    request: dict[str, Any]) -> dict[str, Any]:
    """What dispatch would decide for a brief right now, the tool's whole body after its
    priority check and its pointer read: the config and router-entry checks, the definitions
    load, the ``avoid_job`` lookup AND its ``bad_argument`` answer (the fact comes from the
    store, so the check cannot stay in the tool), the d3 scoring and ``dispatch.decide``.
    ``request`` is ``{"text", "priority", "avoid_job"}`` — the text the tool resolved from
    the caller's file (7.10d), as data."""
    try:
        reg = reg_of()
        ep = next((e for e in reg.endpoints.values() if e.is_router and not e.invalid), None)
    except Exception as e:  # every config failure answers, never raises
        return {"error": "config_error", "message": f"{type(e).__name__}: {e}"}
    if ep is None:
        return _no_router_entry()
    text = request["text"]
    priority = request["priority"]
    avoid_job = request["avoid_job"]
    try:
        defs = definitions.load(store.conn)
        avoided = dispatch.served_id_of(store.conn, avoid_job) if avoid_job is not None else None
    except (sqlite3.Error, db.SchemaError, json.JSONDecodeError) as e:
        return _database_error(e)
    if avoid_job is not None and avoided is None:
        return {"error": "bad_argument",
                "message": f"avoid_job names no job with a recorded model: '{avoid_job}'"}
    client = _client()
    try:
        got = await score(client, ep.decision_url, ep.decision_model, text, defs,
                          timeout_s=ep.decision_timeout_s, max_tokens=ep.decision_max_tokens)
    except DecisionUnavailable as e:
        return e.to_dict()
    finally:
        await client.aclose()
    try:
        view = await dispatch.decide(reg, store.conn, ep, text, got, priority,
                                     avoid_served_id=avoided)
    except (sqlite3.Error, db.SchemaError, json.JSONDecodeError) as e:
        return _database_error(e)
    chosen = view.decision.chosen
    return {
        "scores": got.values,
        "confidences": got.confidences,
        "undetermined": sorted(got.undetermined),
        "truncated": got.truncated,
        "defs_version": got.defs_version,
        "priority": priority,
        "decision": dispatch.decision_dict(view),
        "chosen": ({"endpoint": chosen.row.endpoint_name, "served_id": chosen.row.served_id}
                   if chosen is not None else None),
    }


# --- the scorecard tool -------------------------------------------------------------------------

def _cell_dict(cell) -> dict[str, Any]:
    return {"dimension": cell.dimension, "language": cell.language,
            "estimate": cell.estimate, "count": cell.count,
            "probes_n": cell.probes_n, "jobs_n": cell.jobs_n, "thin": cell.thin,
            "pass_id": cell.pass_id, "defs_version": cell.defs_version}


def _latest_run(conn, row_id: int) -> dict[str, Any] | None:
    """The row's newest run with its tally, so an operator (or a model) can follow a run
    started by the calibrate tool without joining the result table. ``planned`` counts every
    probe the tier carried, the ones planned-skipped before the run opened included; the
    skipped tally counts both those and any probe skipped later."""
    r = conn.execute(
        "SELECT id, tier, status, plan, started, finished FROM calibration_runs"
        " WHERE row_id = ? ORDER BY started DESC, rowid DESC LIMIT 1", (row_id,)).fetchone()
    if r is None:
        return None
    doc = json.loads(r["plan"])
    statuses = [x["status"] for x in conn.execute(
        "SELECT status FROM calibration_results WHERE run_id = ?", (r["id"],))]
    planned_skips = len(doc.get("skipped", []))
    return {"id": r["id"], "tier": r["tier"], "status": r["status"],
            "planned": len(doc.get("probes", [])) + planned_skips,
            "pass": statuses.count("pass"), "fail": statuses.count("fail"),
            "skipped": statuses.count("skipped") + planned_skips,
            "unreliable": statuses.count("unreliable"),
            "started": r["started"], "finished": r["finished"]}


def _history(conn, row_id: int) -> list[dict[str, Any]]:
    out = []
    for p in conn.execute("SELECT id, at FROM scorecard_passes WHERE row_id = ?"
                          " ORDER BY at, rowid", (row_id,)).fetchall():
        out.append({"pass_id": p["id"], "at": p["at"],
                    "cells": [_cell_dict(c) for c in scorecard.cells(conn, row_id, p["id"])]})
    return out


async def scorecard_view(store: JobStore, request: dict[str, Any]) -> dict[str, Any]:
    """The ``scorecard`` tool's one call: the rows, the pass when ``recompute``, the per-row
    assembly. ``request`` is ``{"endpoint", "recompute", "history", "installed", "labels"}`` —
    the endpoint filter, the two flags, and the two facts of the tool's own probe-set file read
    (``calibrate_mod.load_set()`` stays in the tool): ``installed``, the installed set's
    version the notices are told, and ``labels``, the probe labels a recompute runs with (None
    without one)."""
    try:
        conn = store.conn
        installed = request["installed"]
        labels = request["labels"]
        live = scorecard.rows(conn)
        if request["endpoint"] is not None:
            live = [row for row in live if row.endpoint_name == request["endpoint"]]
        if request["recompute"]:
            for row in live:
                scorecard.run_pass(conn, row.id, probes=labels)
        out = []
        for row in live:
            item = {
                "endpoint_name": row.endpoint_name,
                "served_id": row.served_id,
                "archived": bool(row.archived),
                "set_version": row.set_version,
                "speed_factor": row.speed_factor,
                "core_complete": scorecard.core_complete(conn, row.id),
                "notices": scorecard.notices(conn, row.id, installed),
                "facts": row.facts,
                "latest_run": _latest_run(conn, row.id),
                "cells": [_cell_dict(c) for c in scorecard.cells(conn, row.id)],
            }
            if request["history"]:
                item["history"] = _history(conn, row.id)
            out.append(item)
        return {"rows": out}
    except (sqlite3.Error, db.SchemaError) as e:
        return _database_error(e)


# --- the explain tool ---------------------------------------------------------------------------

async def explain(store: JobStore, job_id: str) -> dict[str, Any]:
    """The ``explain`` tool's whole body: the row and the ticket as data, with the ``unknown_job``
    and ``no_ticket`` refusals the tool answered (the act owns the wording: the hub answers its
    own refusals everywhere, as ``job_record`` does, and splitting them would leave the tool
    reading a row shape it has no other use for). The ``routed_by`` JSON parse is pure and rides
    with the reply it builds."""
    try:
        row = store.conn.execute(
            "SELECT j.id, j.status, j.error, j.routed_by, e.name AS endpoint, e.base_url,"
            " m.served_id FROM jobs j LEFT JOIN endpoints e ON e.id = j.endpoint_id"
            " LEFT JOIN models m ON m.id = j.model_id WHERE j.id = ?", (job_id,)).fetchone()
        if row is None:
            return {"error": "unknown_job", "message": f"unknown job '{job_id}'"}
        ticket = dispatch.read_ticket(store.conn, job_id)
    except (sqlite3.Error, db.SchemaError) as e:
        return _database_error(e)
    if ticket is None:
        return {"error": "no_ticket",
                "message": f"job {job_id} was named directly: no routing decision was made"}
    try:
        routed_by = json.loads(row["routed_by"]) if row["routed_by"] is not None else None
    except (TypeError, ValueError):
        routed_by = None
    return {"job_id": job_id, "status": row["status"], "error": row["error"],
            "model": row["served_id"], "endpoint": row["endpoint"], "base_url": row["base_url"],
            "routed_by": routed_by, "ticket": ticket}


# --- the queue tool ------------------------------------------------------------------------------

async def queue_view(store: JobStore, reg_of: Callable[[], Registry],
                     request: dict[str, Any]) -> dict[str, Any]:
    """The ``queue`` tool's view branch: the config's real endpoints (the endpoint filter and
    its ``unknown_endpoint`` refusal are the act's — they read the config), each one's
    ``dispatch.queue_view``. ``request`` is ``{"endpoint": <name or None>}``. The tool keeps
    the drop-first order: a call with ``drop`` never reaches this act."""
    try:
        reg = reg_of()
    except Exception as e:  # a config file is operator input; every failure answers
        return {"error": "config_error", "message": f"{type(e).__name__}: {e}"}
    eps = [e for e in reg.endpoints.values() if not e.is_router]
    endpoint = request["endpoint"]
    if endpoint is not None:
        eps = [e for e in eps if e.name == endpoint]
        if not eps:
            return {"error": "unknown_endpoint", "message": f"no real endpoint named {endpoint!r}"}
    try:
        return {"endpoints": [await dispatch.queue_view(reg, store.conn, e) for e in eps]}
    except (sqlite3.Error, db.SchemaError) as e:
        return _database_error(e)


async def drop(store: JobStore, job_id: str) -> dict[str, Any]:
    """The ``queue`` tool's ``drop`` branch: ``queue_mod.drop`` over the store's connection,
    with the reply the tool answered (``{"dropped", "job_id"}`` — the act owns it whole so a
    database failure answers the same dict shape, as every act's refusal does)."""
    try:
        return {"dropped": router_queue.drop(store.conn, job_id), "job_id": job_id}
    except (sqlite3.Error, db.SchemaError) as e:
        return _database_error(e)


# --- the verdict tool ----------------------------------------------------------------------------

async def job_brief(store: JobStore, job_id: str) -> dict[str, Any]:
    """What the ``verdict`` tool needs before it reads the job's pointer brief (7.10d, design
    review 19): ``{"task", "cwd", "ticketed"}`` for a job in the store's database — any
    server's job, the row — and for an unknown id the same ``unknown_job`` the ``verdict``
    tool answers for one today. The read of the pointer itself stays with the tool: the job's
    directory is not the hub's to walk, and the record may be another process's."""
    try:
        row = store.conn.execute("SELECT task, cwd FROM jobs WHERE id = ?",
                                 (job_id,)).fetchone()
        if row is None:
            return {"error": "unknown_job", "message": f"no job {job_id!r}"}
        ticketed = store.conn.execute("SELECT 1 FROM router_tickets WHERE job_id = ?",
                                      (job_id,)).fetchone() is not None
    except (sqlite3.Error, db.SchemaError) as e:
        return _database_error(e)
    return {"task": row["task"], "cwd": row["cwd"], "ticketed": ticketed}


async def verdict(store: JobStore, reg_of: Callable[[], Registry],
                  request: dict[str, Any]) -> dict[str, Any]:
    """The ``verdict`` tool's body after its probe-set read and the ``job_brief``/pointer
    steps: the config load (every failure answers, as the tool's did), ``feedback.apply_verdict``
    over the store with the brief the tool resolved — ``{"text"}`` or ``{"error"}``, or None
    for a ticketed job without a correction — and the d3 client the tool used to open. The
    request is ``{"job_id", "accepted", "dimensions", "correction", "brief", "set_version"}``
    (``set_version``: the tool's probe-set file read, None when the manifest is malformed)."""
    try:
        reg = reg_of()
    except Exception as e:  # a config file is operator input; every failure answers
        return {"error": "config_error", "message": f"{type(e).__name__}: {e}"}
    client = _client()
    try:
        return await feedback.apply_verdict(store.conn, reg, request["job_id"],
                                            request["accepted"], request["dimensions"],
                                            request["correction"], client=client,
                                            set_version=request["set_version"],
                                            brief=request["brief"])
    except (sqlite3.Error, db.SchemaError, json.JSONDecodeError) as e:
        return _database_error(e)
    finally:
        await client.aclose()