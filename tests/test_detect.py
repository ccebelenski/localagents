"""`backend: detect`: the entry declares that the engine is read from the server's own name on
every probe, for a box whose engine is swapped by hand (the operator, 2026-12-21: "editing the
models.yaml file just seems unnecessary busy work").

The rule: a detected entry reads exactly as the same entry would with the engine's kind written
in the file. Only a server's own name counts (`/health` `service`, `/v1/models` `owned_by`,
`/metrics` `engine.maya_version`); a server that names nothing is read as `other`, never as the
nearest shape. The answers are the captures under tests/fixtures/monitor/.
"""
import asyncio

import pytest

from localagents import db
from localagents import install_check as ic
from localagents import registry
from localagents.monitor import collect
from localagents.registry import Defaults, Endpoint, Registry, backend_kind

from monitor_fixtures import BASALT_AI9, LLAMACPP, MAYA_AI2, STRATA_AI2, VLLM_DGX1A, serve

URL = "http://10.0.0.60:8080"
ENGINES = [
    (LLAMACPP, "llama.cpp", "/v1/models owned_by"),
    (VLLM_DGX1A, "vllm", "/v1/models owned_by"),
    (STRATA_AI2, "strata", "/health service"),
    (BASALT_AI9, "basalt", "/health service"),
    (MAYA_AI2, "maya", "/metrics engine.maya_version"),
]


def _reg():
    return Registry(path=None, endpoints={}, defaults=Defaults(), raw={}, local={})


def _ep(backend="detect"):
    return Endpoint(name="ai2", base_url=URL, backend=backend, host="ai2")


def _probe(monkeypatch, routes, ep):
    seen = serve(monkeypatch, URL, routes)
    return asyncio.run(_reg().probe(ep)), seen


@pytest.mark.parametrize("routes,kind,by", ENGINES, ids=[e[1] for e in ENGINES])
def test_a_detected_entry_reads_as_the_declared_one_would(monkeypatch, routes, kind, by):
    declared, _ = _probe(monkeypatch, routes, _ep(kind))
    ep = _ep()
    got, _ = _probe(monkeypatch, routes, ep)
    assert got.pop("detected") == {"backend": kind, "by": by}
    for p in (declared, got):
        p.pop("latency_ms")
    assert got == declared and got["up"]
    # the entry now carries the engine's kind, spelled as the file would spell it: every reader
    # after the probe (the job record, the store's endpoints row, the monitor) sees the engine
    assert ep.backend == kind and ep.detect


def test_the_spelling_of_detect():
    for s in ("detect", "Detect", "DETECT"):
        assert Endpoint(name="x", base_url=URL, backend=s).detect
    for s in ("llama.cpp", "other", "detected", "", "auto"):
        assert not Endpoint(name="x", base_url=URL, backend=s).detect
    # before any probe the kind is `other`: no engine's reading is chosen on no evidence
    assert backend_kind("detect") == "other"


def test_a_server_that_names_nothing_is_read_as_other_and_says_so(monkeypatch):
    """Maya's routes with its name taken out of /metrics: the shapes are strata's, and no shape
    is a name."""
    routes = {k: v for k, v in MAYA_AI2.items() if k != "/metrics"}
    ep = _ep()
    got, _ = _probe(monkeypatch, routes, ep)
    other, _ = _probe(monkeypatch, routes, _ep("other"))
    assert ep.backend == "other" and got["detected"] == {"backend": "other", "by": None}
    assert "names no engine" in got["hint"] and "ai2" in got["hint"]
    assert got["context"] == other["context"] and "load" not in got


def test_a_down_entry_names_no_engine(monkeypatch):
    ep = _ep()
    got, _ = _probe(monkeypatch, {"/v1/models": None}, ep)
    assert not got["up"] and "detected" not in got
    assert ep.backend == "detect" and ep.detect


def test_the_engine_is_read_again_on_every_probe(monkeypatch):
    """One Endpoint object probed across a swap (the monitor holds its entries for its whole
    life): maya, then llama.cpp, then down. A down probe keeps the last name; it is the newest
    thing the server said."""
    ep = _ep()
    reg = _reg()
    for routes, kind in ((MAYA_AI2, "maya"), (LLAMACPP, "llama.cpp")):
        serve(monkeypatch, URL, routes)
        assert asyncio.run(reg.probe(ep))["detected"]["backend"] == kind and ep.backend == kind
    serve(monkeypatch, URL, {"/v1/models": None})
    assert not asyncio.run(reg.probe(ep))["up"]
    assert ep.backend == "llama.cpp" and ep.detect


def test_a_declared_entry_is_never_detected(monkeypatch):
    """A kind written in the file decides, as before: Maya's server declared llama.cpp is read as
    llama.cpp, and nothing asks /health or /metrics on its behalf beyond what that kind asks."""
    ep = _ep("llama.cpp")
    got, seen = _probe(monkeypatch, MAYA_AI2, ep)
    assert ep.backend == "llama.cpp" and not ep.detect and "detected" not in got
    assert "/metrics" not in seen


def test_detection_asks_no_more_than_it_needs(monkeypatch):
    # llama.cpp: /health is asked once (strata answers as llama.cpp does, and names itself only
    # there); /metrics is asked of nobody who already has a name
    _, seen = _probe(monkeypatch, LLAMACPP, _ep())
    assert seen.count("/health") == 1 and "/metrics" not in seen
    _, seen = _probe(monkeypatch, VLLM_DGX1A, _ep())
    assert seen.count("/health") == 1 and seen.count("/metrics") == 1  # the vLLM kind's own load read


def test_check_url_and_the_probe_share_one_reading(monkeypatch):
    """`localagents check --url` names the engine through the function the probe uses."""
    for routes, kind, by in ENGINES:
        serve(monkeypatch, URL, routes)

        async def both():
            import httpx
            async with httpx.AsyncClient() as c:
                models = (await c.get(f"{URL}/v1/models")).json()["data"]
                return await registry.detect_backend(c, URL, models), await ic.identify(URL)
        (got_kind, got_by), out = asyncio.run(both())
        assert (got_kind, got_by) == (kind, by) and out["backend"] == kind


def test_the_config_file(tmp_path, capsys):
    p = tmp_path / "models.yaml"
    p.write_text("endpoints:\n  ai2:\n    base_url: http://10.0.0.60:8080\n    backend: detect\n"
                 "    host: ai2\n  b:\n    base_url: http://10.0.0.61:8080\n    backend: maya\n    detect: true\n")
    reg = Registry.load(p)
    assert reg.endpoints["ai2"].detect and reg.endpoints["ai2"].invalid is None
    assert not reg.endpoints["ai2"].is_router and reg.endpoints["ai2"] in reg.real_endpoints()
    # `detect` is no key of an entry: the kind is the one place the declaration is written
    assert not reg.endpoints["b"].detect and "ignoring unknown key 'detect'" in capsys.readouterr().err


@pytest.fixture
def conn(tmp_path):
    c = db.open_db(tmp_path / "m.db")
    yield c
    c.close()


def _rows(conn):
    return [tuple(r) for r in conn.execute(
        "SELECT e.backend, COUNT(p.id) FROM endpoints e LEFT JOIN probes p ON p.endpoint_id = e.id"
        " GROUP BY e.id ORDER BY e.id")]


def test_the_monitor_files_a_probe_under_the_engine_it_named(monkeypatch, conn):
    """The store's endpoints row is keyed by the kind (name, base_url, backend, host), as a job's
    is. A detected entry's rows land where the hand-edited entry's would: one row per engine, so
    a job on the box and the monitor's probes of it share a row, and an engine's counters are
    never paired with another's."""
    ep = _ep()
    reg = _reg()
    serve(monkeypatch, URL, MAYA_AI2)
    asyncio.run(collect.tick(reg, conn, ep, None, 1000.0, None))
    asyncio.run(collect.tick(reg, conn, ep, None, 1005.0, None))
    assert _rows(conn) == [("maya", 2)]
    assert collect.endpoint_id(conn, ep) == db.lookup_id(
        conn, "endpoints", name="ai2", base_url=URL, backend="maya", host="ai2")
    serve(monkeypatch, URL, LLAMACPP)
    asyncio.run(collect.tick(reg, conn, ep, None, 1010.0, None))
    assert _rows(conn) == [("maya", 2), ("llama.cpp", 1)]
    # the swap is a new row's first probe: no event, and no rate across two engines' counters
    assert conn.execute("SELECT COUNT(*) FROM endpoint_events").fetchone()[0] == 0
    # down after the swap: filed under the engine last named, where its up probes are
    serve(monkeypatch, URL, {"/v1/models": None})
    asyncio.run(collect.tick(reg, conn, ep, None, 1015.0, None))
    assert _rows(conn) == [("maya", 2), ("llama.cpp", 2)]
    assert [tuple(r) for r in conn.execute("SELECT kind FROM endpoint_events")] == [("down",)]


def test_a_detected_entry_never_seen_up_has_its_own_row(monkeypatch, conn):
    ep = _ep()
    serve(monkeypatch, URL, {"/v1/models": None})
    asyncio.run(collect.tick(_reg(), conn, ep, None, 1000.0, None))
    assert _rows(conn) == [("detect", 1)]


def test_a_declared_entry_ticks_on_the_row_it_was_given(monkeypatch, conn):
    ep = _ep("maya")
    eid = collect.endpoint_id(conn, ep)
    serve(monkeypatch, URL, MAYA_AI2)
    asyncio.run(collect.tick(_reg(), conn, ep, eid, 1000.0, "maya"))
    assert _rows(conn) == [("maya", 1)]
