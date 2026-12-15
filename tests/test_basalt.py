"""`backend: basalt` (spec docs/superpowers/specs/2026-12-14-basalt-backend-design.md).

Every number pinned here is read from the captures under tests/fixtures/monitor/basalt/
(basalt 0.7.3, two cards): pass 1 idle, pass 2 of /slots and /metrics while a request was in
prefill, pass 3 of /metrics after that request finished. A variant is a capture with keys
deleted or edited, never a typed document.
"""
import asyncio
import copy

import pytest

from localagents import registry
from localagents.monitor import read, rows
from localagents.monitor import rates
from localagents.registry import (
    Defaults, Endpoint, Registry, backend_kind, fetch_metrics, fetch_metrics_doc, metrics_delta,
    parse_basalt_extra, parse_basalt_metrics,
)
from localagents.router import capacity

from monitor_fixtures import BASALT_AI9, LLAMACPP, STRATA_AI2, doc, dt, serve

URL = "http://10.0.0.62:8080"
EP = Endpoint(name="ai9", base_url=URL, backend="basalt")
M1, M2, M3 = (f"basalt/ai9_metrics_{i}.json" for i in (1, 2, 3))
MODEL = "Qwen4-35B-A3B"


def _probe(monkeypatch, routes, backend="basalt"):
    serve(monkeypatch, URL, routes)
    reg = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    return asyncio.run(reg.probe(Endpoint(name="ai9", base_url=URL, backend=backend)))


def test_kind():
    assert backend_kind("basalt") == "basalt" and backend_kind("Basalt") == "basalt"


def test_probe_reads_basalt(monkeypatch):
    p = _probe(monkeypatch, BASALT_AI9)
    assert p["up"] is True and p["models"] == [MODEL]
    assert p["context"] == {MODEL: 524288} and p["context_source"] == "basalt:/props n_ctx"
    assert p["slots"] == {"total": 1, "busy": 0, "free": 1}
    assert p["metrics"] is True and p["load"] == {"requests_waiting": 0}
    assert "hint" not in p


def test_backend_sampling(monkeypatch):
    """The server's own sampler defaults (/props) are shown for the kinds a default request
    gets them from: basalt, llama.cpp and strata (measured 2026-12-14 on basalt 0.7.3 and
    strata 0.1.70)."""
    assert _probe(monkeypatch, BASALT_AI9)["backend_sampling"] == {"temperature": 1.0, "top_p": 0.95, "top_k": 20}
    assert _probe(monkeypatch, LLAMACPP, backend="llama.cpp")["backend_sampling"] == {
        "temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0, "presence_penalty": 0.0,
        "frequency_penalty": 0.0, "repetition_penalty": 1.0}
    assert _probe(monkeypatch, STRATA_AI2, backend="strata")["backend_sampling"] == {
        "temperature": 1.0, "top_p": 0.95, "top_k": 20}
    assert "backend_sampling" not in _probe(monkeypatch, BASALT_AI9, backend="other")
    for junk in ([], "x", None, {"params": []}, {"params": {"temperature": "1", "top_k": True, "top_p": float("nan")}}):
        assert registry._props_sampling(junk) == {}


def test_probe_busy(monkeypatch):
    p = _probe(monkeypatch, {**BASALT_AI9, "/slots": "basalt/ai9_slots_2.json"})
    assert p["slots"] == {"total": 1, "busy": 1, "free": 0}


def test_counters():
    assert parse_basalt_metrics(doc(M1)) == {
        "prompt_tokens": 2408838.0 - 2344359.0,  # totals.prompt - totals.reused
        "prompt_tokens_cached": 2344359.0,
        "generated_tokens": 95301.0,  # totals.written
        "prompt_seconds": 44431.3 / 1000.0,
        "generated_seconds": 334066.9000000001 / 1000.0,
        "requests_waiting": 0.0,
    }


def test_counters_absent_keys():
    d = doc(M1)
    no_reused = copy.deepcopy(d)
    del no_reused["totals"]["reused"]
    m = parse_basalt_metrics(no_reused)
    assert m["prompt_tokens"] == 2408838.0 and "prompt_tokens_cached" not in m
    no_prompt = copy.deepcopy(d)
    del no_prompt["totals"]["prompt"]
    m = parse_basalt_metrics(no_prompt)
    assert "prompt_tokens" not in m and m["prompt_tokens_cached"] == 2344359.0
    no_written = copy.deepcopy(d)
    del no_written["totals"]["written"]
    assert "generated_tokens" not in parse_basalt_metrics(no_written)
    bare = copy.deepcopy(d)
    bare["totals"] = {}
    del bare["live"]
    assert parse_basalt_metrics(bare) == {}
    assert parse_basalt_metrics({}) == {} and parse_basalt_metrics([]) == {}


def test_strata_names_are_not_read_from_a_basalt_document():
    """`backend: strata` over a basalt document finds no prompt or output totals: the reason a
    basalt endpoint needs its own kind (and its hint)."""
    m = registry.parse_strata_metrics(doc(M1))
    assert "prompt_tokens" not in m and "generated_tokens" not in m


def test_extra_hardware_fold():
    d = doc(M1)
    a, b = d["hardware"]["gpus"]
    hw = parse_basalt_extra(d)["hardware"]
    assert set(hw) == set(registry.STRATA_HARDWARE_KEYS)
    assert hw["gpu_util"] == float(max(a["util"], b["util"]))
    assert hw["gpu_temp"] == float(max(a["temp"], b["temp"]))
    for col, key in (("gpu_mem_used", "mem_used"), ("gpu_mem_total", "mem_total"), ("gpu_power", "power"),
                     ("gpu_power_limit", "power_limit"), ("gpu_pcie_rx_mb", "pcie_rx_mb"),
                     ("gpu_pcie_tx_mb", "pcie_tx_mb")):
        assert hw[col] == pytest.approx(a[key] + b[key]), col
    assert hw["gpu_mem_total"] == 2 * 17094934528.0
    for key in ("cpu", "ram_used", "ram_total", "disk_read_mb"):
        assert hw[key] == float(d["hardware"][key]), key
    assert hw["disk_write_mb"] is None  # basalt 0.7.3 does not report it


def test_extra_hardware_shapes():
    d = doc(M1)
    gone = copy.deepcopy(d)
    del gone["hardware"]
    assert parse_basalt_extra(gone)["hardware"] is None
    for empty in ([], None, "x"):
        no_cards = copy.deepcopy(d)
        no_cards["hardware"]["gpus"] = empty
        hw = parse_basalt_extra(no_cards)["hardware"]
        assert hw["gpu_util"] is None and hw["gpu_mem_used"] is None and hw["ram_total"] == 67339153408.0
    one = copy.deepcopy(d)
    one["hardware"]["gpus"] = [one["hardware"]["gpus"][1], "not a card", None]
    hw = parse_basalt_extra(one)["hardware"]
    card = d["hardware"]["gpus"][1]
    assert hw["gpu_mem_used"] == float(card["mem_used"]) and hw["gpu_temp"] == float(card["temp"])
    # a key one card does not report is summed over the cards that do; none reporting: None
    part = copy.deepcopy(d)
    del part["hardware"]["gpus"][0]["power"]
    assert parse_basalt_extra(part)["hardware"]["gpu_power"] == float(d["hardware"]["gpus"][1]["power"])
    del part["hardware"]["gpus"][1]["power"]
    assert parse_basalt_extra(part)["hardware"]["gpu_power"] is None
    part["hardware"]["gpus"][0]["util"] = True  # a bool is not a number
    assert parse_basalt_extra(part)["hardware"]["gpu_util"] == float(d["hardware"]["gpus"][1]["util"])
    assert parse_basalt_extra({"hardware": {"gpus": [{}]}})["hardware"] is None
    assert parse_basalt_extra(None)["hardware"] is None


def test_extra_state():
    idle, busy = parse_basalt_extra(doc(M1)), parse_basalt_extra(doc(M2))
    assert idle["since"] == 1797300060.0 and idle["state"] == "idle" and idle["requests_running"] == 0
    assert busy["state"] == "reading" and busy["requests_running"] == 1  # live.slots.active
    assert idle["gen_tps"] is None  # live.tok_s is null in every capture
    # live.slots.active is the count when present; without it, the state decides (as strata)
    two = copy.deepcopy(doc(M2))
    two["live"]["slots"]["active"] = 2
    assert parse_basalt_extra(two)["requests_running"] == 2
    del two["live"]["slots"]
    assert parse_basalt_extra(two)["requests_running"] == 1
    two["live"]["tok_s"] = 212.5
    assert parse_basalt_extra(two)["gen_tps"] == 212.5


def test_fetch_doc_tag(monkeypatch):
    serve(monkeypatch, URL, {"/metrics": M1})
    assert asyncio.run(fetch_metrics_doc(EP)) == ("basalt", doc(M1))
    # an endpoint that does not declare basalt keeps the tag JSON metrics had before
    lcpp = Endpoint(name="ai9", base_url=URL, backend="llama.cpp")
    assert asyncio.run(fetch_metrics_doc(lcpp))[0] == "strata"


def test_fetch_metrics_basalt(monkeypatch):
    serve(monkeypatch, URL, {"/metrics": M3})
    assert asyncio.run(fetch_metrics(EP)) == parse_basalt_metrics(doc(M3))


def test_delta():
    """Pass 1 -> pass 3 spans one request: 41 prompt tokens, none reused, 1500 written."""
    d = metrics_delta(parse_basalt_metrics(doc(M1)), parse_basalt_metrics(doc(M3)), "basalt")
    assert d["prompt_tokens_processed"] == 41.0 and d["prompt_tokens_cached"] == 0.0
    assert d["cache_hit_ratio"] == 0.0 and d["generated_tokens"] == 1500.0
    assert d["generate_tps"] == round(1500.0 / ((343200.00000000006 - 334066.9000000001) / 1000.0), 1)
    assert d["prompt_tps"] == round(41.0 / ((44971.100000000006 - 44431.3) / 1000.0), 1)
    assert "spec_decode_acceptance" not in d  # no draft counters in basalt's totals


def test_hint(monkeypatch):
    for declared in ("llama.cpp", "strata", "other"):
        p = _probe(monkeypatch, BASALT_AI9, backend=declared)
        assert p["up"] is True
        assert p["hint"] == "/v1/models reports basalt; set `backend: basalt` for endpoint 'ai9' to read its slots and metrics"
    assert "hint" not in _probe(monkeypatch, BASALT_AI9)
    # the hint costs no request: a strata-declared probe still never asks /health (test_strata's pin)
    seen = serve(monkeypatch, URL, BASALT_AI9)
    reg = Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})
    asyncio.run(reg.probe(Endpoint(name="ai9", base_url=URL, backend="strata")))
    assert "/health" not in seen
    # a strata server declared strata, or declared basalt, gets no basalt hint
    assert "hint" not in _probe(monkeypatch, STRATA_AI2, backend="strata")


def test_wrong_declaration(monkeypatch):
    """`backend: basalt` over a server that is not basalt: up, no exception, nothing invented."""
    for routes in (STRATA_AI2, LLAMACPP):
        p = _probe(monkeypatch, routes)
        assert p["up"] is True
    assert parse_basalt_metrics(doc("strata/ai2_metrics_2.json")).keys() <= {
        "prompt_tokens_cached", "prompt_seconds", "generated_seconds", "requests_waiting",
        "spec_draft_tokens", "spec_accepted_tokens"}
    assert parse_basalt_extra(doc("strata/ai2_metrics_1.json"))["requests_running"] == 0


def test_rows(monkeypatch):
    assert rows.parse_doc(("basalt", doc(M1))) == (parse_basalt_metrics(doc(M1)), parse_basalt_extra(doc(M1)))
    p = _probe(monkeypatch, {**BASALT_AI9, "/slots": "basalt/ai9_slots_2.json"})
    r = rows.probe_to_rows(1, None, p, ("basalt", doc(M2)), 0.0)
    assert r.probe["state"] == "reading" and r.probe["since"] == 1797300060.0
    assert r.counters["generated_tokens"] == 95301.0 and r.probe["requests_running"] == 1
    assert r.probe["slots_busy"] == 1 and r.probe["requests_waiting"] == 0 and r.probe["context"] == 524288
    assert r.hardware == parse_basalt_extra(doc(M2))["hardware"]
    assert r.hardware["gpu_mem_total"] == 2 * 17094934528.0


def test_counter_backend_and_prior():
    assert "basalt" in read.COUNTER_BACKENDS
    assert capacity.PRIOR_CURVES["basalt"] == capacity.PRIOR_CURVES["llamacpp"]


def _counters(path):
    return rows.probe_to_rows(1, None, {"up": True}, ("basalt", doc(path)), 0.0).counters


def test_rates_forward_and_reset():
    r = rates.rates(_counters(M1), _counters(M3), dt(M1, M3), "basalt", 1797300060.0, 1797300060.0)
    assert r.reset is False and r.gen_tps == pytest.approx(1500.0 / dt(M1, M3))
    assert r.spec_acceptance is None
    back = rates.rates(_counters(M3), _counters(M1), dt(M1, M3), "basalt", 1797300060.0, 1797300060.0)
    assert back.reset is True and back.reason.startswith("counters went backwards")
    moved = rates.rates(_counters(M1), _counters(M3), dt(M1, M3), "basalt", 1797300060.0, 1797300999.0)
    assert moved.reset is True and moved.reason.startswith("since changed")
