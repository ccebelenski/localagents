"""`backend: detect`: the entry declares that the engine is read from the server's own name on
every probe, for a box whose engine is swapped by hand (the operator, 2026-12-21: "editing the
models.yaml file just seems unnecessary busy work").

The rule: a detected entry reads exactly as the same entry would with the engine's kind written
in the file. Only a server's own name counts (`/health` `service`, `/v1/models` `owned_by`,
`/metrics` `engine.maya_version`); a server that names nothing is read as `other`, never as the
nearest shape. The answers are the captures under tests/fixtures/monitor/.
"""
import asyncio
import json

import httpx
import pytest

from localagents import db
from localagents import install_check as ic
from localagents import registry
from localagents.monitor import collect
from localagents.registry import Defaults, Endpoint, Registry, backend_kind

from monitor_fixtures import BASALT_AI9, LLAMACPP, MAYA_AI2, STRATA_AI2, VLLM_DGX1A, raw, serve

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


def test_unresolved_is_a_detect_entry_that_has_not_named_an_engine(monkeypatch):
    ep = _ep()
    assert ep.unresolved and ep.detect
    for s in ("Detect", "  detect  "):
        assert Endpoint(name="x", base_url=URL, backend=s).unresolved
    assert not _ep("maya").unresolved
    # a probe that names the engine resolves it, while the entry still declares detect
    serve(monkeypatch, URL, MAYA_AI2)
    assert asyncio.run(_reg().probe(ep))["detected"]["backend"] == "maya"
    assert ep.backend == "maya" and ep.detect and not ep.unresolved
    # a down probe names no engine: the entry stays unresolved
    down = _ep()
    serve(monkeypatch, URL, {"/v1/models": None})
    assert not asyncio.run(_reg().probe(down))["up"]
    assert down.detect and down.unresolved


def test_last_named_backend_is_the_newest_probed_non_detect_row(conn):
    def row(backend, name="ai2", base_url=URL, host="ai2"):
        return db.lookup_id(conn, "endpoints", name=name, base_url=base_url, backend=backend, host=host)

    def probe(eid, t, up=1):
        conn.execute("INSERT INTO probes (t, endpoint_id, up) VALUES (?, ?, ?)", (t, eid, up))

    detect = row("detect")
    maya = row("maya")
    row("vllm")  # a non-detect row that holds no probe is never chosen
    probe(detect, 5000.0, up=0)  # a detect row's probe names no kind
    probe(maya, 1000.0)
    probe(row("llama.cpp"), 1010.0)
    probe(row("basalt", name="ai9"), 6000.0)  # another name
    probe(row("strata", host="ai3"), 6000.0)  # another host
    probe(row("strata", base_url="http://10.0.0.61:8080"), 6000.0)  # another address
    assert db.last_named_backend(conn, "ai2", URL, "ai2") == "llama.cpp"
    probe(maya, 1020.0)
    assert db.last_named_backend(conn, "ai2", URL, "ai2") == "maya"
    # a row keyed with another spelling of detect is residue too, not a named kind
    probe(row("  Detect  "), 7000.0, up=0)
    assert db.last_named_backend(conn, "ai2", URL, "ai2") == "maya"
    assert db.last_named_backend(conn, "nobody", URL, "ai2") is None
    assert db.last_named_backend(conn, "ai2", URL, "h9") is None


def test_last_named_backend_is_none_when_no_row_holds_a_named_probe(tmp_path):
    c = db.open_db(tmp_path / "empty.db")
    try:
        eid = db.lookup_id(c, "endpoints", name="ai2", base_url=URL, backend="detect", host="ai2")
        c.execute("INSERT INTO probes (t, endpoint_id, up) VALUES (1000.0, ?, 0)", (eid,))
        assert db.last_named_backend(c, "ai2", URL, "ai2") is None
        # an engine row a job made, with no probe on it, names nothing either (found at
        # acceptance: it was the answer whenever it was the only candidate)
        db.lookup_id(c, "endpoints", name="ai2", base_url=URL, backend="maya", host="ai2")
        assert db.last_named_backend(c, "ai2", URL, "ai2") is None
        mid = db.lookup_id(c, "endpoints", name="ai2", base_url=URL, backend="llama.cpp", host="ai2")
        c.execute("INSERT INTO probes (t, endpoint_id, up) VALUES (900.0, ?, 1)", (mid,))
        assert db.last_named_backend(c, "ai2", URL, "ai2") == "llama.cpp"
    finally:
        c.close()


def _summary(conn):
    return {
        "endpoints": [tuple(r) for r in conn.execute(
            "SELECT name, base_url, backend, host, last_active FROM endpoints ORDER BY id")],
        "probes": [tuple(r) for r in conn.execute(
            "SELECT t, endpoint_id, up, error FROM probes ORDER BY id")],
        "events": [tuple(r) for r in conn.execute(
            "SELECT t, endpoint_id, kind, detail FROM endpoint_events ORDER BY id")],
    }


def test_a_fresh_detect_entry_while_down_files_on_the_store_last_named_row(monkeypatch, tmp_path):
    """F1: a fresh detect Endpoint, down then up as the same engine the store last saw the box
    as, must read exactly as the declared entry does: one engine row holding all probes and
    the down and up events on it."""
    dbs = []

    def build():
        c = db.open_db(tmp_path / f"arm{len(dbs)}.db")
        dbs.append(c)
        declared = _ep("maya")
        serve(monkeypatch, URL, MAYA_AI2)
        asyncio.run(collect.tick(_reg(), c, declared, collect.endpoint_id(c, declared), 1000.0, "maya"))
        asyncio.run(collect.tick(_reg(), c, declared, collect.endpoint_id(c, declared), 1005.0, "maya"))
        return c

    try:
        c_detect, c_declared = build(), build()
        detect_ep, declared_ep = _ep(), _ep("maya")
        serve(monkeypatch, URL, {"/v1/models": None})
        asyncio.run(collect.tick(_reg(), c_detect, detect_ep, None, 1010.0, None))
        asyncio.run(collect.tick(_reg(), c_declared, declared_ep,
                                 collect.endpoint_id(c_declared, declared_ep), 1010.0, "maya"))
        serve(monkeypatch, URL, MAYA_AI2)
        asyncio.run(collect.tick(_reg(), c_detect, detect_ep, None, 1015.0, None))
        asyncio.run(collect.tick(_reg(), c_declared, declared_ep,
                                 collect.endpoint_id(c_declared, declared_ep), 1015.0, "maya"))
        assert _summary(c_detect) == _summary(c_declared)
        assert _rows(c_detect) == [("maya", 4)]
        assert [tuple(r) for r in c_detect.execute(
            "SELECT kind FROM endpoint_events ORDER BY id")] == [("down",), ("up",)]
    finally:
        for c in dbs:
            c.close()


def test_a_detected_entry_down_then_up_with_no_store_history_keeps_the_detect_row(monkeypatch, conn):
    """F2: a box the store has never seen up under any engine keeps the detect row for the down
    probe; the up probe naming an engine lands on that engine's own row (the accepted
    residue, not moved between rows)."""
    ep = _ep()
    serve(monkeypatch, URL, {"/v1/models": None})
    asyncio.run(collect.tick(_reg(), conn, ep, None, 1000.0, None))
    assert ep.unresolved and _rows(conn) == [("detect", 1)]
    serve(monkeypatch, URL, LLAMACPP)
    asyncio.run(collect.tick(_reg(), conn, ep, None, 1005.0, None))
    assert ep.backend == "llama.cpp" and _rows(conn) == [("detect", 1), ("llama.cpp", 1)]
    assert conn.execute("SELECT COUNT(*) FROM endpoint_events").fetchone()[0] == 0


def _reg_with(*eps):
    return Registry(path=None, endpoints={ep.name: ep for ep in eps}, defaults=Defaults(), raw={}, local={})


def test_fresh_readers_read_a_detect_entry_as_the_declared_one(monkeypatch, conn):
    """F3: a fresh Registry/Endpoint declaring detect over a store the collector filled reads
    the same as the same store read with the kind declared: endpoint_row_id, the overview
    entry and _configured_endpoint_rows."""
    from localagents.monitor import read
    from localagents.monitor.app import _configured_endpoint_rows

    ep = _ep()
    serve(monkeypatch, URL, MAYA_AI2)
    asyncio.run(collect.tick(_reg(), conn, ep, None, 1000.0, None))
    serve(monkeypatch, URL, {"/v1/models": None})
    asyncio.run(collect.tick(_reg(), conn, ep, None, 1005.0, None))
    assert _rows(conn) == [("maya", 2)]
    fresh_detect, declared = _ep(), _ep("maya")
    reg_detect, reg_declared = _reg_with(fresh_detect), _reg_with(declared)
    assert read.endpoint_row_id(conn, fresh_detect) == read.endpoint_row_id(conn, declared) == 1
    entry_detect = read.overview(conn, reg_detect, 1010.0, 3600.0)["hosts"][0]["endpoints"][0]
    entry_declared = read.overview(conn, reg_declared, 1010.0, 3600.0)["hosts"][0]["endpoints"][0]
    assert entry_detect == entry_declared
    assert entry_detect["backend"] == "maya" and entry_detect["state"] == "down"
    assert _configured_endpoint_rows(conn, reg_detect) == _configured_endpoint_rows(conn, reg_declared)
    assert _configured_endpoint_rows(conn, reg_detect)[0] == {"ai2": 1}


def test_a_reader_never_writes_the_endpoints_kind(monkeypatch, conn):
    """F3: readers take a detect entry's kind from the store on every read and never assign to
    ep.backend (the collector's tick reads ep.backend between its probe and its row)."""
    from localagents.monitor import read
    from localagents.monitor.app import _configured_endpoint_rows

    ep = _ep()
    serve(monkeypatch, URL, MAYA_AI2)
    asyncio.run(collect.tick(_reg(), conn, ep, None, 1000.0, None))
    fresh = _ep()
    reg = _reg_with(fresh)
    assert read.endpoint_row_id(conn, fresh) == 1
    read.overview(conn, reg, 1005.0, 3600.0)
    read.fleet_history(conn, reg, 0.0, 1005.0)
    _configured_endpoint_rows(conn, reg)
    assert fresh.backend == "detect" and fresh.detect and fresh.unresolved


def test_a_declared_entry_costs_no_statement_for_its_kind(conn):
    """F4: an entry that names its kind issues no extra statement: _configured_endpoint_rows
    stays two statements over declared entries and one over endpoint_row_id; a detect entry
    adds one lookup of the store."""
    from localagents.monitor import read
    from localagents.monitor.app import _configured_endpoint_rows

    def statements(fn):
        seen = []
        conn.set_trace_callback(seen.append)
        try:
            fn()
        finally:
            conn.set_trace_callback(None)
        return seen

    a = Endpoint(name="a", base_url="http://a:8080", backend="maya")
    b = Endpoint(name="b", base_url="http://b:8080", backend="llama.cpp")
    d = Endpoint(name="d", base_url="http://d:8080", backend="detect")
    for ep in (a, b, d):
        collect.endpoint_id(conn, ep)
    reg_declared, reg_detect = _reg_with(a, b), _reg_with(d)
    assert len(statements(lambda: _configured_endpoint_rows(conn, reg_declared))) == 2
    assert len(statements(lambda: read.endpoint_row_id(conn, a))) == 1
    assert len(statements(lambda: read.endpoint_row_id(conn, d))) == 2
    assert len(statements(lambda: _configured_endpoint_rows(conn, reg_detect))) == 3


def _serve_strata_with_basalt_models(monkeypatch):
    """STRATA_AI2's captures with every /v1/models entry's owned_by set to 'basalt'."""
    models = json.loads(raw(STRATA_AI2["/v1/models"]))
    for m in models["data"]:
        m["owned_by"] = "basalt"

    async def get(self, url, **kw):
        req = httpx.Request("GET", url)
        path = url[len(URL):]
        if path == "/v1/models":
            return httpx.Response(200, json=models, request=req)
        if path not in STRATA_AI2:
            return httpx.Response(404, json={"error": "not found"}, request=req)
        return httpx.Response(200, content=raw(STRATA_AI2[path]), request=req)

    monkeypatch.setattr(httpx.AsyncClient, "get", get)


def test_a_detect_entry_gets_no_set_backend_hint(monkeypatch):
    """A detect entry declares no kind to correct: /health naming strata with `owned_by:
    basalt` in /v1/models reads as strata and carries no "set `backend: basalt`" hint; a
    declared strata entry still gets that hint, as before (F4)."""
    _serve_strata_with_basalt_models(monkeypatch)
    ep = _ep()
    got = asyncio.run(_reg().probe(ep))
    assert got["detected"] == {"backend": "strata", "by": "/health service"}
    assert ep.backend == "strata" and "hint" not in got
    declared = _ep("strata")
    got_declared = asyncio.run(_reg().probe(declared))
    assert declared.backend == "strata" and "detected" not in got_declared
    assert "set `backend: basalt`" in got_declared["hint"]
