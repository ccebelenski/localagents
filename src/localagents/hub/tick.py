"""The hub's own tick (Epic 7, story 7.5): one tick of periodic work over the store.

Everything ``server._sample_tick`` did AFTER its heartbeat lives here — the load sample into
``endpoint_load``, the stall scan, the repair of this process's settled drops. The heartbeat
went the other way: it belongs to the session, and the ``beat`` act is where it lives now.
The loop around one tick (``except Exception: pass``, sleep ``LOAD_SAMPLE_S``) is the hub's
(``Hub._tick_forever``), started by ``beat``; tests call exactly one ``tick_once``.

Like every hub module this may import the store side freely; the job side reaches it only
through the hub (the boundary test, 1)."""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import time

from .. import db, status
from ..jobs import JobStore, prune
from ..registry import Registry
from ..router import dispatch
from ..router import queue as router_queue
from ..router.capacity import from_probe, prior_curve

# the tick's period, moved with it from server.py (server's beat loop imports the name, and
# the smoke suite patches it on the server module for the smoke's own heartbeat loop)
LOAD_SAMPLE_S = 10.0
# Retention is counted in days, so the sweep of the job directories runs on the first tick and
# then once in this many seconds, never on every tick: it lists and stats every job directory.
PRUNE_EVERY_S = 3600.0
_pruned_at: float | None = None  # time.monotonic() of the last sweep that was started


async def tick_once(store: JobStore, reg: Registry) -> None:
    """One sampler tick (fold 2): probe the endpoints of RUNNING sessions only — a queued job
    is not a running session, its endpoint is probed by its own admission wake, not here — and
    write each one's sample to endpoint_load (``_load_sample``: the session capacity, live
    requests, the server's queue depth and our sessions; idle servers write no load rows: old
    ones age out by ``updated``); run the stall scan here (§7 "Stalled sessions": once per stall
    episode, nothing cancelled), independent of the queue, so a stalled session is flagged
    even while nothing is queued behind it; and repair this process's settled jobs whose drop
    write failed at the drop, before the phantom queue entry blocks its endpoint for good.

    The heartbeat this function used to open with is the session act ``beat`` now, so one tick
    of the hub does the same work on the same schedule and nothing else; a failure anywhere
    here still never takes the server down (``Hub._tick_forever`` swallows it, as the sampler's
    loop always did)."""
    running = [j for j in store.jobs.values() if j.status == "running"]
    if running:
        loads: dict[str, str] = {}
        for name in dict.fromkeys(j.endpoint for j in running):
            ep = reg.endpoints.get(name)
            if ep is None:
                continue
            probe = await reg.probe(ep)
            mine = [j for j in running if j.endpoint == name]
            try:
                loads[name] = _load_sample(store, ep, probe, [j.model for j in mine],
                                           next((j.endpoint_id for j in mine if j.endpoint_id is not None), None))
            except Exception:  # noqa: BLE001 -- a probe value from_probe cannot read (or a locked
                continue       # read) writes no sample: the line shows no capacity, and the stall
                               # scan and the drop repair below still run this tick
        store.record_endpoint_load(loads)
    await dispatch.stall_scan(store, store.conn, reg, time.time())
    _repair_settled_drops(store)
    await _prune_if_due(reg)


async def _prune_if_due(reg: Registry) -> None:
    """Retention (spec design review 5): the job-directory prune came here in 7.7c, where
    run_job's finally did it after every job (it read the config, which the job side may no
    longer). The same tolerance as at startup: directories that cannot be read cost the
    prune, never the tick (and the loop swallows whatever else a prune may raise). The time
    is taken before the sweep, so a sweep that fails is tried again in an hour, not at
    every tick."""
    global _pruned_at
    now = time.monotonic()
    if _pruned_at is not None and now - _pruned_at < PRUNE_EVERY_S:
        return
    _pruned_at = now
    try:
        await asyncio.to_thread(prune, reg.defaults.job_retention_days)
    except OSError:
        pass


def _load_sample(store: JobStore, ep, probe: dict, served_ids: list[str], endpoint_id: int | None) -> str:
    """One endpoint's endpoint_load text (status-sessions; ``status.load_sample``): the
    session capacity admission gates on (``capacity.from_probe``, the entry's max_concurrent
    applied; a pooled model's count depends on its window, so with several served ids running
    here the smallest, never the largest), None when the probe could not see the endpoint (a
    read that could not see never says free); the live requests ``from_probe`` reads; the
    server's own queue depth; and our admitted sessions now (``queue.occupancy``), so the
    status line's foreign count is this tick's ``Capacity.admits`` arithmetic."""
    caps = [from_probe(ep, probe, sid, prior_curve("other")) for sid in dict.fromkeys(served_ids)]
    up = bool(probe.get("up")) and bool(caps)
    sessions = min(c.sessions_capacity for c in caps) if up else None
    running = caps[0].requests_running if up else 0
    waiting = (probe.get("load") or {}).get("requests_waiting") if up else 0
    ours = router_queue.occupancy(store.conn, [endpoint_id], time.time()) if endpoint_id is not None else 0
    return status.load_sample(sessions, running, int(waiting or 0), ours)


def _repair_settled_drops(store: JobStore) -> None:
    """Fold 2 (Task 12 review, probe 4B): a drop whose writes failed (a locked database at
    the moment of the drop) settled the job `dropped` in memory and told the caller so, but
    left the row `queued` and the queue entry alive — a phantom that heads its endpoint's
    queue and blocks every later entry, capacity freed or not. This process repairs its own
    settled jobs: every job it holds that is `dropped` and settled in memory but whose row
    still reads `queued` (or still has a queue entry) gets its `mark_dropped` retried with
    the error it settled with. A foreign job is the other server's (or a restart's) to
    repair; the retry never raises — the next tick tries again."""
    conn = store.conn
    for j in list(store.jobs.values()):
        if j.status != "dropped" or not j.settled or j._conn is None:
            continue
        try:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (j.id,)).fetchone()
            entry = conn.execute("SELECT 1 FROM queue_entries WHERE job_id = ?",
                                 (j.id,)).fetchone()
        except (sqlite3.Error, db.SchemaError):  # the database is having its own bad day
            continue
        if row is None or (row["status"] != "queued" and entry is None):
            continue  # no phantom: the drop's writes landed, or another process ended the row
        try:
            router_queue.mark_dropped(conn, j.id, j.error or "dropped", time.time())
            j._log_safe(f"[queue-repair] retried the failed drop: {j.error or 'dropped'}")
            dispatch.notify()  # a blocked head may have freed: the waiting loops wake now
        except Exception as e:  # noqa: BLE001 -- the tick must not die on a locked database
            j._log_safe(f"[queue-repair] retry failed: {type(e).__name__}: {e}")
