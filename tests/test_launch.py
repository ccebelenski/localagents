"""Story 7.10a: what the launch module and the hub's boot owe their callers.

The setup is ``tests/router/test_calibration_jobs.py``'s: a registry whose probes answer from a
dict, the relay's start stubbed, and ``launch.run_job`` replaced so no session runs. What is
pinned here is the shape of the move, not the decision inside it (that is
``tests/test_hub_submit.py``): the id ``start_job`` answers, the task that answer is keyed by,
the ``JobRefused`` a refusal travels in, ``keep_alive``'s idempotence, and the one hub ``boot``
hands out — read at call time, so replacing ``boot.store`` is what the hub's next act sees.
"""
import asyncio
import contextlib

import pytest

from localagents import jobs, launch, server
from localagents.hub import boot
from localagents.registry import Defaults, Endpoint, Registry

SERVING = {"first": ["default-model"], "second": ["big-model"]}


@pytest.fixture
def reg(monkeypatch, tmp_path):
    endpoints = {n: Endpoint(name=n, base_url=f"http://{n}:8080", backend="llama.cpp") for n in SERVING}
    r = Registry(path=None, endpoints=endpoints, defaults=Defaults(), raw={}, local={})

    async def probe(self, ep):
        return {"up": True, "models": SERVING[ep.name]}

    async def no_start():
        return 0

    monkeypatch.setattr(Registry, "probe", probe)
    monkeypatch.setattr(boot, "_reg", lambda: r)
    monkeypatch.setattr(boot.shim, "start", no_start)
    return r


def _new_job(store, task="the brief"):
    return store.new(task=task, model="default-model", endpoint="first",
                     base_url="http://first:8080", backend="llama.cpp", host="local",
                     cwd="/tmp", run_cwd="/tmp", isolation="none")


def test_start_job_answers_the_id_the_task_is_under_and_the_turn_over_follows(reg, monkeypatch):
    """The id is the answer (7.10a: ``Hub.live`` is gone, the record stays on the hub side); the
    front's table holds the task under that same id, and the done callback the task was born
    with is the hub's ``turn_over``, called with it when the task ends."""
    started = []

    async def record_run(grant, acts):  # the runner's seam: the grant, the acts, nothing else
        started.append(grant["job"]["id"])

    monkeypatch.setattr(launch, "run_job", record_run)
    turned = []
    monkeypatch.setattr(boot.local(), "turn_over", lambda jid: turned.append(jid))

    async def go():
        # the named row, so this pins the front's answer and not the router's choice
        job_id = await launch.start_job("the brief", model="default-model", endpoint="first")
        task = launch._tasks[job_id]
        await task
        for _ in range(3):  # the done callback runs through loop.call_soon after the task ends
            await asyncio.sleep(0)
        return job_id

    job_id = asyncio.run(go())
    assert isinstance(job_id, str)
    assert job_id in launch._tasks and launch._tasks[job_id].done()
    assert started == [job_id] and turned == [job_id]
    # and the id names the recorded job: the store's row and the hub's live record agree on it
    assert boot.store.get(job_id).id == job_id


def test_a_refusal_raises_JobRefused_carrying_the_reply(reg):
    """The refusal is the exception, not a dict: the reply run_agent's tool would answer is
    exactly what ``submit`` answered, on the exception the caller catches."""
    with pytest.raises(launch.JobRefused) as exc:
        asyncio.run(launch.start_job("t", priority="later"))
    assert exc.value.reply["error"] == "bad_argument"
    assert str(exc.value) == exc.value.reply["message"]
    assert boot.store.jobs == {}  # refused before anything was recorded


def test_keep_alive_starts_one_beat_loop_and_restarts_it_once_it_is_gone(monkeypatch):
    """The beat loop's public name (7.10a): every process that opens a session has to beat it,
    and each of them calls this — the server's startup hook and start_job's belt included.
    Twice is one task; a finished one is replaced."""
    beats = []

    async def fake_loop():
        beats.append(1)
        await asyncio.Event().wait()  # a loop that beats forever and touches no database

    monkeypatch.setattr(launch, "_beat_loop", fake_loop)
    monkeypatch.setattr(launch, "_sampler", None)

    async def go():
        launch.keep_alive()
        first = launch._sampler
        launch.keep_alive()  # idempotent: not a second loop beating the same row
        assert launch._sampler is first
        await asyncio.sleep(0)  # a task beats only once the loop first runs it
        assert beats == [1]
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first
        launch.keep_alive()  # a dead task is replaced, the way the old starter did
        second = launch._sampler
        assert second is not first
        await asyncio.sleep(0)
        second.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await second

    asyncio.run(go())
    assert beats == [1, 1]


def test_the_process_has_one_hub_and_the_front_holds_that_same_object():
    """``boot.local()`` is the process's one hub (design review 19), and the name ``server.hub``
    — the ONE alias 7.10a leaves behind, because the tools call ``hub.<act>`` everywhere — is
    that same object, not a second hub built on a second store."""
    assert boot.local() is boot.local()
    assert server.hub is boot.local()


def test_replacing_boot_store_is_what_the_hub_reads_next(monkeypatch):
    """The three callables ``Hub`` holds read ``boot``'s globals at call time, so a test that
    replaces ``boot.store`` reaches the hub's next act with no other change — the property
    tests/conftest.py rotates on for the whole suite."""
    first, second = jobs.JobStore(), jobs.JobStore()
    try:
        monkeypatch.setattr(boot, "store", first)
        mine = _new_job(first)
        assert [r["id"] for r in asyncio.run(boot.local().list_jobs())] == [mine.id]

        monkeypatch.setattr(boot, "store", second)  # a different process, in the hub's eyes
        assert asyncio.run(boot.local().list_jobs()) == []
        theirs = _new_job(second)
        rec = asyncio.run(boot.local().job_record(theirs.id))
        assert rec["id"] == theirs.id and rec["status"] == "queued"
    finally:
        first.close()
        second.close()
