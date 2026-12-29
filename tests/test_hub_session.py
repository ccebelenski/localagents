"""Epic 7, story 7.5: the session acts — open_session, beat, close_session — over a real store.

The row a "session" is: its birth (the store's lazy ``_open``), its facts (config, transport,
client), its heartbeat, its end. The startup parity these acts inherit from ``_startup_writes``
(the two guarded lines, the failed describe, the newer-schema file) is pinned in
tests/test_server.py; what lives here is the acts themselves: what they write, when they sweep,
how the hub's tick rides on ``beat``, and that an id which is not this hub's session changes
nothing. CHECK_DATA is true for the whole suite (tests/conftest.py), so every act call below
also runs the boundary round trip."""

import asyncio
import time

import pytest

from localagents import jobs
from localagents.hub import core
from localagents.hub import tick as hub_tick
from localagents.hub import boot


@pytest.fixture
def hub_store():
    """A real store on this test's redirected database (conftest), the way the boundary tests
    build one; the acts read it through a Hub the way server.py's does."""
    store = jobs.JobStore()
    yield store
    store.close()


def _row(store):
    return store.conn.execute("SELECT * FROM mcp_servers WHERE id = ?", (store.server_id,)).fetchone()


def _sweeps(store):
    """Wrap the store's own sweep so a test can count calls of the real thing (mocking the act
    would prove nothing; this replaces no write)."""
    count = [0]
    real = store.mark_lost_jobs

    def counted(now=None):
        count[0] += 1
        return real(now)

    store.mark_lost_jobs = counted
    return count


def test_open_session_writes_the_facts_and_returns_the_id(hub_store):
    hub = core.Hub(lambda: hub_store)
    out = hub.open_session({"config": "/cfg/models.yaml", "transport": "stdio", "client": "opencode"})
    assert out == {"session_id": hub_store.server_id}
    row = _row(hub_store)
    assert row["config"] == "/cfg/models.yaml" and row["transport"] == "stdio"
    assert row["client"] == "opencode"  # Epic 6.4, through set_client — the act restates no SQL
    assert row["stopped"] is None


def test_open_session_second_call_changes_only_client_and_does_not_sweep_again(hub_store):
    hub = core.Hub(lambda: hub_store)
    swept = _sweeps(hub_store)
    first = hub.open_session({"config": "/cfg/models.yaml", "transport": "stdio"})
    assert swept[0] == 1  # the first call sweeps, once, whatever else it does
    second = hub.open_session({"client": "claude-code"})  # how the handshake names the client
    assert second == first
    row = _row(hub_store)
    assert row["client"] == "claude-code"
    assert row["config"] == "/cfg/models.yaml" and row["transport"] == "stdio"  # facts kept
    assert swept[0] == 1  # the lost sweep is startup's: one per session, not one per call


def test_open_session_fills_the_config_the_registry_answers(hub_store, monkeypatch):
    """Story 7.10a (design review 19, "Small moves"): the front hands the transport alone;
    on the session's first open the hub reads the config path from the registry itself."""
    monkeypatch.setenv("LOCALAGENTS_CONFIG", "/cfg/registry-answer.yaml")
    hub = core.Hub(lambda: hub_store)
    hub.open_session({"transport": "stdio"})
    row = _row(hub_store)
    assert row["config"] == "/cfg/registry-answer.yaml" and row["transport"] == "stdio"


def test_open_session_an_explicit_config_outranks_the_fill(hub_store, monkeypatch):
    monkeypatch.setenv("LOCALAGENTS_CONFIG", "/cfg/registry-answer.yaml")
    hub = core.Hub(lambda: hub_store)
    hub.open_session({"config": "/cfg/caller.yaml", "transport": "stdio"})
    assert _row(hub_store)["config"] == "/cfg/caller.yaml"


def test_open_session_a_later_fact_call_never_rewrites_the_config(hub_store, monkeypatch):
    """The handshake's later call adds its one fact and leaves config as the first open left
    it — even where the registry would now answer a different path."""
    monkeypatch.setenv("LOCALAGENTS_CONFIG", "/cfg/first.yaml")
    hub = core.Hub(lambda: hub_store)
    hub.open_session({"transport": "stdio"})
    monkeypatch.setenv("LOCALAGENTS_CONFIG", "/cfg/later.yaml")
    hub.open_session({"client": "x"})
    row = _row(hub_store)
    assert row["config"] == "/cfg/first.yaml" and row["client"] == "x"


def test_open_session_failed_describe_still_sweeps(hub_store, monkeypatch, capsys):
    """Review of 1.7, finding 11, now the act's: the two startup writes are independent. The
    UPDATE itself is what fails here (the act is not mocked); the sweep must still run and the
    failure must be the one stderr line _startup_writes always printed."""
    import sqlite3

    hub = core.Hub(lambda: hub_store)
    swept = _sweeps(hub_store)

    def locked(**cols):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(hub_store, "describe_server", locked)
    out = hub.open_session({"config": "/cfg/models.yaml", "transport": "stdio"})
    assert swept[0] == 1
    assert out == {"session_id": hub_store.server_id}  # the row opened; only the write was lost
    err = capsys.readouterr().err
    assert err.count("startup server-row write skipped") == 1
    assert "database is locked" in err


def test_open_session_rejects_a_fact_it_does_not_own(hub_store):
    """shim_port keeps its own once-guard in start_job until the story that makes the relay's
    port the hub's fact; a fact that is not config/transport/client is refused, not dropped."""
    hub = core.Hub(lambda: hub_store)
    with pytest.raises(ValueError, match="config, transport, client"):
        hub.open_session({"shim_port": 8123})


def test_beat_moves_updated_and_starts_the_tick_exactly_once_across_three_beats(hub_store, monkeypatch):
    # reg_of never touches the disk: the stubbed tick ignores it, and the real Registry.load's
    # first call would block the test loop for a third of a second (its cold read), longer
    # than these sleeps
    hub = core.Hub(lambda: hub_store, lambda: None)
    sid = hub.open_session({})["session_id"]
    calls: list[int] = []

    async def fake_tick(store, reg):  # the tick task's body, paced fast; the work is tick's own suite
        calls.append(1)

    monkeypatch.setattr(hub_tick, "tick_once", fake_tick)
    monkeypatch.setattr(hub_tick, "LOAD_SAMPLE_S", 0.02)  # read at call time by the loop
    before = _row(hub_store)["updated"]

    async def go():
        hub.beat(sid)
        first = hub._tick
        hub.beat(sid)  # the tick task is alive: no second one
        hub.beat(sid)
        await asyncio.sleep(0.1)  # let the loop tick a few times
        hub.beat(sid)  # still alive
        assert not hub._tick.done()
        return first

    first = asyncio.run(go())
    assert first is not None and hub._tick is first  # exactly one task across the three beats
    assert len(calls) >= 2  # and it really is the loop around one tick
    assert _row(hub_store)["updated"] > before  # the heartbeat is the beat's own write


def test_beat_outside_a_loop_only_beats(hub_store):
    hub = core.Hub(lambda: hub_store)
    sid = hub.open_session({})["session_id"]
    before = _row(hub_store)["updated"]
    hub.beat(sid)  # no running loop (a handshake callback, atexit): the write lands...
    assert _row(hub_store)["updated"] >= before
    assert hub._tick is None  # ...and nothing is started, because there is nothing to run it on


def test_a_tick_that_raises_does_not_end_the_loop(hub_store, monkeypatch):
    hub = core.Hub(lambda: hub_store, lambda: None)  # reg_of unused by the stubbed tick (see above)
    sid = hub.open_session({})["session_id"]
    calls: list[int] = []

    async def flaky(store, reg):
        calls.append(1)
        raise RuntimeError("a tick of its own bad day")

    monkeypatch.setattr(hub_tick, "tick_once", flaky)
    monkeypatch.setattr(hub_tick, "LOAD_SAMPLE_S", 0.02)

    async def go():
        hub.beat(sid)
        await asyncio.sleep(0.12)
        # checked inside the loop: asyncio.run's teardown cancels the pending task, which is
        # the end of the session, not the loop dying on a raising tick
        return list(calls), not hub._tick.done()

    calls_done, alive = asyncio.run(go())
    assert alive  # swallowed as the sampler's loop always swallowed: tick, sleep, tick
    assert len(calls_done) >= 2


def test_close_session_writes_stopped(hub_store):
    hub = core.Hub(lambda: hub_store)
    sid = hub.open_session({"transport": "stdio"})["session_id"]
    assert _row(hub_store)["stopped"] is None
    hub.close_session(sid)
    assert _row(hub_store)["stopped"] is not None


def test_reopen_after_close_clears_stopped_and_refreshes_heartbeat(hub_store):
    hub = core.Hub(lambda: hub_store)
    sid = hub.open_session({"transport": "stdio"})["session_id"]
    hub.close_session(sid)
    closed = _row(hub_store)
    assert closed["stopped"] is not None
    time.sleep(0.01)
    hub.open_session({"client": "claude-code"})
    row = _row(hub_store)
    assert row["stopped"] is None
    assert row["updated"] > closed["updated"]


def test_a_job_started_after_reopen_is_not_lost_by_a_second_store(hub_store):
    hub = core.Hub(lambda: hub_store)
    sid = hub.open_session({"transport": "stdio"})["session_id"]
    hub.close_session(sid)
    hub.open_session({"transport": "stdio"})
    job = hub_store.new(
        task="t", model="m", endpoint="e", base_url="http://x:8080", backend="llama.cpp", host="local",
        cwd="/srv", run_cwd="/srv", isolation="none",
    )
    job.status = "running"
    job.changed()
    other = jobs.JobStore()
    try:
        assert other.mark_lost_jobs() == 0
        assert hub_store.conn.execute(
            "SELECT status FROM jobs WHERE id = ?", (job.id,)
        ).fetchone()[0] == "running"
    finally:
        other.close()


def test_close_after_reopen_stops_it_again(hub_store):
    hub = core.Hub(lambda: hub_store)
    sid = hub.open_session({"transport": "stdio"})["session_id"]
    hub.close_session(sid)
    first_stop = _row(hub_store)["stopped"]
    time.sleep(0.01)
    hub.open_session({"transport": "stdio"})
    hub.close_session(sid)
    assert _row(hub_store)["stopped"] > first_stop


def test_second_open_without_close_leaves_liveness_untouched(hub_store):
    hub = core.Hub(lambda: hub_store)
    hub.open_session({"transport": "stdio"})
    before = _row(hub_store)
    time.sleep(0.01)
    hub.open_session({"client": "claude-code"})
    after = _row(hub_store)
    assert after["stopped"] is None
    assert after["updated"] == before["updated"]


def test_reopen_does_not_repeat_first_open_startup_writes(hub_store, monkeypatch):
    swept = _sweeps(hub_store)
    monkeypatch.setenv("LOCALAGENTS_CONFIG", "/cfg/first.yaml")
    hub = core.Hub(lambda: hub_store)
    sid = hub.open_session({"transport": "stdio"})["session_id"]
    hub.close_session(sid)
    monkeypatch.setenv("LOCALAGENTS_CONFIG", "/cfg/later.yaml")
    hub.open_session({"client": "claude-code"})
    assert swept[0] == 1
    assert _row(hub_store)["config"] == "/cfg/first.yaml"


def test_a_wrong_session_id_changes_nothing(hub_store, capsys):
    """One session exists in this step; the argument exists so the interface does not change
    when there are more. An id that is not this hub's session: one stderr line, no write."""
    hub = core.Hub(lambda: hub_store)
    sid = hub.open_session({"transport": "stdio"})["session_id"]
    before = _row(hub_store)["updated"]
    # (open_session takes no id: it is the session's birth, not its handle)
    hub.beat("not-this-session")
    hub.close_session("not-this-session")
    row = _row(hub_store)
    assert row["updated"] == before  # the beat was ignored...
    assert row["stopped"] is None  # ...and so was the close
    assert row["transport"] == "stdio"
    err = capsys.readouterr().err
    assert err.count("which is not this hub's") == 2  # one line per ignored act


def test_the_hub_session_turns_over_with_the_store(hub_store):
    """tests/conftest.py rotates boot.store per test; the hub's session state belongs to the
    store it was read from, so a rotated store is a fresh session (its own first sweep, its own
    id) exactly as it would be a different process — the property this story's _startup_writes
    tests lean on."""
    holder = {"store": hub_store}  # store_of read at call time, as server.py's lambda reads its global
    hub = core.Hub(lambda: holder["store"])
    sid = hub.open_session({"transport": "stdio"})["session_id"]
    hub.close_session(sid)
    other = jobs.JobStore()  # a second store: the next test's would be
    holder["store"] = other
    try:
        assert hub.session_id is None  # nothing carries over from the first store's session
        out = hub.open_session({"transport": "sse"})
        assert out == {"session_id": other.server_id} and sid != other.server_id
        assert _row(other)["transport"] == "sse" and _row(other)["stopped"] is None
    finally:
        other.close()


def test_the_row_still_carries_its_birth_facts(hub_store):
    """open_session says the birth facts stay the store's until the hub is its own process:
    the row is born with this process's pid, owner, cwd and build stamp, not with facts."""
    import os

    from localagents import db

    hub = core.Hub(lambda: hub_store)
    hub.open_session({"config": "/cfg/models.yaml"})
    row = _row(hub_store)
    assert row["pid"] == os.getpid() and row["cwd"] == os.getcwd()
    assert row["owner"] == (db.session_pid() or os.getppid())
    assert row["version"] == db.build_stamp()
    assert row["started"] <= time.time()  # written at the row's birth, by _open, not by a fact


def test_the_exit_hook_closes_a_row_that_opened_after_a_failed_startup(hub_store, monkeypatch):
    """Coordinator read of 7.5: startup's open fails (a locked database), the handshake's
    open_session opens the row a moment later. RULE: the exit hook closes the session the hub
    holds at exit; an id captured at startup (None here) would be refused and the row would
    stay unstopped, read as a live server until its heartbeat aged out."""
    import sqlite3

    from localagents import server

    monkeypatch.setattr(boot, "store", hub_store)
    real_open = jobs.JobStore._open
    fail = [True]

    def flaky_open(self):
        if fail[0]:
            raise sqlite3.OperationalError("database is locked")
        return real_open(self)

    monkeypatch.setattr(jobs.JobStore, "_open", flaky_open)
    assert server.hub.open_session({"config": "/c", "transport": "stdio"}) == {"session_id": None}
    fail[0] = False
    sid = server.hub.open_session({"client": "opencode"})["session_id"]
    assert sid == hub_store.server_id
    server._close_session()
    assert _row(hub_store)["stopped"] is not None


def test_a_refused_fact_opens_nothing(hub_store):
    """Review of 7.5 (DeepSeek, probe 3): the fact check ran after the row was opened. RULE: a
    refused call changes nothing: no row, no session id, no fact half-written."""
    hub = core.Hub(lambda: hub_store)
    with pytest.raises(ValueError):
        hub.open_session({"client": "opencode", "nonsense": 1})
    assert hub_store.opened_server_id is None and hub.session_id is None


def test_a_startup_that_cannot_open_the_database_tries_once_per_write(hub_store, monkeypatch, capsys):
    """Review of 7.5 (probe 1, noticed): a third, silent open attempt added a busy-timeout to
    a locked startup. RULE: the database is tried by the writes that need it, each named in
    its own stderr line, and by nothing else."""
    import sqlite3

    tries = []

    def locked(self):
        tries.append(1)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(jobs.JobStore, "_open", locked)
    hub = core.Hub(lambda: hub_store)
    assert hub.open_session({"config": "/c", "transport": "stdio"}) == {"session_id": None}
    assert len(tries) == 2
    assert len(capsys.readouterr().err.strip().splitlines()) == 2
