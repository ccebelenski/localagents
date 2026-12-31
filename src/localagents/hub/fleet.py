"""The bodies of the fleet and config acts (Epic 7, story 7.6).

The hub's view of the fleet (what ``list_models`` built before this moved) and the config's
one read-modify-write. Like every hub module this may import the store side freely; the job
side reaches it only through the hub (the boundary test, 1). The ``Hub`` methods are thin
calls into here; ``server.py`` keeps only the reply's keys that are the front's own facts
(``server_cwd``: this process's directory) and the front's own text (``GUIDANCE``)."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from typing import Any, Callable

import httpx

from .. import db
from .. import sampling as sampler
from . import calibration_state, look, record
from ..jobs import JobStore
from ..probeset import load_set  # shared (7.10e build 3): safe at top, probeset imports nothing of the package
from ..registry import ModelUnavailable, Registry, local_path, update_local
from ..router import dispatch
from ..router import queue as router_queue
from ..router import scorecard
from ..shim import _apply_levers


async def _exposed_endpoints(reg: Registry, conn: sqlite3.Connection, probes: dict[str, dict],
                             now: float) -> tuple[dict[str, dict], dict[str, dict]]:
    """Router 14a (design §7 "Exposed", "Accepted"): every real endpoint's admission facts as
    the queue reads them, from the probes already taken (no second probe, nothing inside a
    transaction), and the declared pools. Per endpoint: ``sessions`` (capacity, ours, foreign;
    the capacity model of its first served id), ``queue`` (the waiting entries and the head's
    priority), ``predicted_speed`` (the curve at the session a new job would be, ours + foreign
    + 1; None when the endpoint is down and no session can start), ``curve_state`` and
    ``pool`` with ``pool_sessions`` when the pool is declared. A pool's ``used`` is the sum
    over its members of ours plus foreign, the count its cap is compared with."""
    per: dict[str, dict] = {}
    used: dict[str, int] = {}
    for n, e in reg.endpoints.items():
        if e.is_router:
            continue
        probe = probes[n]
        served = (probe.get("models") or [""])[0]
        f = await dispatch.endpoint_facts(reg, conn, e, served, now, probes=probes)
        cap = f.capacity
        foreign = max(0, cap.requests_running - f.ours)
        waiting = router_queue.waiting(conn, f.endpoint_id, now) if f.endpoint_id is not None else []
        per[n] = {
            "sessions": {"capacity": cap.sessions_capacity, "ours": f.ours, "foreign": foreign},
            "queue": {"count": len(waiting),
                      "head_priority": (dispatch.queue_priority(waiting[0]["priority_rank"])
                                        if waiting else None)},
            "predicted_speed": (round(cap.curve.predict(f.ours + foreign + 1), 3)
                                if probe.get("up") else None),
            "curve_state": {"state": cap.curve.state, "points": cap.curve.n,
                            "measured": sorted(cap.curve.measured),
                            "holds_from": cap.curve.first_hold()},
            "pool": f.pool,
        }
        if f.pool is not None:
            used[f.pool] = used.get(f.pool, 0) + f.ours + foreign
    pools = {name: {"cap": spec["max_concurrent"],
                    "members": [m.name for m in reg.pool_members(name)],
                    "used": used.get(name, 0)}
             for name, spec in reg.pools.items()}
    for d in per.values():
        if d["pool"] is not None:
            d["pool_sessions"] = {"cap": pools[d["pool"]]["cap"], "used": pools[d["pool"]]["used"]}
    return per, pools


def installed_set_version() -> tuple[str | None, str | None]:
    """The installed probe set's version and None, or None and the sentence saying why it could
    not be read. The manifest is operator input: named, never raised."""
    try:
        return load_set().version, None
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"


def _exposed_router(conn: sqlite3.Connection, pools: dict[str, dict], installed: str | None,
                    set_error: str | None) -> dict[str, Any]:
    """Router 14a (design §4, §8 "Notices, not triggers"): the router entry's scorecard facts.
    ``calibrated_rows`` are the live rows with a complete core run; ``notices`` the rows whose
    notices are not empty, each with them; ``pools`` every declared pool. A probe set that
    cannot be read is named as ``probe_set_error``: the set-upgrade notice needs its version,
    so the listing says it could not look rather than reading as no notice."""
    out: dict[str, Any] = {}
    if set_error is not None:
        out["probe_set_error"] = set_error
    live = scorecard.rows(conn)
    out["calibrated_rows"] = [{"endpoint": r.endpoint_name, "served_id": r.served_id}
                              for r in live if scorecard.core_complete(conn, r.id)]
    notices = []
    for r in live:
        got = scorecard.notices(conn, r.id, installed)
        if got:
            notices.append({"endpoint": r.endpoint_name, "served_id": r.served_id, "notices": got})
    out["notices"] = notices
    out["pools"] = pools
    return out


async def fleet_view(store: JobStore, reg: Registry) -> dict[str, Any]:
    """The whole of ``list_models`` of before this moved, minus the two keys that are the
    front's own (its ``server_cwd``, its ``guidance`` — see ``server.list_models``): probes,
    the fleet's window span, the queue's and scorecard's facts over the store, per endpoint the
    config entry spread with its probe and (for a real one) the sampler defaults, the
    exposed facts and each served model's calibration state, for a router entry the scorecard
    facts. A database failure leaves the facts out and says so as ``facts_error``; the live
    listing stands (router 14a). Returns
    ``{"config", "default_model", "endpoints"}`` plus ``facts_error`` when set."""
    probes = await reg.probe_all()
    # the fleet's window span over the real endpoints' probed windows; [] when none answered
    windows = [
        w
        for n, e in reg.endpoints.items()
        if not e.is_router
        for w in (probes[n].get("context") or {}).values()
    ]
    context_range = [min(windows), max(windows)] if windows else []
    # router 14a: the queue's facts, read after every probe; a database failure leaves them out
    # and says so, and the live listing stands
    facts_error = None
    exposed: dict[str, dict] = {}
    router_facts: dict[str, Any] = {}
    recent: dict[tuple[str, str], dict] = {}
    calibrations: dict[tuple[str, str], dict] = {}
    now = time.time()
    try:
        conn = store.conn
        exposed, pools = await _exposed_endpoints(reg, conn, probes, now)
        installed, set_error = installed_set_version()
        router_facts = _exposed_router(conn, pools, installed, set_error)
        recent = record.records(conn, now)
        calibrations = calibration_state.states(conn, installed, now)
    except (sqlite3.Error, db.SchemaError, OSError) as e:  # OSError: its directory cannot be made
        exposed, router_facts, recent = {}, {}, {}
        facts_error = f"{type(e).__name__}: {e}"
    endpoints = {}
    for n, e in reg.endpoints.items():
        d = {"base_url": e.url, "backend": e.backend, "host": e.host, "notes": e.notes, **probes[n]}
        if e.is_router:
            d["router"] = True
            d["context_range"] = context_range
            d.update(router_facts)
        else:
            d.update(exposed.get(n, {}))
            defaults = {m: v for m in probes[n].get("models") or []
                        if (v := sampler.defaults_for(reg.sampling, n, m))}
            if defaults:
                d["sampling"] = defaults
            # `backend_sampling` (the server's own defaults, from the probe) is already in d
            if facts_error is None and probes[n].get("up"):
                d["record"] = {m: recent.get((n, m), {"jobs": 0})
                               for m in probes[n].get("models") or []}
                d["calibration"] = {m: calibration_state.of(calibrations, n, m)
                                    for m in probes[n].get("models") or []}
        endpoints[n] = d
    out: dict[str, Any] = {"config": str(reg.path), "default_model": reg.defaults.model,
                           "endpoints": endpoints}
    if facts_error is not None:
        out["facts_error"] = facts_error
    return out


def free_and_queued(entry: dict) -> tuple[int | None, int | None]:
    """One endpoint entry's free slots and our queue's waiting count, each None when the view
    carries no fact for it: the one computation behind the short listing and the terminal's
    (``fleet_list.py``)."""
    sessions = entry.get("sessions")
    queue = entry.get("queue")
    free = (max(0, sessions["capacity"] - sessions["ours"] - sessions["foreign"])
            if sessions is not None else None)
    return free, queue.get("count") if isinstance(queue, dict) else None


def brief(view: dict) -> dict[str, Any]:
    """The short listing, derived from a full ``fleet_view`` dict and read nowhere else: one
    entry per served id of each real endpoint that is up, in config order, with its context
    window, free slots, queue count, recent record and calibration state (when the view carries
    them); plus the down endpoints' names and ``facts_error`` when the view has it. A router
    entry appears in neither list."""
    up, down = look.real_and_down(view)
    models: list[dict[str, Any]] = []
    for name, entry in up:
        free, queued = free_and_queued(entry)
        context = entry.get("context") or {}
        rec = entry.get("record") if isinstance(entry.get("record"), dict) else None
        for served in entry.get("models") or []:
            item = {"endpoint": name, "model": served, "context": context.get(served),
                    "free": free, "queued": queued}
            if rec is not None and served in rec:
                item["record"] = rec[served]
            if served in (entry.get("calibration") or {}):
                item["calibration"] = entry["calibration"][served]
            models.append(item)
    out: dict[str, Any] = {"models": models, "down": down}
    if "facts_error" in view:
        out["facts_error"] = view["facts_error"]
    return out


async def endpoint_load(reg_of: Callable[[], Registry], name: str) -> dict[str, Any]:
    """One endpoint's liveness and load facts: the config's entry by name and one ``reg.probe``
    (story 7.10e build 2). The calibration runner's foreign-load guard samples one endpoint
    every ``FOREIGN_LOAD_SAMPLE_S`` for the whole life of a probe's wait, and ``fleet_view``
    would answer it at the cost of probing every endpoint and re-reading the config, the
    queue, the scorecard and the manifest (design review E9); this is the one endpoint's read,
    and the reply carries the fields the guard reads under the probe dict's own key names,
    and ``router``: whether the entry is the router's own (the ``--recompute`` command's check).
    An unknown name is the ``unknown_endpoint`` refusal shape the config acts answer with, and
    a config that cannot be read the ``config_error`` one."""
    try:
        reg = reg_of()
    except Exception as e:  # a config file is operator input; every failure answers
        return {"error": "config_error", "message": f"{type(e).__name__}: {e}"}
    ep = reg.endpoints.get(name)
    if ep is None:
        return {"error": "unknown_endpoint", "message": f"no endpoint named {name!r}"}
    live = await reg.probe(ep)
    return {"up": live.get("up"), "load": live.get("load"), "slots": live.get("slots"),
            "router": ep.is_router}


async def register_endpoint(reg_of: Callable[[], Registry], name: str, base_url: str,
                            backend: str, host: str, notes: str) -> dict[str, Any]:
    """The whole of ``register_endpoint`` of before this moved: today's edit of
    ``reg.local`` goes through ``registry.update_local`` — the fresh load, the edit and the
    save happen inside the lock, so a concurrent config act cannot lose either one — and
    then the one endpoint is probed, after the lock, as the probes are outside every
    transaction. ``reg_of`` is the hub's config callable, read at call time as the tool read
    ``_reg()``; the reply is the tool's own, unchanged."""

    def mutate(local: dict[str, Any]) -> None:
        local.setdefault("endpoints", {})[name] = {
            k: v for k, v in dict(base_url=base_url, backend=backend, host=host, notes=notes).items() if v
        }

    reg = reg_of()
    update_local(reg.path, mutate)
    reg = reg_of()
    probe = await reg.probe(reg.endpoints[name])
    return {"ok": True, "endpoint": name, "probe": probe, "config": str(local_path(reg.path))}


async def set_sampling(reg_of: Callable[[], Registry], endpoint: str, model: str,
                       sampling: dict[str, Any] | None) -> dict[str, Any]:
    """The whole of ``set_sampling`` of before this moved, its four ``bad_argument`` checks
    included (two need the config, so the tool's checks stay in one place, with the edit
    they guard); the checks run before the lock, on the registry read at the top, as today.
    The edit of ``reg.local`` — the ``block``/``entries`` lines, moved verbatim — goes
    through ``registry.update_local`` (the lock, the fresh load, the atomic save); the
    probing of the scope and the ``effective`` answer follow it, outside the lock. The
    reply is the tool's own, unchanged."""
    reg = reg_of()
    if endpoint != "*":
        ep = reg.endpoints.get(endpoint)
        if ep is None:
            return {"error": "bad_argument", "message": f"no endpoint '{endpoint}' in the config "
                    f"(one of {', '.join(sorted(reg.endpoints))}, or '*')"}
        if ep.is_router:
            return {"error": "bad_argument", "message": f"'{endpoint}' is a router entry and serves no "
                    "model; set the defaults on the real endpoints (or '*')"}
    if not isinstance(model, str) or not model:
        return {"error": "bad_argument", "message": "model must be a served id, a glob or '*'"}
    if sampling is not None and (bad := sampler.check(sampling)):
        return {"error": "bad_argument", "message": "; ".join(bad)}

    def mutate(local: dict[str, Any]) -> None:
        block = local.get("sampling")
        block = block if isinstance(block, dict) else {}
        entries = block.get(endpoint)
        entries = entries if isinstance(entries, dict) else {}
        if sampling is None:
            entries.pop(model, None)
        else:
            entries[model] = dict(sampling)
        if entries:
            block[endpoint] = entries
        else:
            block.pop(endpoint, None)
        if block:
            local["sampling"] = block
        else:
            local.pop("sampling", None)

    update_local(reg.path, mutate)

    reg = reg_of()
    scope = [e for e in reg.real_endpoints() if endpoint in ("*", e.name)]
    probes = await asyncio.gather(*(reg.probe(e) for e in scope))
    effective = {
        e.name: {m: sampler.defaults_for(reg.sampling, e.name, m) for m in (p.get("models") or [])}
        for e, p in zip(scope, probes)
    }
    return {"ok": True, "endpoint": endpoint, "model": model, "entry": sampling,
            "effective": effective, "config": str(local_path(reg.path))}


async def complete(reg_of: Callable[[], Registry], request: dict[str, Any]) -> dict[str, Any]:
    """One-shot completion: the whole of ``local_complete`` from its ``reg = _reg()`` line on,
    of before this moved — resolve, body, levers, headers, the POST, the three
    ``backend_error`` shapes, the reply. The front kept the argument checks that need no
    config and folded ``temperature`` into ``sampling`` (the request's ``sampling`` is the
    merged ``call`` dict or None); after this story ``server.py`` holds no endpoint URL and
    no auth header on this path. The request: ``prompt``, ``model``, ``endpoint``,
    ``system``, ``max_tokens``, ``effort``, ``sampling``."""
    reg = reg_of()
    try:
        # real_only: this posts to /v1/messages itself, and a router entry serves no such
        # route — the routing layer is a run_agent story, not a one-shot.
        res = await reg.resolve(model=request["model"], endpoint=request["endpoint"], real_only=True)
    except ModelUnavailable as e:
        return e.to_dict()
    body: dict[str, Any] = {
        "model": res.served_model,
        "max_tokens": request["max_tokens"],
        "messages": [{"role": "user", "content": request["prompt"]}],
    }
    if request["system"]:
        body["system"] = request["system"]
    resolved = sampler.resolve(reg.sampling, res.endpoint.name, res.served_model, request["sampling"])
    _apply_levers(body, {"effort": request["effort"], "sampling": resolved}, messages_api=True)
    headers = {**res.endpoint.auth_headers(), "anthropic-version": "2023-06-01"}
    try:
        async with httpx.AsyncClient(timeout=reg.defaults.timeout_s) as c:
            r = await c.post(f"{res.endpoint.url}/v1/messages", json=body, headers=headers)
    except httpx.HTTPError as e:
        return {
            "error": "backend_error", "endpoint": res.endpoint.name, "base_url": res.endpoint.url,
            "message": f"{type(e).__name__}: {e}",
        }
    if r.status_code != 200:
        return {"error": "backend_error", "status": r.status_code, "body": r.text[:2000]}
    try:
        data = r.json()
    except ValueError:
        return {"error": "backend_error", "status": r.status_code, "body": r.text[:2000], "message": "response was not JSON"}
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    return {
        "model": res.served_model,
        "endpoint": res.endpoint.name,
        "text": text,
        "stop_reason": data.get("stop_reason"),
        "usage": data.get("usage"),
        **({"sampling": resolved} if resolved else {}),
    }
