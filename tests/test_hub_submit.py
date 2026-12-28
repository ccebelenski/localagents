"""Story 7.7a: the hub's ``submit`` act, straight over a real store and a fake registry.

The pattern is ``tests/test_database_error_paths.py``'s FakeReg: a real ``JobStore`` on the
test's own redirected database (tests/conftest.py), a registry whose probes answer from a
dict, a relay that counts starts and binds nothing. The act is called as ``launch.start_job``
will call it — through ``Hub``, through the data check (``CHECK_DATA`` is on for the whole
suite, so every request and reply below also travels the JSON round trip;
test_the_request_must_be_plain_data pins that the check really wraps this act).

What is pinned here is the act's own contract: the reply shape and key order, the admission
answers, the refusals in today's order and wording (each dict is what ``start_job`` raised as
``JobRefused`` before the move), the brief as data, and the resume preamble. The full
run_agent-side experience of every one of these stays pinned tool-side (test_server.py,
router/test_fix_wave_3.py)."""

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from localagents import jobs, sampling
from localagents.hub.core import Hub
from localagents.registry import Endpoint, Resolution
from localagents import launch


class FakeReg:
    """The test_database_error_paths FakeReg, grown what the router guards read: a real
    ``endpoints`` map and a ``defaults.model`` of None (no router unless the test adds one)."""

    def __init__(self, endpoints: dict, served: str = "served-model", slots: int = 2):
        self.endpoints = endpoints
        self.served = served
        self.slots = slots  # capacity every probe reports: how many sessions fit at once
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
        if ep.is_router:
            return {"up": True, "models": [ep.name], "router": True}
        # the shape router/test_fix_wave_3.py gives: up, one served id, a 131k window, and
        # `slots` the admission reads as capacity (llama.cpp's prior curve holds nothing back)
        return {"up": True, "models": [self.served], "context": {self.served: 131_072},
                "slots": {"total": self.slots, "busy": 0}}

    def pool_members(self, name):
        return []


class FakeShim:
    """The relay as the act knows it: startable, never bound. It counts starts — the act's
    place in the order (started before the record, so a refusal after it names it) is pinned.
    Port 0 keeps the port's record (7.7c, the act's own since then) out of every test that
    does not want it; the port test below raises it."""

    def __init__(self):
        self.starts = 0
        self.port = 0

    async def start(self):
        self.starts += 1
        return 0

    def base_url_for(self, job_id):
        return f"http://relay.test/job/{job_id}"


def _req(**kw):
    out = {"task": "the brief", "cwd": "/tmp"}  # the label the front resolves; the act's default
    out.update(kw)
    return out


@pytest.fixture
def env(monkeypatch):
    """store + FakeReg + FakeShim over the test's own database (conftest redirects state)."""
    store = jobs.JobStore()
    ep = Endpoint(name="e", base_url="http://e:8080", backend="llama.cpp")
    reg = FakeReg({"e": ep})
    relay = FakeShim()
    hub = Hub(lambda: store, lambda: reg, lambda: relay)
    yield SimpleNamespace(hub=hub, store=store, reg=reg, ep=ep, relay=relay, monkeypatch=monkeypatch)
    store.close()


def _rows(store):
    return store.conn.execute("SELECT id, status, model_id FROM jobs").fetchall()


def _entry(store, job_id):
    return store.conn.execute("SELECT admitted, forced FROM queue_entries WHERE job_id = ?",
                              (job_id,)).fetchone()


def _settled(env, **kw):  # a live, settled, session-carrying job the resume preamble can read
    kw.setdefault("task", "first brief")
    kw.setdefault("model", "served-model")
    kw.setdefault("endpoint", "e")
    kw.setdefault("base_url", "http://e:8080")
    kw.setdefault("backend", "llama.cpp")
    kw.setdefault("host", "local")
    kw.setdefault("cwd", "/tmp")
    kw.setdefault("run_cwd", "/tmp")
    kw.setdefault("isolation", "none")
    j = env.store.new(**kw)
    j.status, j.session_id = "succeeded", "sess-1"
    j._done.set()
    j.changed()
    return j


# --- the reply and the admission answers -------------------------------------------------------


def test_named_job_is_admitted_at_once_and_the_session_carries_the_callers_values(env):
    reply = asyncio.run(env.hub.submit(_req(
        brief={"text": "the brief"}, endpoint="e", permission_mode="plan", max_turns=7,
        allowed_tools=["Read"], timeout_s=90, thinking=True,
        mcp_servers={"tools": {"type": "stdio", "command": "x"}})))

    assert reply["id"] in env.store.jobs and reply["admitted"] is True
    # 7.7c: the reply is the id and the admission only — the run set became the session
    # resolved here and handed to the front as the grant at wait_turn
    assert list(reply) == ["id", "admitted"]

    job = env.store.get(reply["id"])
    session = job._session
    assert session["timeout_s"] == 90 and session["resume_session"] is None  # not a resume
    pol = session["policy"]
    assert pol["permission_mode"] == "plan" and pol["max_turns"] == 7
    assert pol["allowed_tools"] == ["Read"] and pol["thinking"] is True
    assert pol["mcp_servers"] == {"tools": {"type": "stdio", "command": "x"}}
    assert job._background_tasks == pol["background"]

    row = env.store.conn.execute("SELECT status FROM jobs WHERE id = ?", (reply["id"],)).fetchone()
    assert row is not None and row["status"] == "queued"  # recorded; its task is the front's
    entry = _entry(env.store, reply["id"])
    assert entry["admitted"] is not None and entry["forced"] == 0  # its entry, admitted

    assert job._resolution is not None  # the hub keeps the resolution on the live record
    assert job._route is None  # a named job routes nothing
    assert env.relay.starts == 1  # the relay starts where start_job started it


def test_second_job_on_a_one_session_endpoint_is_queued_not_admitted(env):
    env.reg.slots = 1
    first = asyncio.run(env.hub.submit(_req()))
    assert first["admitted"] is True
    second = asyncio.run(env.hub.submit(_req()))
    assert "id" in second and second["admitted"] is False
    row = env.store.conn.execute("SELECT status FROM jobs WHERE id = ?", (second["id"],)).fetchone()
    assert row["status"] == "queued"
    entry = _entry(env.store, second["id"])
    assert entry["admitted"] is None  # the entry waits; the task's loop (the front's) wakes it


def test_admit_now_on_a_full_endpoint_is_would_queue_and_leaves_no_row(env):
    env.reg.slots = 1
    first = asyncio.run(env.hub.submit(_req()))
    assert first["admitted"] is True
    out = asyncio.run(env.hub.submit(_req(admit="now")))
    assert out["error"] == "would_queue"
    assert "id" not in out and out["position"] == 1
    assert len(_rows(env.store)) == 1  # only the first job exists


def test_admit_force_writes_an_admitted_forced_entry(env):
    env.reg.slots = 1
    first = asyncio.run(env.hub.submit(_req()))
    out = asyncio.run(env.hub.submit(_req(admit="force")))
    assert out["admitted"] is True  # past the full endpoint, past the wait (§7)
    entry = _entry(env.store, out["id"])
    assert entry["admitted"] is not None and entry["forced"] == 1
    assert first["admitted"] is True


@pytest.mark.parametrize("key, value, message", [
    ("priority", "later", "priority must be 'urgent', 'normal' or 'background'"),
    ("admit", "later", "admit must be 'queue', 'now' or 'force'"),
    ("tolerance", -1.0, "tolerance must be a number of 0 or more"),
    ("tolerance", True, "tolerance must be a number of 0 or more"),
    ("tolerance", float("nan"), "tolerance must be a number of 0 or more"),
    ("mcp_servers", ["not", "a", "mapping"],
     "mcp_servers must be a mapping of server name to its configuration"),
])
def test_argument_refusals_answer_the_same_dicts_as_start_job_raised(env, key, value, message):
    out = asyncio.run(env.hub.submit(_req(**{key: value})))
    assert out == {"error": "bad_argument", "message": message}
    assert not _rows(env.store) and env.relay.starts == 0  # refused before anything else ran


def test_effort_and_sampling_refusals_answer_the_samplers_own_words(env):
    # the messages have one owner (sampling.py): the act lays them in the same bad_argument
    # shape start_job's _bad() gave, and these pins read the owner rather than restate it
    out = asyncio.run(env.hub.submit(_req(effort="turbo")))
    assert out == {"error": "bad_argument", "message": sampling.effort_refusal("turbo")}
    bad = {"temperature": "hot"}
    out = asyncio.run(env.hub.submit(_req(sampling=bad)))
    assert out == {"error": "bad_argument",
                   "message": "; ".join(sampling.check(bad, allow_none=True))}
    assert not _rows(env.store)


def test_a_failed_record_answers_the_job_could_not_be_recorded_and_leaves_no_row(env):
    def boom(*a, **kw):
        raise sqlite3.OperationalError("database is locked")

    env.monkeypatch.setattr(env.store, "new", boom)
    out = asyncio.run(env.hub.submit(_req()))
    assert out == {"error": "database_error",
                   "message": "the job could not be recorded: database is locked"}
    assert not _rows(env.store)
    assert env.relay.starts == 1  # the relay starts before the record, as start_job always did


# --- the brief as data --------------------------------------------------------------------------

_BRIEF_ERROR = {
    "error": "brief_unresolved",
    "message": "the pointer brief names /gone/brief.md, which cannot be read (No such file or directory)",
    "path": "/gone/brief.md",
}


def test_a_pointer_brief_with_an_error_starts_when_named(env):
    reply = asyncio.run(env.hub.submit(_req(endpoint="e", brief={"error": dict(_BRIEF_ERROR)})))
    assert "id" in reply and reply["admitted"] is True  # a named job never reads the pointer
    # 7.10b: the record keeps the task as the brief's text — the fallback the gates' read of
    # the file ended in, now kept on the live record instead of read again at the finish
    assert env.store.get(reply["id"])._brief == "the brief"


def test_a_named_job_keeps_the_text_it_was_given_on_the_record(env):
    """7.10b: the brief's text rides with the job — what the front resolved (``{"text": ...}``)
    is what the live record keeps for the gates (``Job._brief``): no column, no second read."""
    reply = asyncio.run(env.hub.submit(_req(endpoint="e", brief={"text": "T"})))
    assert "id" in reply
    assert env.store.get(reply["id"])._brief == "T"


def test_a_routed_job_keeps_the_text_route_scored_on_the_record(env, monkeypatch):
    """7.10b: the routed job's text is the one ``_route`` passed to ``route()`` —
    ``brief["text"]``, the only shape it accepts — and the record keeps that same text."""
    from localagents import db
    from localagents.router import definitions, dispatch, scorecard
    from localagents.router.decision import BriefScores

    router = Endpoint(name="auto", base_url="", backend="router", decision_url="http://d3.test:8766")
    env.reg.endpoints["auto"] = router
    conn = env.store.conn
    # one calibrated row on e x served-model, test_dispatch.py's shape: select has a row to
    # choose and a complete core run to choose it from
    eid = db.lookup_id(conn, "endpoints", name="e", base_url="http://e:8080",
                       backend="llama.cpp", host="local")
    mid = db.lookup_id(conn, "models", served_id="served-model")
    row = scorecard.get_or_create_row(conn, "e", "served-model", eid, mid)
    conn.execute("INSERT INTO calibration_runs (id, row_id, tier, set_version, plan, started, status)"
                 " VALUES (?, ?, 'core', '2026.11', '{}', 1.0, 'complete')", (db.new_uuid(), row.id))
    pass_id = db.new_uuid()
    conn.execute("INSERT INTO scorecard_passes (id, row_id, at, constants, observations)"
                 " VALUES (?, ?, 2.0, '{}', 0)", (pass_id, row.id))
    version = definitions.load(conn).version
    for dimension in ("software_dev", "tool_use", "computer_use", "complexity", "judgement",
                      "completeness", "adherence"):
        conn.execute("INSERT INTO scorecard_cells (pass_id, dimension, language, estimate, count,"
                     " probes_n, jobs_n, thin, defs_version) VALUES (?, ?, '', 4, 6, 6, 0, 0, ?)",
                     (pass_id, dimension, version))
    values = {"software_dev": 3, "complexity": 2, "tool_use": 2}

    async def fake_score(client, url, model, text, defs, **kw):
        return BriefScores(dict(values), {d: 0.9 for d in values},
                           {d for d in definitions.DIMENSIONS if d not in values},
                           False, {}, defs.version)

    monkeypatch.setattr(dispatch, "score", fake_score)
    out = asyncio.run(env.hub.submit(_req(model="auto", brief={"text": "the routed brief"})))
    assert "id" in out and out["admitted"] is True
    assert env.store.get(out["id"])._brief == "the routed brief"


def test_a_pointer_brief_with_an_error_is_refused_when_routed(env):
    router = Endpoint(name="auto", base_url="", backend="router", decision_url="http://d3.test:8766")
    router.invalid = None
    env.reg.endpoints["auto"] = router
    out = asyncio.run(env.hub.submit(_req(model="auto", brief={"error": dict(_BRIEF_ERROR)})))
    assert out == _BRIEF_ERROR  # the front's dict, at the point route() raised BriefUnresolved
    assert not _rows(env.store)
    assert env.relay.starts == 0  # refused before the relay and the record, as today


def test_a_routed_request_without_its_brief_is_refused_and_the_act_reads_no_file(env, tmp_path):
    # review of 7.7a: without this the act fell back to resolving the pointer itself, with the
    # request's cwd — the one thing the hub never does with a cwd
    (tmp_path / "b.md").write_text("the real brief\n")
    router = Endpoint(name="auto", base_url="", backend="router", decision_url="http://d3.test:8766")
    router.invalid = None
    env.reg.endpoints["auto"] = router
    out = asyncio.run(env.hub.submit(_req(model="auto", task="cat b.md and follow it",
                                          cwd=str(tmp_path))))
    assert out == {"error": "bad_argument",
                   "message": "a routed job's request carries its brief: {'text': ...} or {'error': ...}"}
    assert not _rows(env.store) and env.relay.starts == 0


def test_a_worktree_resume_ignores_the_run_directory_flag(env):
    # the flag is the file-system fact alone (review of 7.7a): whether it matters is the act's
    # to say, from the live record's worktree — a removed tree is recreated by run_job
    prev = _settled(env, isolation="worktree")
    prev.worktree = {"repo": "/r", "path": "/r-wt/x", "root": "/r-wt", "branch": "b", "base": "abc"}
    prev.changed()
    out = asyncio.run(env.hub.submit(_req(resume_job=prev.id, resume_run_cwd_missing=True)))
    assert "id" in out


# --- resume --------------------------------------------------------------------------------------


def test_resume_refusals_in_todays_order(env):
    # unknown, then another server's: the preamble's first read answers, before any check
    out = asyncio.run(env.hub.submit(_req(resume_job="no-such-job", priority="later")))
    assert out["error"] == "unknown_job"
    assert out["message"]  # the store's KeyError message, naming the known jobs

    prev = _settled(env)
    row_owner = prev.mcp_server_id
    del env.store.jobs[prev.id]  # the row is all another server's job leaves here
    out = asyncio.run(env.hub.submit(_req(resume_job=prev.id)))
    assert out["error"] == "foreign_job" and row_owner in out["message"]

    # not settled beats no session, which beats the harness mismatch, which beats the cwd
    running = _settled(env)
    running.status, running.session_id, running._done = "queued", None, asyncio.Event()
    running.changed()
    out = asyncio.run(env.hub.submit(_req(resume_job=running.id, harness="opencode",
                                          resume_run_cwd_missing=True)))
    assert out["error"] == "job_running" and out["message"] == (
        f"job {running.id} has not finished; wait_job for it, then resume")

    no_session = _settled(env)
    no_session.session_id = None
    no_session.changed()
    out = asyncio.run(env.hub.submit(_req(resume_job=no_session.id, harness="opencode",
                                          resume_run_cwd_missing=True)))
    assert out == {"error": "bad_argument", "message": f"job {no_session.id} has no session to resume"}

    mismatch = _settled(env)  # prev.harness is claude-code; the call names another
    out = asyncio.run(env.hub.submit(_req(resume_job=mismatch.id, harness="opencode",
                                          resume_run_cwd_missing=True)))
    assert out == {"error": "bad_argument",
                   "message": f"job {mismatch.id} ran in claude-code; a resume runs in the same harness"}

    gone = _settled(env)
    out = asyncio.run(env.hub.submit(_req(resume_job=gone.id, resume_run_cwd_missing=True)))
    assert out == {"error": "bad_argument",
                   "message": f"cwd of job {gone.id} no longer exists: /tmp"}
    # the flag false means the front saw a directory: the resume goes on (next test)


def test_resume_inherits_background_tasks_effort_sampling_into_the_session(env):
    prev = _settled(env)
    prev._background_tasks = False  # what run_job resolved the first run; no column holds it
    prev.levers = {"effort": "high"}
    prev._sampling_call = {"temperature": 0.2}
    reply = asyncio.run(env.hub.submit(_req(resume_job=prev.id)))

    assert reply["admitted"] is True
    # 7.7c: the inherited values land in the session resolved at submit, not in a reply key
    new = env.store.get(reply["id"])
    session = new._session
    assert session["resume_session"] == "sess-1"
    assert session["policy"]["background"] is False  # the earlier job's, not the config's (True)
    assert session["policy"]["effort"] == "high"
    assert new._background_tasks is False
    # the record continues where the session was: the earlier job's row values
    assert new.cwd == "/tmp" and new.harness == "claude-code" and new.isolation == "none"
    assert new.model == prev.model  # inherited: the row that ran the session
    assert new._sampling_call == {"temperature": 0.2}
    assert new.levers == {"effort": "high", "sampling": {"temperature": 0.2}}
    # a call that says its own keeps its own: the inherit only fills None
    reply = asyncio.run(env.hub.submit(_req(resume_job=prev.id, effort="low",
                                            background_tasks=True, sampling={"temperature": 0.9})))
    own = env.store.get(reply["id"])._session
    assert own["policy"]["effort"] == "low" and own["policy"]["background"] is True
    assert env.store.get(reply["id"])._sampling_call == {"temperature": 0.9}


# --- the relay port's record and the one config load (7.7c) --------------------------------------


def test_the_relay_port_is_recorded_once_and_a_failed_write_is_retried(env):
    """7.7c, finding 4 of 1.7 moved with the block: the port is the process's, so the act
    records it once; a locked write is a line on the job and the next job tries again; after a
    success nothing further writes it."""
    import sqlite3

    from localagents.hub import submit as submit_mod

    env.relay.port = 4242
    real_write = env.store.describe_server

    def locked(**cols):
        raise sqlite3.OperationalError("database is locked")

    env.monkeypatch.setattr(env.store, "describe_server", locked)
    first = asyncio.run(env.hub.submit(_req()))
    assert "id" in first and first["admitted"] is True  # the job is never lost over the port
    assert submit_mod._shim_port_recorded is False  # set only on success: the next job retries
    assert "[db-error] shim_port:" in env.store.get(first["id"]).transcript_tail(0)

    env.monkeypatch.setattr(env.store, "describe_server", real_write)
    second = asyncio.run(env.hub.submit(_req()))
    assert "id" in second
    assert submit_mod._shim_port_recorded is True
    row = env.store.conn.execute("SELECT shim_port FROM mcp_servers WHERE id = ?",
                                 (env.store.server_id,)).fetchone()
    assert row["shim_port"] == 4242

    calls = []

    def counting(**cols):
        calls.append(cols)
        return real_write(**cols)

    env.monkeypatch.setattr(env.store, "describe_server", counting)
    assert "id" in asyncio.run(env.hub.submit(_req()))
    assert calls == []  # once means once


def test_a_resume_loads_the_config_once(env):
    """7.7c: the resume's router-name rule and the decision read ONE config object (the rule
    loaded a second config after the decision's, every resume, before this story)."""
    prev = _settled(env)
    calls = []

    def counting_reg_of():
        calls.append(1)
        return env.reg

    hub = Hub(lambda: env.store, counting_reg_of, lambda: env.relay)
    out = asyncio.run(hub.submit(_req(resume_job=prev.id, model="served-model")))
    assert "id" in out
    assert len(calls) == 1


def test_a_failed_config_load_is_not_remembered_and_raises_in_todays_place(env):
    """The memo remembers a load only when it succeeded: the router-name rule keeps its own
    swallow (``named = None``), the decision site loads again, and a config still broken there
    raises from the decision — after the argument checks, the order of refusals unchanged (an
    invalid priority still refuses without reaching the config a second time)."""
    prev = _settled(env)
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("models.yaml unreadable")
        return env.reg

    hub = Hub(lambda: env.store, flaky, lambda: env.relay)
    out = asyncio.run(hub.submit(_req(resume_job=prev.id, model="served-model")))
    assert "id" in out and len(calls) == 2  # the rule gave up, the decision loaded and sailed

    calls.clear()
    out = asyncio.run(hub.submit(_req(resume_job=prev.id, model="served-model", priority="later")))
    assert out == {"error": "bad_argument", "message": "priority must be 'urgent', 'normal' or 'background'"}
    assert len(calls) == 1  # the refusal stands before the decision's load, as today

    def broken():
        calls.append(1)
        raise RuntimeError("models.yaml unreadable")

    hub2 = Hub(lambda: env.store, broken, lambda: env.relay)
    with pytest.raises(RuntimeError, match="unreadable"):
        asyncio.run(hub2.submit(_req(resume_job=prev.id, model="served-model")))


# --- the data check ------------------------------------------------------------------------------


def test_the_request_must_be_plain_data(env):
    """The boundary test, 3, pinned on THIS act: the conftest switch runs the suite through
    the check, and a hand-built request carrying a live object fails at the act, not as a
    surprise on the other side of the boundary."""
    assert json.loads(json.dumps(_req(brief={"text": "x"})))  # the happy path is plain by shape
    with pytest.raises(TypeError, match="submit"):
        asyncio.run(env.hub.submit(_req(thinking=object())))
    assert not _rows(env.store)


def test_the_job_carries_the_config_it_was_decided_on_and_the_front_loads_no_second(env):
    """Nothing between the record and the task may raise. The front's task line used to load
    the config again (acceptance read of 7.7a): a models.yaml broken in that moment left a
    job with no task. The act keeps the registry it decided on beside the resolution, and the
    front's lines after ``hub.submit`` call ``_reg`` nowhere."""
    import inspect

    out = asyncio.run(env.hub.submit(_req()))
    # 7.10a: Hub.live is deleted — the live record is read from the store this test built, which
    # is where the accessor went to get it
    job = env.store.get(out["id"])
    assert job._registry is env.reg
    assert job._resolution.endpoint is env.ep
    # the front's body is launch.start_job now (7.10a); the same pin, the same meaning: nothing
    # after the submit call loads the config
    after = inspect.getsource(launch.start_job).split("await hub.submit(", 1)[1]
    assert "_reg(" not in after
