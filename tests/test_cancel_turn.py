"""Story 7.7b, the front: run_agent, cancel_job, the task table and the turn, end to end.

The ``reg`` fixture is ``tests/test_server.py``'s: one endpoint whose probe reports no slots
(one session), a stub relay, and ``launch.run_job`` replaced per test — a recorder where a
session is not needed, a session-like stub (running, then working) where it is. Since 7.7b
a stub must move its job to ``running`` before it suspends, as run_job does
(runner.py:345-348): a task that ends while its job is still queued is now a settle
(``hub.turn_over``'s net), so a do-nothing stub ends its job at the handover.
"""

import asyncio
import time

import pytest

from localagents import server
from localagents.registry import Defaults, Endpoint, Registry
from localagents.router import dispatch
from localagents.hub import boot
from localagents import launch

SERVING = {"first": ["default-model"]}


@pytest.fixture
def reg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    endpoints = {n: Endpoint(name=n, base_url=f"http://{n}:8080", backend="llama.cpp") for n in SERVING}
    r = Registry(path=None, endpoints=endpoints, defaults=Defaults(), raw={}, local={})

    async def probe(self, ep):
        return {"up": True, "models": SERVING[ep.name]}

    async def no_run(*a, **kw):
        return None

    async def no_start():
        return 0

    monkeypatch.setattr(Registry, "probe", probe)
    monkeypatch.setattr(boot, "_reg", lambda: r)
    monkeypatch.setattr(launch, "run_job", no_run)
    monkeypatch.setattr(boot.shim, "start", no_start)
    return r


def session_like(seen=None):
    """A stub session that behaves as run_job does up to its long haul: ``begin`` wrote
    ``running`` before the first suspension (7.9b), then working until the loop closes it.
    ``seen`` records entries."""
    async def run(grant, acts):
        job = boot.store.get(grant["job"]["id"])
        job.status, job.started_at = "running", time.time()
        job.changed()
        if seen is not None:
            seen.append(job.id)
        await asyncio.sleep(30)
    return run


async def until(pred, tries=100, step=0.02):
    for _ in range(tries):
        if pred():
            return True
        await asyncio.sleep(step)
    return False


def test_cancel_right_after_run_agent_drops_the_admitted_job_before_its_first_step(reg, tmp_path, monkeypatch):
    """The step-4 case the design's first deliberate change speaks to, through the tools: the
    job admitted at submit whose task has not run a line yet (cancel_job is called in the
    same coroutine run_agent returned into, so the task has had no step). The cancel drops
    it there and then — dropped, `cancelled while queued`, started_at null, its queue entry
    gone — run_job was never called, and the freed row admits the next job at its submit."""
    started = []

    async def record_run(grant, acts):  # 7.9b: the grant first, then the acts
        started.append(grant["job"]["id"])

    monkeypatch.setattr(launch, "run_job", record_run)

    async def go():
        out = await server.run_agent(task="t", model="default-model", cwd=str(tmp_path))
        job = boot.store.get(out["id"])
        reply = await server.cancel_job(job.id)  # same coroutine: the task never had a step
        second = await server.run_agent(task="second", model="default-model", cwd=str(tmp_path))
        second_entry = boot.store.conn.execute(
            "SELECT admitted FROM queue_entries WHERE job_id = ?", (second["id"],)).fetchone()
        gone = boot.store.conn.execute(
            "SELECT 1 FROM queue_entries WHERE job_id = ?", (out["id"],)).fetchone()
        return out, reply, job, started[:], gone, second_entry

    out, reply, job, started_after, gone, second_entry = asyncio.run(go())
    assert (reply["status"], reply["error"], reply["started_at"]) == (
        "dropped", "cancelled while queued", None)
    assert reply["id"] == out["id"] and "note" not in reply
    assert job.settled and job._turn == "ended"
    assert started_after == []  # run_job was never called
    assert gone is None  # its queue entry is gone
    assert second_entry is not None and second_entry["admitted"] is not None


def test_cancel_of_a_queued_job_drops_it_ends_its_task_and_leaves_the_holder(reg, tmp_path, monkeypatch):
    """The second job on the one-session endpoint: dropped, `cancelled while queued`, its
    task ends at the wake cancel gives it, and the holder — running its session — is
    untouched: not cancelled, not settled, still holding the row's session."""
    monkeypatch.setattr(launch, "run_job", session_like())

    async def go():
        first = await server.run_agent(task="a", model="default-model", cwd=str(tmp_path))
        queued = await server.run_agent(task="b", model="default-model", cwd=str(tmp_path))
        qjob = boot.store.get(queued["id"])
        qtask = launch._tasks[queued["id"]]
        assert await until(lambda: qjob._turn == "waiting")  # inside the wait_turn loop
        reply = await server.cancel_job(queued["id"])
        await asyncio.wait_for(qtask, 2)  # its task ends (the loop leaves on the settle)
        h = boot.store.get(first["id"])
        return reply, qjob, h

    reply, qjob, holder = asyncio.run(go())
    assert (reply["status"], reply["error"], reply["started_at"]) == (
        "dropped", "cancelled while queued", None)
    assert qjob.settled and qjob._turn == "ended"
    assert holder.status == "running" and not holder.settled and not holder._cancel_requested


def test_cancel_of_a_running_job_reaches_its_task_and_returns_the_settled_record(reg, tmp_path, monkeypatch):
    """A running job: the reply says session, the front's task.cancel lands — the recorder
    sees the CancelledError and ends its job as run_job does — and the reply is the settled
    record itself, no note."""
    saw_cancel = []

    async def session_that_feels_the_cancel(grant, acts):
        job = boot.store.get(grant["job"]["id"])
        job.status, job.started_at = "running", time.time()
        job.changed()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            saw_cancel.append(job.id)
            job.status, job.error, job.finished_at = "cancelled", "cancelled", time.time()
            job._done.set()
            job.changed()

    monkeypatch.setattr(launch, "run_job", session_that_feels_the_cancel)

    async def go():
        out = await server.run_agent(task="a", model="default-model", cwd=str(tmp_path))
        job = boot.store.get(out["id"])
        assert await until(lambda: job.status == "running")
        reply = await server.cancel_job(job.id)
        return reply, job

    reply, job = asyncio.run(go())
    assert saw_cancel == [job.id]  # the recorder saw the CancelledError (task.cancelling ≥ 1)
    assert reply["id"] == job.id and reply["status"] == "cancelled"
    assert "note" not in reply  # the settle came; the record is final


def test_cancel_while_the_finally_is_running_leaves_the_task_alone(reg, tmp_path, monkeypatch):
    """A job whose session is done and whose finally is still finishing (the recorder sets
    the final status as run_job does, then awaits in its finally): done, not running —
    cancel_job answers session false and does not cancel the task; it waits the settle hold
    and returns the finished record."""

    async def session_with_slow_finally(grant, acts, hold=None):
        job = boot.store.get(grant["job"]["id"])
        job.status, job.started_at = "running", time.time()
        job.changed()
        await asyncio.sleep(0.05)  # the session itself
        # what run_job does before its finally: the status turns terminal, the row follows,
        # the settle event comes last, after the finally's awaits
        job.status, job.finished_at = "succeeded", time.time()
        job.changed()
        await hold.wait()
        job._done.set()
        job.changed()

    hold = {}

    def stub(grant, acts):
        return session_with_slow_finally(grant, acts, hold=hold.setdefault("rel", asyncio.Event()))

    monkeypatch.setattr(launch, "run_job", stub)

    async def go():
        out = await server.run_agent(task="a", model="default-model", cwd=str(tmp_path))
        job = boot.store.get(out["id"])
        task = launch._tasks[job.id]
        assert await until(lambda: job.done and not job.settled)  # the finally is working
        c = asyncio.create_task(server.cancel_job(job.id))
        await asyncio.sleep(0.15)  # cancel_job has answered and is in the settle hold
        cancelling = task.cancelling()
        mark = job._cancel_requested
        hold["rel"].set()
        reply = await c
        return reply, cancelling, mark

    reply, cancelling, mark = asyncio.run(go())
    assert cancelling == 0  # the front left the task alone
    assert not mark  # a done job was never asked to cancel
    assert reply["status"] == "succeeded" and "note" not in reply


def test_a_task_cancelled_before_its_first_step_nets_its_job_and_wakes_the_queue(reg, tmp_path, monkeypatch):
    """Deliberate change 1 and 2 through the front: a task cancelled by something other than
    cancel_job before its first step settles its job in memory as `server exited while
    queued` (where the job used to stay `queued` with a dead task, its row left for the
    stale-owner rule) — and the queue wakes for it, where nothing used to wake."""
    monkeypatch.setattr(launch, "run_job", session_like())

    async def go():
        await server.run_agent(task="h", model="default-model", cwd=str(tmp_path))  # holds the session
        jobb = await server.run_agent(task="b", model="default-model", cwd=str(tmp_path))
        b = boot.store.get(jobb["id"])
        assert await until(lambda: b._turn == "waiting")  # job b is inside its wait_turn loop
        wakers = list(dispatch._WAKERS)  # that loop's wake events (its own among them)
        assert wakers and not any(e.is_set() for e in wakers)
        jobc = await server.run_agent(task="c", model="default-model", cwd=str(tmp_path))
        launch._tasks[jobc["id"]].cancel()  # before its first step, by anything but cancel_job
        # Two bare yields, not one and not a timer: the first pass runs the unstarted task's
        # step (the cancel lands there, which schedules the done callback), the second runs
        # turn_over before we look, and the woken loop's own step is queued after ours — a
        # timed sleep would let it clear the event before the snapshot.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        c = boot.store.get(jobc["id"])
        row = boot.store.conn.execute("SELECT status FROM jobs WHERE id = ?",
                                        (jobc["id"],)).fetchone()
        woke = any(e.is_set() for e in wakers)
        return c, row, woke

    c, row, woke = asyncio.run(go())
    assert (c.status, c.error) == ("dropped", dispatch.SERVER_EXITED_WHILE_QUEUED)
    assert c.settled and c._turn == "ended"
    assert row["status"] == "queued"  # the row is not this exit's to write
    assert woke  # the waiting loop wakes for it, where today nothing did


def test_cancel_job_of_unknown_and_another_servers_job_answer_as_before(reg, tmp_path):
    async def go():
        unknown = await server.cancel_job("no-such-id")
        prev = boot.store.new(task="t", model="default-model", endpoint="first",
                                base_url="http://first:8080", backend="llama.cpp", host="local",
                                cwd=str(tmp_path), run_cwd=str(tmp_path), isolation="none")
        del boot.store.jobs[prev.id]  # the row is all another server's job leaves here
        foreign = await server.cancel_job(prev.id)
        return unknown, foreign

    unknown, foreign = asyncio.run(go())
    assert unknown["error"] == "unknown_job" and "no-such-id" in unknown["message"]
    assert foreign["error"] == "foreign_job" and "another localagents server" in foreign["message"]


def test_a_cancel_interrupts_the_wake_its_job_is_in_the_middle_of(reg, tmp_path, monkeypatch):
    """Coordinator's read of 7.7b: a waiting job's wake suspends (probes, the stall scan). A
    cancel that lands there used to cancel the task, so the wake went no further. It must
    still stop there: a wake that ran on after the drop could admit or divert a dropped job
    and hand the front a session for it."""
    monkeypatch.setattr(launch, "run_job", session_like())
    in_wake, release, admits = asyncio.Event(), asyncio.Event(), []
    real_admit = dispatch.try_admit_now

    async def held_scan(*a, **kw):
        in_wake.set()
        await release.wait()

    def counted(conn, job, facts, now, **kw):
        admits.append(job.id)
        return real_admit(conn, job, facts, now, **kw)

    async def go():
        await server.run_agent(task="a", model="default-model", cwd=str(tmp_path))
        queued = await server.run_agent(task="b", model="default-model", cwd=str(tmp_path))
        qjob, qtask = boot.store.get(queued["id"]), launch._tasks[queued["id"]]
        assert await until(lambda: qjob._turn == "waiting")
        monkeypatch.setattr(dispatch, "stall_scan", held_scan)
        monkeypatch.setattr(dispatch, "try_admit_now", counted)
        dispatch.notify()
        await asyncio.wait_for(in_wake.wait(), 2)  # b's wake is suspended in its scan
        reply = await server.cancel_job(queued["id"])
        release.set()
        await asyncio.wait_for(qtask, 2)
        return reply, qjob

    reply, qjob = asyncio.run(go())
    assert (reply["status"], reply["error"]) == ("dropped", "cancelled while queued")
    assert qjob._turn == "ended" and qjob.id not in admits  # the wake went no further
