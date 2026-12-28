"""Sampling parameters: per call on run_agent and local_complete, defaults per endpoint and model
in the config (set_sampling writes models.local.yaml's), written into every request by the shim.

The harnesses send no sampler settings beyond a token cap, so without these the backend's own
defaults decide; Strata leaves them to the caller and greedy-decodes (live check 2026-11-23).
"""

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
import yaml

from localagents import sampling, server
from localagents.registry import Registry, local_path
from localagents.shim import _apply_levers
from test_foreground_jobs import _reg, init, live, result, scripted  # noqa: F401 -- live is a fixture
from localagents.hub import boot

QWEN = {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0.0}


# ---- the keys ----

def test_a_good_dict_has_no_problems():
    assert sampling.check({**QWEN, "presence_penalty": 1.5, "frequency_penalty": -0.5,
                           "repetition_penalty": 1.05, "seed": 7}) == []
    assert sampling.check({"top_k": -1}) == [] and sampling.check({"top_k": 0}) == []


@pytest.mark.parametrize("bad,why", [
    ({"temprature": 0.6}, "unknown key 'temprature'"),
    ({"temperature": 70}, "temperature must be a number from 0.0 to 2.0"),
    ({"temperature": True}, "temperature must be"),
    ({"temperature": "0.6"}, "temperature must be"),
    ({"temperature": float("nan")}, "temperature must be"),
    ({"top_p": 0}, "top_p must be a number above 0.0"),
    ({"repetition_penalty": 0}, "repetition_penalty must be a number above 0.0"),
    ({"top_k": 1.5}, "top_k must be a whole number"),
    ({"top_k": -2}, "top_k must be a whole number"),
    ({"seed": -1}, "seed must be a whole number"),
    ({"min_p": 1.5}, "min_p must be"),
    ({"temperature": None}, "temperature must be"),
])
def test_a_bad_value_is_named(bad, why):
    errors = sampling.check(bad)
    assert len(errors) == 1 and why in errors[0], errors


def test_none_is_a_calls_value_only_and_a_non_dict_is_refused():
    assert sampling.check({"temperature": None}, allow_none=True) == []
    assert sampling.check([("temperature", 0.6)]) == ["sampling must be an object of sampler settings"]


def test_the_body_carries_both_names_of_the_repetition_penalty():
    assert sampling.wire({"repetition_penalty": 1.1, "top_k": 20}) == {
        "repetition_penalty": 1.1, "repeat_penalty": 1.1, "top_k": 20}


# ---- the defaults table ----

TABLE = {
    "*": {"*": {"temperature": 0.1, "seed": 1}, "qwen*": {"temperature": 0.3, "top_k": 3},
          "qwen-a": {"temperature": 0.5}},
    "ai1": {"*": {"temperature": 0.2, "min_p": 0.2}, "qwen*": {"temperature": 0.4},
            "qwen-a": {"temperature": 0.6}},
}


def test_the_more_specific_model_wins_then_the_named_endpoint():
    # exact over glob over *; at each model rank the named endpoint over *
    assert sampling.defaults_for(TABLE, "ai1", "qwen-a") == {"temperature": 0.6, "seed": 1, "min_p": 0.2, "top_k": 3}
    assert sampling.defaults_for(TABLE, "ai1", "qwen-b") == {"temperature": 0.4, "seed": 1, "min_p": 0.2, "top_k": 3}
    assert sampling.defaults_for(TABLE, "ai2", "qwen-a") == {"temperature": 0.5, "seed": 1, "top_k": 3}
    assert sampling.defaults_for(TABLE, "ai2", "gemma") == {"temperature": 0.1, "seed": 1}
    assert sampling.defaults_for(TABLE, "ai1", "gemma") == {"temperature": 0.2, "seed": 1, "min_p": 0.2}
    # an endpoint-wide default does not beat a model-specific one under '*'
    table = {**TABLE, "ai3": {"*": {"temperature": 0.25, "top_p": 0.9}}}
    assert sampling.defaults_for(table, "ai3", "qwen-a") == {"temperature": 0.5, "seed": 1, "top_k": 3, "top_p": 0.9}


def test_a_name_that_is_neither_the_id_nor_a_glob_does_not_apply():
    table = {"ai1": {"qwen": {"temperature": 0.6}}}
    assert sampling.defaults_for(table, "ai1", "qwen-a") == {}
    assert sampling.defaults_for({}, "ai1", "qwen-a") == {}


def test_the_call_overrides_per_key_and_its_none_drops_a_default():
    out = sampling.resolve(TABLE, "ai2", "gemma", {"temperature": 0.9, "seed": None, "top_p": 0.8})
    assert out == {"temperature": 0.9, "top_p": 0.8}


def test_the_sidecar_entry_replaces_the_files_and_a_bad_entry_is_skipped(capsys):
    raw = {"ai1": {"*": {"temperature": 0.2, "top_k": 5}, "m": {"temperature": 0.3}},
           "ai2": "not a mapping"}
    local = {"ai1": {"*": {"temperature": 0.7}, "bad": {"temperature": 9}}}
    table = sampling.read_table(raw, local)
    assert table == {"ai1": {"*": {"temperature": 0.7}, "m": {"temperature": 0.3}}}
    err = capsys.readouterr().err
    assert "'ai2' must map models to settings" in err
    assert "sampling 'ai1' / 'bad': sampling: temperature must be" in err
    assert sampling.read_table(["x"], None) == {}
    assert "sampling: must map endpoint names to models" in capsys.readouterr().err


def test_the_registry_reads_both_files(tmp_path):
    cfg = tmp_path / "models.yaml"
    cfg.write_text("endpoints:\n  ai1:\n    base_url: http://ai1:8080\n"
                   "sampling:\n  ai1:\n    '*': {temperature: 0.2}\n    m: {top_k: 20}\n")
    local_path(cfg).write_text("sampling:\n  ai1:\n    '*': {temperature: 0.7}\n")
    reg = Registry.load(cfg)
    assert reg.sampling == {"ai1": {"*": {"temperature": 0.7}, "m": {"top_k": 20}}}


# ---- the shim ----

def test_the_shim_writes_the_settings_over_what_the_harness_sent():
    body = {"model": "m", "temperature": 1.0, "messages": []}
    applied = _apply_levers(body, {"sampling": {"temperature": 0.6, "repetition_penalty": 1.05}})
    assert body["temperature"] == 0.6 and body["repetition_penalty"] == body["repeat_penalty"] == 1.05
    assert applied == {"sampling": {"temperature": 0.6, "repetition_penalty": 1.05}}


def test_no_settings_leave_the_body_alone():
    body = {"model": "m", "temperature": 1.0}
    assert _apply_levers(body, {"effort": "low"}) == {"effort": "low"}
    assert body == {"model": "m", "temperature": 1.0, "reasoning_effort": "low"}


def test_effort_on_the_messages_api_also_goes_in_anthropics_own_key():
    """basalt 0.7.3's /v1/messages reads `output_config.effort` and ignores `reasoning_effort`
    (probed 2026-12-14); the other backends ignore the former, which Claude Code sends anyway.
    What the session already put in `output_config` is kept, its effort replaced."""
    body = {"model": "m", "output_config": {"effort": "high", "format": "x"}}
    assert _apply_levers(body, {"effort": "low"}, messages_api=True) == {"effort": "low"}
    assert body == {"model": "m", "reasoning_effort": "low", "output_config": {"effort": "low", "format": "x"}}
    body = {"model": "m", "output_config": "junk"}
    _apply_levers(body, {"effort": "medium"}, messages_api=True)
    assert body["output_config"] == {"effort": "medium"}
    body = {"model": "m"}
    _apply_levers(body, {"sampling": {"temperature": 0.6}}, messages_api=True)
    assert "output_config" not in body  # no effort, nothing written


# ---- run_agent ----

def _with_defaults(live, table):
    live.reg = _reg()
    live.reg.sampling = table


def _run(monkeypatch, **kw):
    seen = []
    scripted(monkeypatch, [init(), result("done")], then_hang=False, seen=seen)
    out = asyncio.run(server.run_agent(task="t", model="served-model", wait_s=5, timeout_s=5, **kw))
    assert out["status"] == "succeeded", out
    return boot.store.get(out["id"])


def test_a_job_gets_the_configs_defaults_with_the_calls_values_over_them(live, monkeypatch):
    _with_defaults(live, {"e": {"served-*": dict(QWEN)}})
    job = _run(monkeypatch, sampling={"temperature": 0.8, "min_p": None})
    assert job.levers == {"sampling": {"temperature": 0.8, "top_p": 0.95, "top_k": 20}}
    assert "sampling=temperature=0.8,top_p=0.95,top_k=20" in job.transcript_tail(0)


def test_a_job_with_neither_sends_none(live, monkeypatch):
    job = _run(monkeypatch)
    assert job.levers is None and "sampling=" not in job.transcript_tail(0)


def test_another_endpoints_defaults_do_not_reach_the_job(live, monkeypatch):
    _with_defaults(live, {"other": {"*": {"temperature": 0.1}}})
    assert _run(monkeypatch).levers is None


def test_a_resume_keeps_the_calls_values_and_reads_the_defaults_again(live, monkeypatch):
    _with_defaults(live, {"e": {"*": {"top_k": 20}}})
    seen = []
    scripted(monkeypatch, [init(), result("done")], then_hang=False, seen=seen)

    async def go():
        first = await server.run_agent(task="t", model="served-model", wait_s=5, timeout_s=5,
                                       sampling={"temperature": 0.3})
        live.reg.sampling = {"e": {"*": {"top_k": 40}}}  # the defaults changed in between
        kept = await server.run_agent(task="more", resume_job=first["id"], wait_s=5, timeout_s=5)
        changed = await server.run_agent(task="more", resume_job=kept["id"], wait_s=5, timeout_s=5,
                                         sampling={"temperature": 0.9})
        return first, kept, changed

    outs = asyncio.run(go())
    assert [o["status"] for o in outs] == ["succeeded"] * 3, outs
    assert [boot.store.get(o["id"]).levers["sampling"] for o in outs] == [
        {"top_k": 20, "temperature": 0.3}, {"top_k": 40, "temperature": 0.3}, {"top_k": 40, "temperature": 0.9}]


@pytest.mark.parametrize("bad", [{"temperature": 70}, {"temp": 0.6}, "temperature=0.6"])
def test_run_agent_refuses_bad_settings_before_any_job_exists(live, bad):
    before = boot.store.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    out = asyncio.run(server.run_agent(task="t", model="served-model", sampling=bad))
    assert out["error"] == "bad_argument" and "sampling" in out["message"], out
    assert boot.store.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == before


# ---- local_complete ----

class _Upstream:
    def __init__(self, monkeypatch):
        self.bodies = []

        async def send(client, request, **kw):
            self.bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}]}, request=request)

        monkeypatch.setattr(httpx.AsyncClient, "send", send)


def test_local_complete_sends_the_defaults_and_the_calls_values(live, monkeypatch):
    _with_defaults(live, {"e": {"*": {"top_k": 20, "temperature": 0.6}}})
    up = _Upstream(monkeypatch)
    out = asyncio.run(server.local_complete(prompt="hi", model="served-model",
                                            sampling={"repetition_penalty": 1.05}, temperature=0.2))
    body = up.bodies[-1]
    assert (body["top_k"], body["temperature"], body["repetition_penalty"], body["repeat_penalty"]) == (20, 0.2, 1.05, 1.05)
    assert out["sampling"] == {"top_k": 20, "temperature": 0.2, "repetition_penalty": 1.05}


def test_local_complete_without_any_sends_no_sampler_key(live, monkeypatch):
    up = _Upstream(monkeypatch)
    out = asyncio.run(server.local_complete(prompt="hi", model="served-model"))
    assert not set(up.bodies[-1]) & (set(sampling.KEYS) | {"repeat_penalty"})
    assert "sampling" not in out


@pytest.mark.parametrize("kw,why", [
    ({"temperature": 0.2, "sampling": {"temperature": 0.3}}, "disagree"),
    ({"temperature": 7.0}, "temperature must be"),
    ({"sampling": {"top_q": 0.3}}, "unknown key"),
])
def test_local_complete_refuses_without_a_request(live, monkeypatch, kw, why):
    up = _Upstream(monkeypatch)
    out = asyncio.run(server.local_complete(prompt="hi", model="served-model", **kw))
    assert out["error"] == "bad_argument" and why in out["message"], out
    assert up.bodies == []


# ---- set_sampling and list_models ----

HAND_WRITTEN = """# the operator's own file, comments and all
endpoints:
  ai1:
    base_url: http://ai1:8080
    backend: strata
  ai2:
    base_url: http://ai2:8080
  auto:
    backend: router
    decision_url: http://d3:8000
"""


@pytest.fixture
def fleet(monkeypatch):
    cfg = os.environ["LOCALAGENTS_CONFIG"]
    with open(cfg, "w") as fh:
        fh.write(HAND_WRITTEN)
    served = {"ai1": ["qwen3.8-flash-next-iq3_s"], "ai2": ["inkling-2-mini"]}

    async def probe(self, ep):
        return {"up": True, "models": served.get(ep.name, [])}

    monkeypatch.setattr(Registry, "probe", probe)
    return cfg


def _sidecar(cfg):
    return yaml.safe_load(local_path(Path(cfg)).read_text())


def test_set_sampling_persists_to_the_sidecar_and_reports_what_each_model_gets(fleet):
    out = asyncio.run(server.set_sampling(endpoint="ai1", model="qwen3.8-*", sampling=QWEN))
    assert out["ok"] and out["entry"] == QWEN
    assert out["effective"] == {"ai1": {"qwen3.8-flash-next-iq3_s": QWEN}}
    assert _sidecar(fleet)["sampling"] == {"ai1": {"qwen3.8-*": QWEN}}
    assert open(fleet).read() == HAND_WRITTEN  # models.yaml is never rewritten
    assert Registry.load().sampling == {"ai1": {"qwen3.8-*": QWEN}}


def test_set_sampling_for_every_endpoint_and_list_models_shows_the_defaults(fleet):
    asyncio.run(server.set_sampling(endpoint="*", sampling={"temperature": 0.7}))
    out = asyncio.run(server.set_sampling(endpoint="ai1", model="qwen3.8-*", sampling={"top_k": 20}))
    assert out["effective"] == {"ai1": {"qwen3.8-flash-next-iq3_s": {"temperature": 0.7, "top_k": 20}}}
    listed = asyncio.run(server.list_models())["endpoints"]
    assert listed["ai1"]["sampling"] == {"qwen3.8-flash-next-iq3_s": {"temperature": 0.7, "top_k": 20}}
    assert listed["ai2"]["sampling"] == {"inkling-2-mini": {"temperature": 0.7}}
    assert "sampling" not in listed["auto"]


def test_omitting_sampling_removes_the_entry_and_keeps_the_sidecars_endpoints(fleet):
    asyncio.run(server.register_endpoint(name="ai9", base_url="http://ai9:8080"))
    asyncio.run(server.set_sampling(endpoint="ai1", model="m", sampling={"temperature": 0.6}))
    out = asyncio.run(server.set_sampling(endpoint="ai1", model="m"))
    assert out["ok"] and out["entry"] is None
    side = _sidecar(fleet)
    assert "sampling" not in side and side["endpoints"]["ai9"]["base_url"] == "http://ai9:8080"


def test_an_empty_entry_overrides_the_hand_written_one(fleet):
    with open(fleet, "a") as fh:
        fh.write("sampling:\n  ai2:\n    '*': {temperature: 0.2}\n")
    out = asyncio.run(server.set_sampling(endpoint="ai2", sampling={}))
    assert out["effective"] == {"ai2": {"inkling-2-mini": {}}}
    out = asyncio.run(server.set_sampling(endpoint="ai2"))  # removed: the file's applies again
    assert out["effective"] == {"ai2": {"inkling-2-mini": {"temperature": 0.2}}}


@pytest.mark.parametrize("kw,why", [
    ({"endpoint": "ai7", "sampling": {"temperature": 0.6}}, "no endpoint 'ai7'"),
    ({"endpoint": "auto", "sampling": {"temperature": 0.6}}, "router entry"),
    ({"endpoint": "ai1", "sampling": {"temperature": None}}, "temperature must be"),
    ({"endpoint": "ai1", "sampling": {"temp": 0.6}}, "unknown key"),
    ({"endpoint": "ai1", "model": "", "sampling": {"temperature": 0.6}}, "model must be"),
])
def test_set_sampling_refuses_without_writing(fleet, kw, why):
    out = asyncio.run(server.set_sampling(**kw))
    assert out["error"] == "bad_argument" and why in out["message"], out
    assert not local_path(Path(fleet)).exists()


def test_the_stub_records_sampling(tmp_path, monkeypatch):
    from localagents.router import stubmcp

    log = tmp_path / "stub.jsonl"
    monkeypatch.setenv("LOCALAGENTS_STUB_LOG", str(log))
    asyncio.run(stubmcp.run_agent(task="t", sampling={"temperature": 0.6}))
    asyncio.run(stubmcp.local_complete(prompt="p", sampling={"top_k": 20}))
    recs = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["args"]["sampling"] for r in recs] == [{"temperature": 0.6}, {"top_k": 20}]


# ---- the 4dd1df5 review (DeepSeek-V4.1-Flash, job 6aaf5835) ----

@pytest.mark.parametrize("key,value", [("top_k", 10**400), ("seed", 10**400), ("temperature", 10**400),
                                       ("seed", 10**5000), ("top_k", -10**400)],
                         ids=["top_k-1e400", "seed-1e400", "temperature-1e400", "seed-1e5000", "top_k-neg1e400"])
def test_an_integer_too_large_for_a_float_is_refused_not_raised(key, value):
    errors = sampling.check({key: value})
    assert len(errors) == 1 and f"{key} must be" in errors[0], errors


def test_a_huge_integer_in_the_config_is_skipped_not_raised(capsys):
    assert sampling.read_table({"ai1": {"*": {"top_k": 10**400}}}, None) == {}
    assert "ignoring the entry" in capsys.readouterr().err


def test_run_agent_refuses_a_huge_integer_before_any_job_exists(live):
    before = boot.store.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    out = asyncio.run(server.run_agent(task="t", model="served-model", sampling={"seed": 10**400}))
    assert out["error"] == "bad_argument" and "seed" in out["message"], out
    assert boot.store.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == before


@pytest.mark.parametrize("bad", ["temperature=0.6", ["top_k"], 42])
def test_local_complete_refuses_a_sampling_that_is_no_object_even_beside_temperature(live, monkeypatch, bad):
    up = _Upstream(monkeypatch)
    out = asyncio.run(server.local_complete(prompt="hi", model="served-model", sampling=bad, temperature=0.5))
    assert out["error"] == "bad_argument" and "sampling must be an object" in out["message"], out
    assert up.bodies == []


def test_every_description_and_doc_names_each_key_and_effort_from_their_one_owner():
    """The keys and the efforts live in sampling.py; the tool descriptions are written from it,
    and the prose copies (docs/using.md, models.example.yaml) are held to it here."""
    from localagents import clients

    root = Path(__file__).resolve().parents[1]
    props = {name: server.mcp._tool_manager.get_tool(name).parameters["properties"]
             for name in ("run_agent", "local_complete", "set_sampling")}
    for text in (props["run_agent"]["sampling"]["description"], props["local_complete"]["sampling"]["description"],
                 props["set_sampling"]["sampling"]["description"],
                 *(clients.run_agent_args(c)["sampling"] for c in clients.CLIENTS)):
        assert sampling.keys_text() in text
    for text in (props["run_agent"]["effort"]["description"], props["local_complete"]["effort"]["description"]):
        assert sampling.efforts_text() in text
    using = (root / "docs" / "using.md").read_text()
    section = using[using.index("### Sampling"):]
    example = (root / "models.example.yaml").read_text()
    for key in sampling.KEYS:
        assert f"`{key}`" in section and key in example, key
    effort_paragraph = using[using.index("`run_agent(effort=...)`"):using.index("### Sampling")]
    assert all(f"`{e}`" in effort_paragraph for e in sampling.EFFORTS)
