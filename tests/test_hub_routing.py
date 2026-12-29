"""Story 7.10d (spec design review 19, "The router's tools call acts"): one test per act of
``hub/routing.py`` — the act's reply equals what the tool answers for the same state (the tool
now calls the act; tests/router/test_mcp.py pins the tool side), and the reply round-trips as
plain data. The suite's CHECK_DATA already runs every act call through ``data_only``, so each
equality below IS the round trip; the explicit ``json.loads(json.dumps(...))`` names what the
act promises, as tests/test_hub_boundary.py does for the earlier acts.

The store and config setup is tests/router/test_mcp.py's: the conftest's redirected database
through ``boot.store`` (rotated per test, read at call time by the hub) and a monkeypatched
``Registry.load`` / ``Registry.probe`` holding the router entry and the real endpoints."""

import asyncio
import copy
import json

import pytest

from localagents import db
from localagents.hub import boot
from localagents.hub import routing
from localagents.registry import Defaults, Endpoint, Registry
from localagents import calibrate as calibrate_mod
from localagents.router import decision
from localagents.router import definitions as defsmod
from localagents.router import dispatch
from localagents.router import mcp as router
from localagents.router import scorecard


@pytest.fixture
def hub():
    """The process's hub, as the tools reach it: conftest rotated ``boot.store``, and the hub
    reads it and the config (through ``boot._reg``) at call time."""
    return boot.local()


def _fleet_config(monkeypatch):
    """test_mcp.py's ``_fleet_registry`` for one real endpoint: the router entry plus ``first``,
    one slot; the probe answers up with one served model."""
    entry = Endpoint(name="auto", base_url="", backend="router", decision_url="http://d3.test:8765")
    ep = Endpoint(name="first", base_url="http://first:8080", backend="llama.cpp")
    reg = Registry(path=None, endpoints={"auto": entry, "first": ep}, defaults=Defaults(),
                   raw={}, local={})
    monkeypatch.setattr(Registry, "load", staticmethod(lambda path=None: reg))

    async def probe(self, e):
        if e.is_router:
            return {"up": True, "models": [e.name], "router": True}
        return {"up": True, "models": ["model-a"], "context": {"model-a": 131_072},
                "slots": {"total": 1, "busy": 0}}

    monkeypatch.setattr(Registry, "probe", probe)
    return reg


def _named_job(store):
    """A queued named job on ``first``, as test_mcp.py's queue tests mint them."""
    return dispatch.new_job(store, priority="normal", task="t", model="model-a",
                            endpoint="first", base_url="http://first:8080", cwd="/w",
                            run_cwd="/w", isolation="none", backend="llama.cpp", host="local",
                            context=131_072)


def test_definitions_get_act(hub):
    """The act's reply is the tool's for the same state: version 1 and the default document on
    a fresh store (test_definitions_get_returns_current_version pins the tool's)."""
    act = asyncio.run(hub.definitions_get())
    assert act == {"version": 1, "document": defsmod.DEFAULT_DOCUMENT}
    assert asyncio.run(router.definitions()) == act
    assert json.loads(json.dumps(act)) == act


def test_definitions_save_act(hub):
    """The proposed document appended as v2 over the seeded default — the reply
    test_definitions_set_increments pins the tool answering — and the saved document reads
    back through the tool's get."""
    doc = copy.deepcopy(defsmod.DEFAULT_DOCUMENT)
    doc["complexity"]["instruction"] = "How much scope, and how much judgement?"
    act = asyncio.run(hub.definitions_save(doc))
    assert act == {"version": 2, "document": doc}
    assert asyncio.run(router.definitions()) == act
    assert json.loads(json.dumps(act)) == act


def _fake_scorer(monkeypatch, values):
    """A d3 stand-in on the act's seam (test_mcp.py's ``_fake_score``): the given values are
    the determined ones, every other dimension undetermined, as decision.score answers."""
    async def fake(client, url, model, text, defs, **kw):
        vals = dict(values)
        undetermined = {d for d in defsmod.DIMENSIONS if d not in vals}
        return decision.BriefScores(vals, {d: 0.9 for d in vals}, undetermined, False,
                                    {}, defs.version)

    monkeypatch.setattr(routing, "score", fake)


def test_dry_run_act(hub, monkeypatch, tmp_path):
    """The act's reply equals the tool's for the same state: the tool reads the brief file and
    hands the text over, the act scores it under both documents (test_mcp.py's
    test_definitions_dry_run_reports_moves_without_saving pins the tool's full reply with a
    move; here the scorer answers the same under both documents, so nothing moves)."""
    _fleet_config(monkeypatch)
    _fake_scorer(monkeypatch, {"complexity": 2, "language": "python"})
    path = str(tmp_path / "alpha.md")
    (tmp_path / "alpha.md").write_text("alpha: fix the parser\n")
    doc = copy.deepcopy(defsmod.DEFAULT_DOCUMENT)
    doc["complexity"]["instruction"] = "PROPOSED: how much scope and judgement?"
    briefs = [[path, "alpha: fix the parser\n"]]  # the act's key is the brief's name, as the tool's list holds it
    act = asyncio.run(hub.dry_run(doc, briefs))
    tool = asyncio.run(router.definitions(action="set", document=doc, dry_run=True,
                                          briefs=[path], cwd=str(tmp_path)))
    assert act == tool
    assert act["current_version"] == 1 and act["moved"] == []
    assert json.loads(json.dumps(act)) == act


def test_preflight_act(hub, monkeypatch):
    """The act's reply equals the tool's for the same state — and the ``avoid_job`` refusal is
    the act's: the fact it answers with comes from the store, so the check moved with it
    (test_mcp.py's test_preflight_returns_chosen_endpoint_and_served_id pins the tool's)."""
    _fleet_config(monkeypatch)
    _fake_scorer(monkeypatch, {"complexity": 2})
    request = {"text": "fix the parser", "priority": "normal", "avoid_job": None}
    act = asyncio.run(hub.preflight(request))
    tool = asyncio.run(router.preflight(task="fix the parser"))
    assert act == tool
    assert act["priority"] == "normal" and act["chosen"] is None
    assert json.loads(json.dumps(act)) == act

    refused = {"error": "bad_argument",
               "message": "avoid_job names no job with a recorded model: 'nope'"}
    assert asyncio.run(hub.preflight({**request, "avoid_job": "nope"})) == refused
    assert asyncio.run(router.preflight(task="t", avoid_job="nope")) == refused


def test_scorecard_view_act(hub):
    """The rows and their assembly over one served row: the act answers what the tool answers
    for the same state, with the two facts of the tool's probe-set read riding in the request."""
    conn = boot.store.conn
    eid = db.lookup_id(conn, "endpoints", name="ep", base_url="http://ep:1/v1",
                       backend="llama.cpp", host="local")
    mid = db.lookup_id(conn, "models", served_id="served")
    scorecard.get_or_create_row(conn, "ep", "served", eid, mid)
    request = {"endpoint": None, "recompute": False, "history": False,
               "installed": calibrate_mod.load_set().version, "labels": None}
    act = asyncio.run(hub.scorecard_view(request))
    assert act == asyncio.run(router.scorecard())
    assert [r["endpoint_name"] for r in act["rows"]] == ["ep"]
    assert json.loads(json.dumps(act)) == act


def test_explain_act(hub):
    """A named job (no ticket), a ticketed job and an unknown id: the act answers the three
    replies the tool answered (test_explain_returns_the_ticket_and_routed_by pins the routed
    job's full path through dispatch; here the ticket is the row one, as test_feedback's
    ``_ticket`` writes it)."""
    store = boot.store
    job = _named_job(store)

    named = asyncio.run(router.explain(job.id))
    assert named == asyncio.run(hub.explain(job.id))
    assert named["error"] == "no_ticket" and job.id in named["message"]

    version = defsmod.load(store.conn).version
    store.conn.execute(
        "INSERT INTO router_tickets (job_id, defs_version, scores, rows, divert)"
        " VALUES (?, ?, ?, '[]', 0)",
        (job.id, version,
         json.dumps({"values": {"complexity": 2}, "confidences": {}, "undetermined": [],
                     "truncated": False, "defs_version": version})))
    tool = asyncio.run(router.explain(job.id))
    act = asyncio.run(hub.explain(job.id))
    assert act == tool
    assert tool["endpoint"] == "first" and tool["model"] == "model-a"
    assert tool["routed_by"] is None  # a named job's row records no routing
    assert tool["ticket"]["scores"]["values"] == {"complexity": 2}
    assert json.loads(json.dumps(act)) == act

    unknown = asyncio.run(hub.explain("nope"))
    assert unknown == asyncio.run(router.explain("nope"))
    assert unknown == {"error": "unknown_job", "message": "unknown job 'nope'"}


def test_queue_view_act(hub, monkeypatch):
    """The endpoint filter and its ``unknown_endpoint`` refusal are the act's (they read the
    config); the view is ``dispatch.queue_view`` per endpoint, as the tool answered."""
    _fleet_config(monkeypatch)
    job = _named_job(boot.store)
    tool = asyncio.run(router.queue(endpoint="first"))
    act = asyncio.run(hub.queue_view({"endpoint": "first"}))
    assert act == tool
    [first] = act["endpoints"]
    assert first["endpoint"] == "first" and first["sessions"]["capacity"] == 1
    assert [r["job_id"] for r in first["queued"]] == [job.id]
    assert json.loads(json.dumps(act)) == act

    refused = asyncio.run(hub.queue_view({"endpoint": "nope"}))
    assert refused == {"error": "unknown_endpoint", "message": "no real endpoint named 'nope'"}
    assert asyncio.run(router.queue(endpoint="nope")) == refused


def test_drop_act(hub):
    """One queued job dropped by the act, one by the tool: the same reply for the same state
    (test_queue_lists_waiting_and_running_and_drops pins the tool's twice), the row written as
    it was, and a second drop of each answering False."""
    store = boot.store
    a, b = _named_job(store), _named_job(store)
    act = asyncio.run(hub.drop(a.id))
    tool = asyncio.run(router.queue(drop=b.id))
    assert act == {"dropped": True, "job_id": a.id}
    assert tool == {"dropped": True, "job_id": b.id}
    row = store.conn.execute("SELECT status, error FROM jobs WHERE id = ?", (a.id,)).fetchone()
    assert tuple(row) == ("dropped", "dropped by the queue tool")
    assert json.loads(json.dumps(act)) == act
    assert asyncio.run(hub.drop(a.id)) == {"dropped": False, "job_id": a.id}
    assert asyncio.run(router.queue(drop=b.id)) == {"dropped": False, "job_id": b.id}


def test_job_brief_act(hub):
    """The tool's two questions before the pointer read: a named job answers its row's task
    and cwd with ``ticketed: False``, a ticketed job ``True``, and an unknown id the
    ``unknown_job`` dict the verdict tool answers for one (tests/router/test_feedback.py
    pins the tool's flow over it)."""
    store = boot.store
    job = _named_job(store)
    out = asyncio.run(hub.job_brief(job.id))
    assert out == {"task": "t", "cwd": "/w", "ticketed": False}
    assert json.loads(json.dumps(out)) == out

    version = defsmod.load(store.conn).version
    store.conn.execute("INSERT INTO router_tickets (job_id, defs_version, scores, rows, divert)"
                       " VALUES (?, ?, '{}', '[]', 0)", (job.id, version))
    assert asyncio.run(hub.job_brief(job.id)) == {"task": "t", "cwd": "/w", "ticketed": True}

    unknown = asyncio.run(hub.job_brief("nope"))
    assert unknown == {"error": "unknown_job", "message": "no job 'nope'"}


def test_verdict_act(hub, monkeypatch):
    """The act's reply equals the tool's for the same state: a ticketed job's verdict rides
    without a brief (test_verdict_tool_answers_dicts pins the tool's); a ticketless job with
    the tool's resolved text is scored at verdict; and a ticketless job whose caller sent no
    brief at all is recorded unscored — ``no_brief`` (R3) — never a file read (7.10d)."""
    from localagents.router import feedback
    _fleet_config(monkeypatch)
    store = boot.store
    request = {"job_id": None, "accepted": True, "dimensions": None, "correction": None,
               "brief": None, "set_version": calibrate_mod.load_set().version}

    def _finished(job):
        """A verdict judges a finished job with a session (apply_verdict's own guards)."""
        job.status, job.started_at, job.finished_at = "succeeded", 100.0, 200.0
        job.changed()
        return job

    ticketed = _finished(_named_job(store))
    version = defsmod.load(store.conn).version
    store.conn.execute("INSERT INTO router_tickets (job_id, defs_version, scores, rows, divert)"
                       " VALUES (?, ?, '{}', '[]', 0)", (ticketed.id, version))
    act = asyncio.run(hub.verdict({**request, "job_id": ticketed.id}))
    tool = asyncio.run(router.verdict(job_id=ticketed.id, accepted=True))
    assert act == tool
    assert act["recorded"] is True and act["scored_at_verdict"] is False
    assert act["scored"] is True   # R3: the verdict rides with the ticket's scores
    assert json.loads(json.dumps(act)) == act

    async def fake_score(client, url, model, text, defs, **kw):
        undetermined = {d for d in defsmod.DIMENSIONS if d != "complexity"}
        return decision.BriefScores({"complexity": 3}, {"complexity": 0.9}, undetermined,
                                    False, {}, defs.version)

    monkeypatch.setattr(feedback, "score", fake_score)
    ticketless = _finished(_named_job(store))
    act = asyncio.run(hub.verdict({**request, "job_id": ticketless.id,
                                   "brief": {"text": "refactor the parser"}}))
    assert act["recorded"] is True and act["scored_at_verdict"] is True
    assert act["scored"] is True and "unscored" not in act

    bare = _finished(_named_job(store))
    out = asyncio.run(hub.verdict({**request, "job_id": bare.id}))
    assert out["recorded"] is True and out["scored"] is False
    assert out["unscored"] == "no_brief"
    assert store.conn.execute("SELECT COUNT(*) FROM verdicts WHERE job_id = ?",
                              (bare.id,)).fetchone()[0] == 1
    assert store.conn.execute("SELECT COUNT(*) FROM router_tickets WHERE job_id = ?",
                              (bare.id,)).fetchone()[0] == 0