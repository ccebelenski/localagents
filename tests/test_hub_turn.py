"""Story 7.7b: ``wait_turn``, ``cancel``, ``turn_over`` and the one settle.

The store side of the fixtures is ``tests/test_hub_submit.py``'s: a real ``JobStore`` on the
test's own redirected database (conftest), a registry whose probes answer from a dict, a relay
that counts starts and binds nothing — a one-session endpoint (``reg.slots = 1``) is how a
job gets queued here. The acts are called through ``Hub`` as the front calls them, under the
data check (``CHECK_DATA`` is on for the whole suite)."""

import asyncio
import sqlite3
import time
from types import SimpleNamespace

import pytest

from localagents import jobs
from localagents.hub.core import Hub
from localagents.registry import Endpoint, Resolution
from localagents.router import dispatch


class FakeReg:
    """``test_hub_submit.FakeReg``: the endpoints map, the defaults the submit act reads, and
    a probe whose ``slots.total`` is the capacity the admission reads."""

    def __init__(self, endpoints: dict, served: str = "served-model", slots: int = 2):
        self.endpoints = endpoints
        self.served = served
        self.slots = slots
        self.defaults = SimpleNamespace(
            dump_requests=False, log_events=False, harness="claude-code", background_tasks=True,
            model=None, permission_mode="acceptEdits", allowed_tools=[], disallowed_tools=[],
            max_turns=60, system_prompt_append=None, setting_sources=["user", "project"],
            timeout_s=1800, bash_timeout_s=600, bash_max_timeout_s=1800,
            probe_timeout_s=1.0, job_retention_days=0)
        self.pools: dict = {}
        self.sampling: dict = {}

    async def resolve(self, model=None, endpoint=None):
        ep = self.endpoints[endpoint or "e"]
        return Resolution(ep, self.served)

    async def probe(self, ep):
        return {"up": True, "models": [self.served], "context": {self.served: 131_072},
                "slots": {"total": self.slots, "busy": 0}}

    def pool_members(self, name):
        return []


class FakeShim:
    """The relay as the acts know it: startable, never bound. Port 0 keeps submit's port record
    out of these tests; base_url_for is what wait_turn puts in the grant's relay_url."""

    def __init__(self):
        self.starts = 0
        self.port = 0

    async def start(self):
        self.starts += 1
        return 0

    def base_url_for(self, job_id):
        return f"http://relay.test/job/{job_id}"


def _req(**kw):
    out = {"task": "the brief", "cwd": "/tmp"}
    out.update(kw)
    return out


@pytest.fixture
def env(monkeypatch):
    """store + FakeReg + FakeShim over the test's own database (conftest redirects state),
    one endpoint; ``env.slots = 1`` with two submits puts the second in the queue."""
    store = jobs.JobStore()
    ep = Endpoint(name="e", base_url="http://e:8080", backend="llama.cpp")
    reg = FakeReg({"e": ep})
    relay = FakeShim()
    hub = Hub(lambda: store, lambda: reg, lambda: relay)
    yield SimpleNamespace(hub=hub, store=store, reg=reg, ep=ep, relay=relay, monkeypatch=monkeypatch)
    store.close()


def _row(store, jid):
    return store.conn.execute("SELECT status, error, started_at FROM jobs WHERE id = ?",
                              (jid,)).fetchone()


def _trow(store, jid):
    """The transcript row (``test_jobs_db._trow``'s observation): present means the settle's
    record_transcript ran."""
    return store.conn.execute("SELECT * FROM transcripts WHERE job_id = ?", (jid,)).fetchone()


def _holder_and_queued(env):
    """A real holder and a real queued job behind it: submit against a one-session endpoint.
    The queued one's note_queued wrote its ``[queue] queued #...`` line, so its transcript
    file exists — the ``transcript=False`` settles below are pinned against a file they could
    have copied."""
    env.reg.slots = 1
    first = asyncio.run(env.hub.submit(_req()))
    assert first["admitted"] is True
    second = asyncio.run(env.hub.submit(_req()))
    assert "id" in second and second["admitted"] is False
    return env.store.get(first["id"]), env.store.get(second["id"])


def _queued_job(env):
    return _holder_and_queued(env)[1]


# --- the one settle: the four paths (spec point 15, "One settle") -------------------------------


def test_settle_from_row_ends_the_turn_and_writes_the_transcript_row(env):
    """_settle_from_row (the row moved under the job): the one settle with transcript=True —
    turn ended, event set, and the file's text in the transcripts row as before the move."""
    job = _queued_job(env)
    job.log_text("[queue] a line before the row moved")
    dispatch._settle_from_row(job, None)  # the row is gone: the lost branch of the same path
    assert job._turn == "ended"
    assert job.settled
    row = _trow(env.store, job.id)
    assert row is not None and "a line before the row moved" in row["text"]


def test_end_queued_ends_the_turn_and_writes_the_transcript_row(env):
    """end_queued (every queue-side drop): the one settle with transcript=True."""
    job = _queued_job(env)
    dispatch.end_queued(env.store.conn, job, "test drop")
    assert job._turn == "ended"
    assert job.settled
    assert (job.status, job.error) == ("dropped", "test drop")
    assert _row(env.store, job.id)["status"] == "dropped"
    row = _trow(env.store, job.id)
    assert row is not None and "[queue] dropped: test drop" in row["text"]


def test_a_cancelled_queue_loop_ends_the_turn_with_no_transcript_row(env):
    """admit_or_wait's server-exiting branch: the one settle with transcript=False. The job's
    file exists (note_queued wrote to it); the transcripts row stays absent, as before."""
    job = _queued_job(env)

    async def go():
        task = asyncio.create_task(
            dispatch.admit_or_wait(env.store, env.store.conn, job, env.reg))
        await asyncio.sleep(0)  # the loop is inside its ev.wait
        task.cancel()
        return await task

    assert asyncio.run(go()) is None
    assert job._turn == "ended"
    assert job.settled
    assert (job.status, job.error) == ("dropped", dispatch.SERVER_EXITED_WHILE_QUEUED)
    assert _trow(env.store, job.id) is None  # transcript=False: the row is not this exit's
    assert _row(env.store, job.id)["status"] == "queued"  # the row stays for the stale-owner rule


def test_the_admit_now_lost_race_drop_ends_the_turn_with_no_transcript_row(env):
    """submit's lost-race drop: the one settle with transcript=False. The pre-check is made to
    see room and the claim to miss it (fix wave 3, D5's real race), so the recorded job leaves
    the queue and the call answers would_queue naming it."""
    env.reg.slots = 1
    asyncio.run(env.hub.submit(_req()))  # holds the one session
    env.monkeypatch.setattr(dispatch, "named_wait", lambda conn, facts, priority, now: (True, 1, 0.0))
    env.monkeypatch.setattr(dispatch, "try_admit_now", lambda conn, job, facts, now: False)
    out = asyncio.run(env.hub.submit(_req(admit="now")))
    assert out["error"] == "would_queue" and "another admission took the slot" in out["message"]
    job = [j for j in env.store.jobs.values() if j.status == "dropped"]
    assert len(job) == 1
    assert job[0]._turn == "ended" and job[0].settled
    assert _trow(env.store, job[0].id) is None  # transcript=False, as before the move


# --- wait_turn -----------------------------------------------------------------------------------


def test_wait_turn_grants_an_admitted_job_with_no_suspension_and_carries_the_grant(env):
    """A job submit admitted answers granted without a suspension: a task created before the
    call has not taken its first step when the answer comes back — building the grant is part
    of that same breath (7.7c), and it is the answer's own: policy, timeouts, resolution facts,
    relay URL."""
    reply = asyncio.run(env.hub.submit(_req(admit="force", timeout_s=77, permission_mode="plan")))

    async def go():
        started = []

        async def sentinel():
            started.append(True)

        t = asyncio.create_task(sentinel())
        out = await env.hub.wait_turn(reply["id"])
        t.cancel()  # the loop never yielded: the sentinel never ran
        return out, started

    out, started = asyncio.run(go())
    assert started == []
    assert out["turn"] == "granted"
    g = out["grant"]
    assert g["relay_url"] == f"http://relay.test/job/{reply['id']}"
    assert g["endpoint"] == "e" and g["served_model"] == "served-model"
    assert g["timeout_s"] == 77 and g["policy"]["permission_mode"] == "plan"
    assert g["log_dir"] == env.store.get(reply["id"]).log_dir
    job = env.store.get(reply["id"])
    assert job._turn == "granted" and not job.settled


def test_wait_turn_waits_and_is_granted_when_the_holder_leaves_and_turn_over_wakes(env):
    """The second job on a one-session endpoint: the call sits in the loop, and when the
    holder's row turns terminal and turn_over wakes the queue, the wake admits and grants.
    The resolution a wake diverted to rides on the live record, and the grant built on it
    carries its facts (7.7c)."""
    h, job = _holder_and_queued(env)

    async def go():
        task = asyncio.create_task(env.hub.wait_turn(job.id))
        await asyncio.sleep(0)  # the call is inside the loop (its ev.wait)
        assert job._turn == "waiting"
        h.status, h.finished_at = "succeeded", time.time()
        h.changed()
        h._done.set()
        env.hub.turn_over(h.id)  # what the holder's task's done callback does
        return await asyncio.wait_for(task, 2)

    out = asyncio.run(go())
    assert out["turn"] == "granted"
    assert job._turn == "granted"
    assert job._resolution is not None  # the wake's Resolution, where the front reads it
    g = out["grant"]
    assert g["served_model"] == job._resolution.served_model
    assert g["endpoint"] == job._resolution.endpoint.name
    assert g["endpoint_url"] == job._resolution.endpoint.url
    assert g["relay_url"] == f"http://relay.test/job/{job.id}"


def test_a_granted_answer_carries_the_resolution_the_job_was_admitted_on(env):
    """7.7c, spec design review 1: the grant's facts are the resolution's, not the row's. The
    wake path sets job._resolution to what it admitted before granting; this pins the same rule
    on the no-suspension path by moving the live record's resolution the way a wake would
    (here, to another endpoint of the config) between submit and the turn: the grant answers
    with that resolution's endpoint, url, env, served model and window."""
    from localagents.registry import Endpoint, Resolution

    reply = asyncio.run(env.hub.submit(_req(admit="force")))
    late = Endpoint(name="ai2", base_url="http://ai2:9/", backend="vllm", env={"EXTRA": "1"})
    env.store.get(reply["id"])._resolution = Resolution(late, "qwen-on-ai2", 262_144, "probe")
    out = asyncio.run(env.hub.wait_turn(reply["id"]))
    assert out["turn"] == "granted"
    g = out["grant"]
    assert g["endpoint"] == "ai2" and g["endpoint_url"] == "http://ai2:9"
    assert g["served_model"] == "qwen-on-ai2"
    assert g["context"] == 262_144 and g["context_source"] == "probe"
    assert g["env"] == {"EXTRA": "1"}


def test_wait_turn_refuses_a_turn_that_is_not_pending(env):
    """The refusal changes nothing (a job dropped between submit and this call is this case:
    the settle wrote `ended` — pinned with cancel below)."""
    reply = asyncio.run(env.hub.submit(_req()))
    assert asyncio.run(env.hub.wait_turn(reply["id"]))["turn"] == "granted"
    out = asyncio.run(env.hub.wait_turn(reply["id"]))
    assert out == {"error": "bad_argument",
                   "message": f"job {reply['id']} has no turn to wait for (its turn is granted)"}
    job = env.store.get(reply["id"])
    assert job._turn == "granted" and not job.settled


# --- cancel --------------------------------------------------------------------------------------


def test_cancel_of_a_queued_job_drops_it_and_its_turn_is_ended(env):
    """Both of cancel_job's drops today, here and then, through the one settle: dropped,
    `cancelled while queued`, started_at null, in the row and in memory; the turn is ended,
    so the front's wait_turn for it is the refusal."""
    job = _queued_job(env)
    out = asyncio.run(env.hub.cancel(job.id))
    assert out == {"session": False}
    assert (job.status, job.error, job.started_at) == (
        "dropped", dispatch.CANCELLED_WHILE_QUEUED, None)
    assert job.settled and job._turn == "ended" and job._cancel_requested
    r = _row(env.store, job.id)
    assert (r["status"], r["error"], r["started_at"]) == (
        "dropped", dispatch.CANCELLED_WHILE_QUEUED, None)
    refused = asyncio.run(env.hub.wait_turn(job.id))
    assert refused["error"] == "bad_argument" and "its turn is ended" in refused["message"]


def test_cancel_of_a_waiting_job_ends_its_wait_with_exactly_one_transcript_row(env):
    """The front no longer cancels the task of a job that has no session, so cancel itself
    wakes the queue and the loop leaves at its next wake on finding its job settled — a
    second _wake would log and write the transcript again (spec point 15)."""
    job = _queued_job(env)

    async def go():
        task = asyncio.create_task(env.hub.wait_turn(job.id))
        await asyncio.sleep(0)  # inside the loop, waiting
        out = await env.hub.cancel(job.id)  # no suspension in the act: the wake lands now
        got = await asyncio.wait_for(task, 2)  # one loop turn, not a POLL_S wait
        return out, got

    out, got = asyncio.run(go())
    assert out == {"session": False}
    assert got == {"turn": "ended"}
    assert job.settled and job._turn == "ended"
    n = env.store.conn.execute("SELECT COUNT(*) FROM transcripts WHERE job_id = ?",
                               (job.id,)).fetchone()[0]
    assert n == 1
    tail = job.transcript_tail(0)
    assert "left the queue" not in tail  # no second settle ran over the first's
    assert tail.count("[queue] dropped:") == 1


def test_cancel_of_a_running_job_answers_session_true_and_writes_only_the_mark(env):
    """A running job: no drop (the session is the front's to stop), no settle, no row write —
    only the cancel is asked."""
    job = _queued_job(env)
    job.status = "running"  # run_job's own write (runner.py:345-348): a session can be stopped
    job.changed()
    before = _row(env.store, job.id)
    out = asyncio.run(env.hub.cancel(job.id))
    assert out == {"session": True}
    assert job._cancel_requested
    assert not job.settled and job.status == "running"
    assert _row(env.store, job.id) == before  # nothing written but the mark (in memory)


def test_cancel_of_a_done_not_settled_job_answers_session_false(env):
    """A done job in its teardown: not running, so false, its task is left alone — and the
    `not job.done` gate means not even the mark moves."""
    job = _queued_job(env)
    job.status, job.finished_at = "succeeded", time.time()
    out = asyncio.run(env.hub.cancel(job.id))
    assert out == {"session": False}
    assert not job._cancel_requested and not job.settled


def test_cancel_and_wait_turn_answer_todays_unknown_and_foreign_dicts(env):
    out = asyncio.run(env.hub.wait_turn("no-such-id"))
    assert out["error"] == "unknown_job" and "no-such-id" in out["message"]
    out = asyncio.run(env.hub.cancel("no-such-id"))
    assert out["error"] == "unknown_job" and "no-such-id" in out["message"]

    job = _queued_job(env)
    del env.store.jobs[job.id]  # the row is all another server's job leaves here
    for act in (env.hub.wait_turn, env.hub.cancel):
        out = asyncio.run(act(job.id))
        assert out["error"] == "foreign_job" and job.id in out["message"]


# --- turn_over ------------------------------------------------------------------------------------


def test_turn_over_nets_a_queued_unsettled_job_cancelled_as_asked(env):
    """The task of a job whose cancel was asked is gone while it is still queued: the job
    ends as the loop's cancel would — cancelled while queued, in the row and in memory,
    its transcript row written."""
    job = _queued_job(env)
    job._cancel_requested = True
    env.hub.turn_over(job.id)
    assert (job.status, job.error) == ("dropped", dispatch.CANCELLED_WHILE_QUEUED)
    assert job.settled and job._turn == "ended"
    assert _row(env.store, job.id)["status"] == "dropped"
    assert _trow(env.store, job.id) is not None


def test_turn_over_nets_a_queued_unsettled_job_as_server_exited(env):
    """No cancel asked: the in-memory end admit_or_wait's cancel branch makes — the row
    stays queued for the stale-owner rule, no transcript row."""
    job = _queued_job(env)
    env.hub.turn_over(job.id)
    assert (job.status, job.error) == ("dropped", dispatch.SERVER_EXITED_WHILE_QUEUED)
    assert job.settled and job._turn == "ended"
    assert _row(env.store, job.id)["status"] == "queued"
    assert _trow(env.store, job.id) is None


def test_turn_over_leaves_a_running_job_and_never_raises_on_a_broken_store(env):
    """A running job is a session, not a net's business: turn_over touches nothing of it.
    And the act never raises: a store whose get explodes is one stderr line."""
    job = _queued_job(env)
    job.status = "running"
    env.hub.turn_over(job.id)
    assert job.status == "running" and not job.settled and job._turn == "pending"

    class BoomStore:
        def get(self, jid):
            raise RuntimeError("store exploded")

        def __getattr__(self, name):
            raise AssertionError(f"turn_over reached the store's .{name}")

    bad = Hub(lambda: BoomStore(), lambda: env.reg, lambda: env.relay)
    bad.turn_over("whatever")  # must not raise


# --- folds from the race review of 7.7b -------------------------------------------------------

def test_a_first_admission_whose_mark_fails_is_left_to_the_loop_which_repairs_it(env):
    """The entry is admitted and the mark's own transaction then fails (a locked database):
    submit answers not admitted, and the admitted event is NOT set, so wait_turn goes
    through the loop, whose wake finds the admitted entry and makes the mark again. Set
    before the write, the event granted the turn at once and the mark was never repeated."""
    real, calls = dispatch._mark_admitted, []

    def flaky(conn, job, now):
        calls.append(job.id)
        if len(calls) > 1:
            return real(conn, job, now)
        im = dispatch.db.immediate

        def locked(_conn):
            raise sqlite3.OperationalError("database is locked")

        dispatch.db.immediate = locked
        try:
            return real(conn, job, now)
        finally:
            dispatch.db.immediate = im

    env.monkeypatch.setattr(dispatch, "_mark_admitted", flaky)
    env.monkeypatch.setattr(dispatch, "POLL_S", 0.02)
    reply = asyncio.run(env.hub.submit(_req()))
    assert reply["admitted"] is False
    job = env.store.get(reply["id"])
    assert not job._admitted.is_set()
    entry = env.store.conn.execute("SELECT admitted FROM queue_entries WHERE job_id = ?",
                                   (job.id,)).fetchone()
    assert entry["admitted"] is not None  # the admission itself committed

    out = asyncio.run(asyncio.wait_for(env.hub.wait_turn(job.id), 2))
    assert out["turn"] == "granted"
    assert calls == [job.id, job.id]  # the wake's repair made the mark the submit lost
    assert job._admitted.is_set()


def test_a_wake_that_outlives_its_jobs_settle_does_not_grant_the_turn(env):
    """turn_over settles a job while its wait_turn call is suspended inside a wake (not
    reachable in one process, where the call is the task turn_over follows): the wake runs
    on and admits, and the answer is still ended; the settle's word is not overwritten."""
    h, job = _holder_and_queued(env)
    gate, inside = asyncio.Event, []
    real_probe = env.reg.probe

    async def go():
        hold = gate()

        async def slow_probe(ep):
            if inside is not None and not inside:
                inside.append(True)
                await hold.wait()
            return await real_probe(ep)

        task = asyncio.create_task(env.hub.wait_turn(job.id))
        await asyncio.sleep(0)
        h.status, h.finished_at = "succeeded", time.time()
        h.changed()
        h._done.set()
        env.reg.probe = slow_probe
        dispatch.notify()
        for _ in range(200):
            if inside:
                break
            await asyncio.sleep(0.005)
        assert inside, "the wake never reached its probe"
        env.hub.turn_over(job.id)  # the net: settled in memory, server exited while queued
        assert job.settled and job._turn == "ended"
        hold.set()
        return await asyncio.wait_for(task, 2)

    out = asyncio.run(go())
    assert out == {"turn": "ended"}
    assert job._turn == "ended"
    assert (job.status, job.error) == ("dropped", dispatch.SERVER_EXITED_WHILE_QUEUED)
    # and the wake stopped at the settle: it claimed no session for a job that gets none
    entry = env.store.conn.execute("SELECT admitted FROM queue_entries WHERE job_id = ?",
                                   (job.id,)).fetchone()
    assert entry["admitted"] is None
    assert not job._admitted.is_set()


def test_a_job_the_queue_tool_drops_during_its_repair_wake_gets_no_session(env):
    """The mark was lost at submit, so the entry is admitted and the loop's wake is the
    repair. While that wake is suspended in its probe the queue tool drops the job (row
    dropped, entry gone). The wake asks the admission again under its lock and is told no;
    the next wake settles from the row. Trusting the entry it read before the probe, the
    wake granted the turn of a dropped job."""
    from localagents.router import queue as router_queue

    real, calls = dispatch._mark_admitted, []

    def flaky(conn, job, now):
        calls.append(job.id)
        if len(calls) > 1:
            return real(conn, job, now)
        im = dispatch.db.immediate

        def locked(_conn):
            raise sqlite3.OperationalError("database is locked")

        dispatch.db.immediate = locked
        try:
            return real(conn, job, now)
        finally:
            dispatch.db.immediate = im

    env.monkeypatch.setattr(dispatch, "_mark_admitted", flaky)
    env.monkeypatch.setattr(dispatch, "POLL_S", 0.02)
    reply = asyncio.run(env.hub.submit(_req()))
    job = env.store.get(reply["id"])
    assert reply["admitted"] is False and not job._admitted.is_set()
    real_probe, inside = env.reg.probe, []

    async def go():
        hold = asyncio.Event()

        async def slow_probe(ep):
            if not inside:
                inside.append(True)
                await hold.wait()
            return await real_probe(ep)

        env.reg.probe = slow_probe
        task = asyncio.create_task(env.hub.wait_turn(job.id))
        for _ in range(200):
            if inside:
                break
            await asyncio.sleep(0.005)
        assert inside, "the wake never reached its probe"
        assert router_queue.drop(env.store.conn, job.id) is True
        hold.set()
        return await asyncio.wait_for(task, 2)

    out = asyncio.run(go())
    assert out == {"turn": "ended"}
    assert job.status == "dropped" and job.settled and job._turn == "ended"
    assert not job._admitted.is_set()
    assert _row(env.store, job.id)["status"] == "dropped"
