"""`backend: maya`. Maya 1.2.9 writes strata's documents (the captures under
tests/fixtures/monitor/maya/, taken 2026-12-14 from a server serving hy4-flash), so the kind
reads through strata's two parsers; what is Maya's own is its name in `/metrics`
(`engine.maya_version`), which `check --url` reads, and its overflow wording (test_shim_openai).
"""
import asyncio
import json

import httpx

from localagents import install_check as ic
from localagents import registry
from localagents.monitor import read, rows
from localagents.registry import Defaults, Endpoint, Registry, backend_kind, fetch_metrics, fetch_metrics_doc

from monitor_fixtures import MAYA_AI2, MONITOR, STRATA_AI2, doc, serve

URL = "http://10.0.0.60:8080"
EP = Endpoint(name="ai2", base_url=URL, backend="maya")
M1 = "maya/ai2_metrics_1.json"


def _probe(monkeypatch, routes, backend="maya"):
    seen = serve(monkeypatch, URL, routes)
    reg = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    return asyncio.run(reg.probe(Endpoint(name="ai2", base_url=URL, backend=backend))), seen


def test_kind_and_one_reading():
    assert backend_kind("maya") == "maya" and backend_kind("Maya") == "maya"
    assert registry.JSON_METRICS["maya"] == registry.JSON_METRICS["strata"]  # one owner of the reading
    assert "maya" in read.COUNTER_BACKENDS


def test_probe_reads_maya(monkeypatch):
    p, seen = _probe(monkeypatch, MAYA_AI2)
    assert p["up"] is True and p["models"] == ["hy4-flash"]
    assert p["context"] == {"hy4-flash": 262144} and p["context_source"] == "maya:/props n_ctx"
    assert p["slots"] == {"total": 1, "busy": 0, "free": 1}
    assert p["metrics"] is True and p["load"] == {"requests_waiting": 0}
    assert p["backend_sampling"] == {"temperature": 0.9, "top_p": 1.0}
    assert "hint" not in p and "/health" not in seen


def test_counters_and_rows(monkeypatch):
    d = doc(M1)
    t = d["totals"]
    serve(monkeypatch, URL, {"/metrics": M1})
    assert asyncio.run(fetch_metrics_doc(EP)) == ("maya", d)
    counters = asyncio.run(fetch_metrics(EP))
    assert counters == registry.parse_strata_metrics(d)
    assert counters["prompt_tokens"] == float(t["prompt_tokens"] - t["reused"])
    assert counters["prompt_tokens_cached"] == float(t["reused"]) and counters["generated_tokens"] == float(t["output_tokens"])
    p, _ = _probe(monkeypatch, MAYA_AI2)
    r = rows.probe_to_rows(1, None, p, ("maya", d), 0.0)
    assert r.probe["state"] == "idle" and r.probe["since"] == t["since"] and r.probe["requests_running"] == 0
    assert r.counters["generated_tokens"] == float(t["output_tokens"])
    hw = d["hardware"]
    assert r.hardware["gpu_mem_total"] == float(hw["gpu_mem_total"]) and r.hardware["ram_total"] == float(hw["ram_total"])
    assert r.hardware["disk_write_mb"] == float(hw["disk_write_mb"])


REAL_CLIENT = httpx.AsyncClient


def _identify(monkeypatch, routes, url="http://10.0.0.7:8080"):
    real = REAL_CLIENT

    def handler(req):
        status, body = routes.get(req.url.path, (404, {}))
        return httpx.Response(status, json=body)

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(handler)}))
    return asyncio.run(ic.identify(url))


def _captured(table):
    return {route: (200, json.loads((MONITOR / name).read_text())) for route, name in table.items()}


def test_check_url_names_maya(monkeypatch):
    out = _identify(monkeypatch, _captured(MAYA_AI2))
    assert out["backend"] == "maya" and out["up"]
    assert out["entry"] == "  maya-7:\n    base_url: http://10.0.0.7:8080\n    backend: maya\n    host: maya-7"
    assert out["context"] == {"hy4-flash": 262144} and out["slots"] == {"total": 1, "busy": 0, "free": 1}
    assert out["notes"] == []


def test_check_url_does_not_call_a_strata_maya(monkeypatch):
    assert _identify(monkeypatch, _captured(STRATA_AI2))["backend"] == "strata"
    # a JSON /metrics with no maya_version, and one whose engine is not an object: not maya
    routes = _captured(MAYA_AI2)
    for engine in ({"version": "x"}, [], "maya", {"maya_version": 3}):
        routes["/metrics"] = (200, {**routes["/metrics"][1], "engine": engine})
        assert _identify(monkeypatch, routes)["backend"] == "other"


def test_a_declared_strata_that_carries_max_model_len_is_still_read_as_strata(monkeypatch):
    """Strata 0.1.70 puts `max_model_len` (vLLM's field) in /v1/models; the prober took that for
    a vLLM whatever the entry declared, so the box showed no slots and an empty load. The entry's
    declaration decides for the JSON-metrics kinds; an undeclared (`other`) one is still sniffed."""
    routes = {**STRATA_AI2, "/v1/models": "strata/ai1_models_2.json"}
    p, seen = _probe(monkeypatch, routes, backend="strata")
    assert p["context_source"] == "strata:/props n_ctx" and p["slots"] == {"total": 1, "busy": 0, "free": 1}
    assert p["load"] == {"requests_waiting": 0} and "/props" in seen
    p, _ = _probe(monkeypatch, routes, backend="other")
    assert p["context_source"] == "vllm:max_model_len"
