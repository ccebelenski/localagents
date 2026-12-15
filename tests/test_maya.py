"""`backend: maya`. Maya 1.2.9 writes strata's documents (the captures under
tests/fixtures/monitor/maya/, taken 2026-12-14 from a server serving hy4-flash), so the kind
reads through strata's two parsers; what is Maya's own is its name in `/metrics`
(`engine.maya_version`), which `check --url` reads, and its overflow wording (test_shim_openai).
"""
import asyncio
import json
import math
import re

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


# ---- the cross-model review of 489d61f..2a35c17 (Qwen3.8-Flash-Next, construct-it), pinned ----

def test_review_an_oversized_sampler_default_is_not_reported_and_the_endpoint_stays_up(monkeypatch):
    """`math.isfinite(10**400)` raised OverflowError out of the probe, which reported a box that
    answered everything as down. The server's number has one rule (`registry._number`)."""
    assert registry._props_sampling({"params": {"temperature": 10**400, "top_p": 0.9, "top_k": float("inf")}}) == {"top_p": 0.9}
    props = doc("maya/ai2_props_1.json")
    props["default_generation_settings"]["params"]["temperature"] = 10**400
    serve(monkeypatch, URL, MAYA_AI2)
    served = httpx.AsyncClient.get

    async def get(self, url, **kw):
        if url.endswith("/props"):
            return httpx.Response(200, content=json.dumps(props).encode(), request=httpx.Request("GET", url))
        return await served(self, url, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    reg = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    p = asyncio.run(reg.probe(EP))
    assert p["up"] is True and p["context"] == {"hy4-flash": 262144} and p["backend_sampling"] == {"top_p": 1.0}


def test_review_a_nan_gauge_does_not_take_a_vllm_down(monkeypatch):
    """Pre-existing, found by the same review: `int(NaN)` on a Prometheus gauge raised in the
    vLLM branch and the probe reported a healthy server as down."""
    from monitor_fixtures import VLLM_DGX1A, raw
    text = raw("vllm/dgx1-a_metrics_1.txt").decode()
    old = 'vllm:num_requests_running{engine="0",model_name="DeepSeek-V4.1-Flash-1017"} 1.0\n'
    assert text.count(old) == 1
    text = text.replace(old, old.replace(" 1.0\n", " NaN\n"))
    u = "http://10.0.0.70:8000"
    serve(monkeypatch, u, VLLM_DGX1A)
    served = httpx.AsyncClient.get

    async def get(self, url, **kw):
        if url.endswith("/metrics"):
            return httpx.Response(200, content=text.encode(), request=httpx.Request("GET", url))
        return await served(self, url, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    reg = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    p = asyncio.run(reg.probe(Endpoint(name="dgx1-a", base_url=u, backend="vllm")))
    assert p["up"] is True and "requests_running" not in p["load"] and p["context"]


def test_review_the_hint_survives_a_props_that_gives_no_window(monkeypatch):
    from monitor_fixtures import BASALT_AI9
    routes = {k: v for k, v in BASALT_AI9.items() if k != "/props"}  # /props answers 404
    serve(monkeypatch, URL, routes)
    reg = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    p = asyncio.run(reg.probe(Endpoint(name="ai2", base_url=URL, backend="llama.cpp")))
    assert p["up"] is True and p["hint"].startswith("/v1/models reports basalt")


def test_review_mayas_overflow_is_read_before_vllms_patterns():
    """A maya message that also said "requested N tokens" was read by vLLM's chat pattern, N as
    the prompt count. Maya's own pattern comes first."""
    from localagents.shim_wire import context_overflow
    msg = ("maximum context length is 262144 tokens; prompt (380180 tokens) + max tokens (16) exceeds "
           "the context; requests are never truncated; you requested 16 tokens")
    body = json.dumps({"error": {"type": "invalid_request_error", "message": msg}}).encode()
    assert context_overflow(400, body)[1:] == (380180, 262144)
    vllm = ("This model's maximum context length is 937472 tokens. However, you requested 16 output tokens and "
            "your prompt contains at least 937457 input tokens, for a total of at least 937473 tokens.")
    assert context_overflow(500, json.dumps({"error": {"message": vllm}}).encode())[1:] == (937473, 937472)


# ---- the cross-model review of d69b022..e4ed0d7 (Hy4-Flash, construct-it; job 08313c5c), pinned ----

def _override(monkeypatch, suffix, body):
    """Answer the route ending ``suffix`` with ``body`` in place of the capture already served."""
    served = httpx.AsyncClient.get

    async def get(self, url, **kw):
        if url.endswith(suffix):
            return httpx.Response(200, content=body, request=httpx.Request("GET", url))
        return await served(self, url, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "get", get)


def test_review_a_prometheus_sample_that_is_not_finite_is_not_a_reading(monkeypatch):
    """d69b022 guarded two gauges at the probe; the three beside them published NaN and inf, and
    the collector's own reading of the same document still raised on a NaN gauge. The rule now
    lives where the text is read (`parse_metrics`), so every reader has it."""
    from monitor_fixtures import VLLM_DGX1A, raw
    text = raw("vllm/dgx1-a_metrics_1.txt").decode()
    assert registry.parse_metrics(text)["kv_cache_size_tokens"] == 307852
    lines = []
    for line in text.splitlines():
        head = line.split("{")[0]
        if head in ("vllm:num_requests_running", "vllm:kv_cache_usage_perc"):
            line = line.rsplit(" ", 1)[0] + " NaN"
        elif head == "vllm:num_requests_waiting":
            line = line.rsplit(" ", 1)[0] + " +Inf"
        elif head == "vllm:cache_config_info":
            line = line.replace('kv_cache_size_tokens="307852"', 'kv_cache_size_tokens="NaN"')
            line = re.sub(r'kv_cache_max_concurrency="[^"]*"', 'kv_cache_max_concurrency="1e400"', line)
        lines.append(line)
    bad = "\n".join(lines) + "\n"
    assert bad != text and "NaN" in bad and "1e400" in bad
    mt = registry.parse_metrics(bad)
    assert not {"requests_running", "requests_waiting", "kv_cache_usage", "kv_cache_size_tokens",
                "kv_cache_max_concurrency"} & set(mt)
    assert all(math.isfinite(v) for v in mt.values()) and mt["generated_tokens"] > 0
    u = "http://10.0.0.70:8000"
    serve(monkeypatch, u, VLLM_DGX1A)
    _override(monkeypatch, "/metrics", bad.encode())
    reg = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    p = asyncio.run(reg.probe(Endpoint(name="dgx1-a", base_url=u, backend="vllm")))
    assert p["up"] is True and p["load"] == {}
    row = rows.probe_to_rows(1, 1, p, ("prometheus", bad), 0.0).probe  # the collector's reading
    assert row["requests_running"] is None and row["requests_waiting"] is None and row["kv_cache_usage"] is None


def test_review_a_count_is_a_whole_number_a_store_can_hold(monkeypatch):
    """A window, a slot count and a request count are counts: `True`, 10**400 and a gauge of
    1e308 were published as one (the last as a 309-digit integer no INTEGER column holds)."""
    assert [registry._count(v) for v in (0, 4, 4.0, 524288)] == [0, 4, 4, 524288]
    assert [registry._count(v) for v in (True, -1, 1.5, 10**400, 1e308, float("nan"), "4", None)] == [None] * 8
    from monitor_fixtures import BASALT_AI9, VLLM_DGX1A, raw
    reg = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    for n_ctx in (True, 10**400):
        props = doc("basalt/ai9_props_1.json")
        props["default_generation_settings"]["n_ctx"] = n_ctx
        props["total_slots"] = 10**400
        serve(monkeypatch, URL, {k: v for k, v in BASALT_AI9.items() if k != "/slots"})
        _override(monkeypatch, "/props", json.dumps(props).encode())
        p = asyncio.run(reg.probe(Endpoint(name="ai9", base_url=URL, backend="basalt")))
        assert p["up"] is True and "context" not in p and "slots" not in p, p
    u = "http://10.0.0.70:8000"
    models = doc("vllm/dgx1-a_models_1.json")
    models["data"][0]["max_model_len"] = True
    serve(monkeypatch, u, VLLM_DGX1A)
    _override(monkeypatch, "/v1/models", json.dumps(models).encode())
    p = asyncio.run(reg.probe(Endpoint(name="dgx1-a", base_url=u, backend="vllm")))
    assert p["up"] is True and "context" not in p
    text = raw("vllm/dgx1-a_metrics_1.txt").decode()
    old = 'vllm:num_requests_running{engine="0",model_name="DeepSeek-V4.1-Flash-1017"} 1.0\n'
    assert text.count(old) == 1
    serve(monkeypatch, u, VLLM_DGX1A)
    _override(monkeypatch, "/metrics", text.replace(old, old.replace(" 1.0\n", " 1e308\n")).encode())
    p = asyncio.run(reg.probe(Endpoint(name="dgx1-a", base_url=u, backend="vllm")))
    assert p["up"] is True and "requests_running" not in p["load"] and p["load"]["requests_waiting"] == 0


def test_review_the_refusal_is_read_by_the_wording_that_comes_first_in_it():
    """Moving maya's pattern ahead of vLLM's let a maya-worded sentence anywhere in another
    server's refusal take the numbers. The wording that starts earliest in the message is the
    server's own; of two that start at the same word, the one that ends first."""
    from localagents.shim_wire import context_overflow
    tail = " maximum context length is 9003 tokens; prompt (9004 tokens)"
    vllm = ("This model's maximum context length is 937472 tokens. However, you requested 16 output tokens and "
            "your prompt contains at least 937457 input tokens, for a total of at least 937473 tokens.")
    strata = ("request exceeds the context window: prompt (390295 tokens) leaves no room to answer in the "
              "context (131072); requests are never truncated")
    llama = "request (9001 tokens) exceeds the available context size (9002 tokens)"
    for msg, want in ((vllm + tail, (937473, 937472)), (strata + tail, (390295, 131072)),
                      (strata + " " + llama, (390295, 131072)), (llama + tail, (9001, 9002)),
                      # two of vLLM's own wordings in one message: the first sentence's numbers
                      ("maximum context length is 1005 tokens. However, you requested 1006 tokens. " + vllm, (1006, 1005))):
        assert context_overflow(500, json.dumps({"error": {"message": msg}}).encode())[1:] == want, msg


def test_review_the_basalt_hint_is_reported_beside_a_max_model_len_window(monkeypatch):
    """A server that names itself basalt and also carries `max_model_len`, declared llama.cpp,
    took the vLLM reading and lost the hint, which was worked out after that return."""
    from monitor_fixtures import BASALT_AI9
    models = doc("basalt/ai9_models_1.json")
    models["data"][0]["max_model_len"] = 131072
    serve(monkeypatch, URL, BASALT_AI9)
    _override(monkeypatch, "/v1/models", json.dumps(models).encode())
    reg = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    p = asyncio.run(reg.probe(Endpoint(name="ai9", base_url=URL, backend="llama.cpp")))
    assert p["up"] is True and p["hint"].startswith("/v1/models reports basalt")


# ---- the review of that fold, 7052261 (Qwen4-35B-A3B, construct-it; job fcd570b5), pinned ----

def test_review_the_row_reads_a_count_by_the_probes_rule(monkeypatch):
    """The collector's row reads the parsed document ahead of the probe's copy and had an
    integer rule of its own: a vLLM gauge of -1 was stored where the probe had left it out, and
    one of 2**63 raised at the insert. Both readings are `registry._count`."""
    from monitor_fixtures import VLLM_DGX1A, raw
    assert rows._int is registry._count
    assert registry._count(2**53) == 2**53 and registry._count(2**53 + 1) is None
    text = raw("vllm/dgx1-a_metrics_1.txt").decode()
    old = 'vllm:num_requests_running{engine="0",model_name="DeepSeek-V4.1-Flash-1017"} 1.0\n'
    u = "http://10.0.0.70:8000"
    reg = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    for value in ("-1", "9223372036854775808", "1E-2"):
        bad = text.replace(old, old.replace(" 1.0\n", f" {value}\n"))
        serve(monkeypatch, u, VLLM_DGX1A)
        _override(monkeypatch, "/metrics", bad.encode())
        p = asyncio.run(reg.probe(Endpoint(name="dgx1-a", base_url=u, backend="vllm")))
        row = rows.probe_to_rows(1, 1, p, ("prometheus", bad), 0.0).probe
        assert "requests_running" not in p["load"] and row["requests_running"] is None, value
        assert row["requests_waiting"] == 0 and row["context"] == 307712
