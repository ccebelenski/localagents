"""R3: the main server's ``verdict`` tool — a plain verdict on a finished job, through the real
front (``server.verdict``) over the store and config the suite's conftest redirects — and the
router server's tool answering the same for the same job (one shared function,
localagents/verdicts.py).

The store is ``boot.store``: this module imports the server at load, so the conftest's rotated
store is the one the hub reads (the hub reads it at call time). The probe is faked as
tests/test_hub_record.py does."""

import asyncio
import os
import time
from pathlib import Path

from localagents import db, server
from localagents.hub import boot
from localagents.registry import Registry


def _config(text):
    cfg = Path(os.environ["LOCALAGENTS_CONFIG"])
    cfg.write_text(text)
    return cfg


def _ids(conn, name="ai1", served_id="m"):
    eid = db.lookup_id(conn, "endpoints", name=name, base_url=f"http://{name}",
                       backend="vllm", host="h")
    mid = db.lookup_id(conn, "models", served_id=served_id)
    return eid, mid


def _job(conn, jid, eid, mid, *, status="succeeded", task="refactor the parser",
         cwd="/nowhere"):
    """A jobs row the verdict tools judge: by default a finished job with a session, on the
    endpoint and model above; ``status="running"`` leaves it unfinished."""
    now = time.time()
    conn.execute(
        "INSERT INTO jobs (id, endpoint_id, model_id, task, cwd, isolation, status, created_at,"
        " started_at, finished_at) VALUES (?, ?, ?, ?, ?, 'none', ?, ?, ?, ?)",
        (jid, eid, mid, task, cwd, status, now - 300.0, now - 200.0,
         now - 100.0 if status == "succeeded" else None))


def _fake_probe(monkeypatch, served):
    async def probe(self, ep):
        return {"up": True, "models": served.get(ep.name, [])}

    monkeypatch.setattr(Registry, "probe", probe)


def test_a_named_job_without_a_router_entry_is_recorded_and_counted(monkeypatch):
    """A finished job that named its model, with NO router entry in the config: the verdict is
    recorded unscored (no_router_entry) and counted in list_models' record — accepted, then a
    rejecting verdict replacing it."""
    _config("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n")
    _fake_probe(monkeypatch, {"ai1": ["m"]})
    store = boot.store
    eid, mid = _ids(store.conn, "ai1", "m")
    _job(store.conn, "j1", eid, mid)

    out = asyncio.run(server.verdict(job_id="j1", accepted=True))
    assert out["recorded"] is True and out["scored"] is False
    assert out["unscored"] == "no_router_entry" and out["scored_at_verdict"] is False
    assert store.conn.execute("SELECT COUNT(*) FROM router_tickets").fetchone()[0] == 0
    got = asyncio.run(server.list_models())["endpoints"]["ai1"]["record"]
    assert got["m"]["accepted"] == 1

    out = asyncio.run(server.verdict(job_id="j1", accepted=False))
    assert out["recorded"] is True
    got = asyncio.run(server.list_models())["endpoints"]["ai1"]["record"]
    assert got["m"]["rejected"] == 1 and "accepted" not in got["m"]


def test_a_verdict_when_scoring_is_unavailable_is_recorded_unscored():
    """A router entry whose scoring service refuses the connection (decision_url at a closed
    port): the verdict is recorded, unscored decision_unavailable."""
    _config("endpoints:\n  auto:\n    backend: router\n    decision_url: http://127.0.0.1:9/v1\n")
    store = boot.store
    eid, mid = _ids(store.conn, "auto", "m")
    _job(store.conn, "j1", eid, mid)
    out = asyncio.run(server.verdict(job_id="j1", accepted=True))
    assert out["recorded"] is True and out["scored"] is False
    assert out["unscored"] == "decision_unavailable"
    assert store.conn.execute("SELECT COUNT(*) FROM router_tickets").fetchone()[0] == 0


def test_an_unknown_job_answers_unknown_job():
    out = asyncio.run(server.verdict(job_id="nope", accepted=True))
    assert out == {"error": "unknown_job", "message": "no job 'nope'"}


def test_a_job_still_running_answers_job_not_finished():
    store = boot.store
    eid, mid = _ids(store.conn, "ai1", "m")
    _job(store.conn, "j1", eid, mid, status="running")
    out = asyncio.run(server.verdict(job_id="j1", accepted=True))
    assert out["error"] == "job_not_finished"


def test_the_router_server_tool_answers_the_same(monkeypatch):
    """One shared function (localagents/verdicts.py): the router server's verdict tool answers
    the same dict for the same job — a ticketless job, no router entry: unscored,
    no_router_entry."""
    from localagents.router import mcp as router_server
    store = boot.store
    eid, mid = _ids(store.conn, "ai1", "m")
    _job(store.conn, "j1", eid, mid)
    mine = asyncio.run(server.verdict(job_id="j1", accepted=True))
    theirs = asyncio.run(router_server.verdict(job_id="j1", accepted=True))
    assert theirs == mine

def test_the_router_tools_description_says_a_verdict_may_be_recorded_unscored():
    """Both reviews of R3: the router server's `verdict` still said a named job's brief "is
    scored by d3 now", which is no longer always so. Its description names the unscored record
    and the two reply keys that say it."""
    from localagents.router import mcp as router_mcp

    text = router_mcp.verdict.__doc__
    assert "recorded without scores" in text
    assert "`scored`" in text and "`unscored`" in text
