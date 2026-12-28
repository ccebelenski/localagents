"""The caller's reasoning effort on run_agent and local_complete.

The lever existed below run_agent (router 9d: start_job, the runner, both harnesses and the
shim take it; the calibration facts probe used it), but no tool argument reached it, so a
coordinator could only run a model at its default. ``effort`` is now a run_agent and
local_complete argument: low | medium | high, anything else bad_argument, None the model's own.
"""

import asyncio
import json

import httpx
import pytest

from localagents import server
from test_foreground_jobs import _reg, init, live, result, scripted  # noqa: F401 -- live is a fixture
from localagents.hub import boot


def _job_count():
    return boot.store.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]


def test_effort_reaches_the_session_the_shim_and_the_start_line(live, monkeypatch):
    seen = []
    scripted(monkeypatch, [init(), result("done")], then_hang=False, seen=seen)
    out = asyncio.run(server.run_agent(task="t", model="served-model", wait_s=5, timeout_s=5, effort="low"))
    assert out["status"] == "succeeded", out
    job = boot.store.get(out["id"])
    assert seen[0].effort == "low"  # Claude Code's --effort
    assert job.levers == {"effort": "low"}  # what the shim writes into each relayed body
    assert "effort=low" in job.transcript_tail(0)


def test_no_effort_leaves_the_models_default(live, monkeypatch):
    seen = []
    scripted(monkeypatch, [init(), result("done")], then_hang=False, seen=seen)
    out = asyncio.run(server.run_agent(task="t", model="served-model", wait_s=5, timeout_s=5))
    job = boot.store.get(out["id"])
    assert seen[0].effort is None and job.levers is None
    assert "effort=" not in job.transcript_tail(0)


def test_a_resume_keeps_the_effort_unless_the_call_passes_one(live, monkeypatch):
    seen = []
    scripted(monkeypatch, [init(), result("done")], then_hang=False, seen=seen)

    async def go():
        first = await server.run_agent(task="t", model="served-model", wait_s=5, timeout_s=5, effort="high")
        kept = await server.run_agent(task="more", resume_job=first["id"], wait_s=5, timeout_s=5)
        changed = await server.run_agent(task="more", resume_job=kept["id"], wait_s=5, timeout_s=5,
                                         effort="medium")
        return first, kept, changed

    outs = asyncio.run(go())
    assert [o["status"] for o in outs] == ["succeeded"] * 3, outs
    assert [o.effort for o in seen] == ["high", "high", "medium"]
    assert [boot.store.get(o["id"]).levers for o in outs] == [{"effort": e} for e in ("high", "high", "medium")]


@pytest.mark.parametrize("bad", ["max", "xhigh", "LOW", "", 3, True])
def test_run_agent_refuses_an_effort_it_does_not_know_before_any_job_exists(live, bad):
    before = _job_count()
    out = asyncio.run(server.run_agent(task="t", model="served-model", effort=bad))
    assert out["error"] == "bad_argument" and "effort" in out["message"], out
    assert _job_count() == before


class _Upstream:
    def __init__(self, monkeypatch):
        self.bodies = []

        async def send(client, request, **kw):
            self.bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}]}, request=request)

        monkeypatch.setattr(httpx.AsyncClient, "send", send)


def test_local_complete_writes_the_effort_into_the_body(live, monkeypatch):
    up = _Upstream(monkeypatch)
    out = asyncio.run(server.local_complete(prompt="hi", model="served-model", effort="medium"))
    assert out["text"] == "ok"
    assert up.bodies[-1]["reasoning_effort"] == "medium"
    assert up.bodies[-1]["output_config"] == {"effort": "medium"}  # /v1/messages: Anthropic's key too


def test_local_complete_without_effort_sends_no_such_key(live, monkeypatch):
    up = _Upstream(monkeypatch)
    asyncio.run(server.local_complete(prompt="hi", model="served-model"))
    assert "reasoning_effort" not in up.bodies[-1] and "output_config" not in up.bodies[-1]


def test_local_complete_refuses_an_unknown_effort_without_a_request(live, monkeypatch):
    up = _Upstream(monkeypatch)
    out = asyncio.run(server.local_complete(prompt="hi", model="served-model", effort="max"))
    assert out["error"] == "bad_argument" and "effort" in out["message"]
    assert up.bodies == []


def test_both_tools_describe_effort_in_their_schema():
    for name in ("run_agent", "local_complete"):
        text = server.mcp._tool_manager.get_tool(name).parameters["properties"]["effort"]["description"]
        assert text.startswith("Reasoning effort: low | medium | high (unset: the model's default)"), name


def test_the_stub_records_effort(tmp_path, monkeypatch):
    from localagents.router import stubmcp

    log = tmp_path / "stub.jsonl"
    monkeypatch.setenv("LOCALAGENTS_STUB_LOG", str(log))
    asyncio.run(stubmcp.run_agent(task="t", effort="low"))
    asyncio.run(stubmcp.local_complete(prompt="p", effort="high"))
    recs = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["args"]["effort"] for r in recs] == ["low", "high"]
