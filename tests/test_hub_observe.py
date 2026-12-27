"""Story 7.8a: the relay's request observer is the hub's (spec design review 17).

The hub installs it where ``wait_turn`` builds a grant (hub/turn.py -> hub/observe.py), and the
relay stops calling it once the job is done (shim.py): the observer ends with the job, not with
the harness's process. The counter's own rule — a new checkpoint counts once, the same
checkpoint again not at all — is pinned where it was pinned before the move, in
tests/test_opencode_harness.py::test_new_checkpoints_are_compactions; it is not duplicated here."""

import asyncio
import json

import httpx
import pytest

from localagents import jobs
from localagents.hub import observe
from localagents.shim import Shim

from test_hub_turn import _req, env  # noqa: F401 -- env is the turn tests' store+FakeReg+FakeShim fixture

# --- install: wait_turn puts the observer on the record with the grant ---


def test_a_granted_opencode_job_gets_an_observer_and_a_granted_claude_code_job_none(env):
    oc = asyncio.run(env.hub.submit(_req(harness="opencode", admit="force")))
    assert asyncio.run(env.hub.wait_turn(oc["id"]))["turn"] == "granted"
    assert isinstance(env.store.get(oc["id"])._on_request, observe.CompactionCounter)

    cc = asyncio.run(env.hub.submit(_req(admit="force")))
    assert asyncio.run(env.hub.wait_turn(cc["id"]))["turn"] == "granted"
    assert env.store.get(cc["id"])._on_request is None


# --- the relay: it calls the observer only while the job is not done ---


@pytest.fixture
def store():
    s = jobs.JobStore()
    yield s
    s.close()


def _relay_checkpoint(job, first_user):
    """One relayed OpenAI request whose first user message opens with ``first_user``, driven
    the way tests/test_shim_openai.py drives the real handler: a canned upstream 200, nothing
    of the relay's own logic bypassed."""
    from starlette.requests import Request

    body = {"model": "m", "messages": [{"role": "system", "content": "s"},
                                       {"role": "user", "content": first_user}]}
    raw = json.dumps(body).encode()

    async def send(upstream, stream=True):
        return httpx.Response(200, json={"choices": []}, request=upstream)

    shim = Shim(lambda jid: job)
    shim._client.send = send

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {"type": "http", "method": "POST", "headers": [(b"content-type", b"application/json")],
             "path": f"/job/{job.id}/v1/chat/completions", "query_string": b"", "root_path": "",
             "path_params": {"job_id": job.id, "path": "v1/chat/completions"}}

    async def drive():
        resp = await shim.relay(Request(scope, receive))
        return resp.status_code

    return asyncio.run(drive())


def test_the_relay_calls_the_observer_of_a_live_job_and_of_a_done_one_never(store):
    job = store.new(task="t", model="m", endpoint="e", base_url="http://x:8080",
                    backend="llama.cpp", host="local", cwd="/tmp", run_cwd="/tmp",
                    isolation="none", harness="opencode")
    observe.install(job)  # the way wait_turn does, never by building the class here
    assert _relay_checkpoint(job, observe.CHECKPOINT + " a state") == 200
    assert job.compactions == 1
    job.status = "succeeded"  # done (jobs.TERMINAL_STATUSES): the observer ends with the job
    assert _relay_checkpoint(job, observe.CHECKPOINT + " another state") == 200
    assert job.compactions == 1
