"""Epic 7, story 7.0: the hub boundary (docs/superpowers/specs/2026-12-26-hub-boundary-design.md,
"The boundary test", part 1).

A job-side module reaches the store, the config, the queue and the router only through
``localagents.hub``. Until every story of the epic has landed the old imports still exist; they
are listed in ``KNOWN`` and the list can only shrink: a new forbidden import fails the first
test, an entry that no longer occurs fails the second, so a story that clears a module deletes
its entries in the same commit.

Part 3 (story 7.4a) came to the same file: the data-only check on the hub's acts — the
decorator every act must carry, and one test per act over a real store. Importing
``localagents.hub.core`` at load is what turns ``CHECK_DATA`` on for the whole suite
(tests/conftest.py), so every act call anywhere runs round-tripped.
"""
import asyncio
import ast
import inspect
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from localagents import jobs, status
from localagents.hub import core

PKG = Path(__file__).resolve().parent.parent / "src" / "localagents"

# The job side by the spec's "The two sides": files, and every file of a directory.
# story 7.9a: tree.py (the git reads a job's tree makes) is job-side by design review 18; it
# imports nothing, so both sides may read it and neither owes the other a re-export.
# story 7.10a: brief.py (the brief's pointer read) joins it the same way, by design review 19
# ("Small moves"): standard library only and shared, both sides may read it. And launch.py (the
# job's task, its table and the beat loop) joins it as the module the three fronts launch
# through (design review 19, "Launching a job is one job-side module"); it reaches the hub side
# through localagents.hub alone, like the server does.
# story 7.10c: shared.py (the session-pid walk and the elapsed-span rule) joins it the same way
# as tree.py and brief.py: standard library only and shared, both sides may read it.
# story 7.10e build 3: probeset.py (the manifest's fields, its shapes and its loader) joins it
# the same way: standard library and yaml only and shared, both sides may read it. The runner
# (calibrate.py) left router/ for the prefix below — router/mcp.py's import of it sat under it —
# and joins as itself; router/mcp.py joins by path, the one file of the router package that is
# job-side: it reaches the set loader and the hub's acts and nothing else on the store's side.
# R3: verdicts.py (the two verdict tools' shared front steps) joins it the same way: it reaches
# the hub only through the hub it is given and imports nothing on the store's side.
JOB_SIDE = ("server.py", "launch.py", "runner.py", "status.py", "tree.py", "brief.py",
            "shared.py", "probeset.py", "calibrate.py", "router/mcp.py", "verdicts.py",
            "harnesses", "clients")

# What a job-side module may not import: the store, the readers over it, the config and probes,
# the queue and router, the monitor, the relay. ``localagents.hub`` is the way in.
FORBIDDEN = ("sqlite3", "localagents.db", "localagents.derive", "localagents.jobs",
             "localagents.registry", "localagents.router", "localagents.monitor",
             "localagents.shim", "localagents.shim_anthropic", "localagents.shim_openai",
             "localagents.shim_wire")

# Today's violations, by file. Delete an entry when its import goes; never add one.
KNOWN: dict[str, set[str]] = {
    # story 7.7c: the grant reached the harnesses (SessionSpec.from_grant), so their imports of
    # the config went: harnesses/__init__.py violates nothing now and left the list, and
    # claude_code.py and opencode.py kept only what the session itself still reads
    # story 7.8a: the line shapes moved to harnesses/lines.py (this side's own), so the two
    # harnesses' import of the readers' module went with them
    # story 7.8b: the harnesses work on a Session (harnesses/session.py, standard library
    # only) and report through the hub, so their import of localagents.jobs went too and both
    # entries left the list
    # story 7.9a: DIFF_FILES_MAX is imported from tree.py now, so the runner's import of
    # localagents.derive went with it
    # story 7.9b: the runner works through four acts and the grant alone, so its imports of
    # the live record, the registry (the probes) and the router (feedback) went with it and
    # the runner left the list
    # story 7.7b: the queue handover moved behind the hub (wait_turn, cancel, turn_over), so
    # the front's import of router.dispatch went with it
    # story 7.10a: the brief's pointer read moved to the shared brief.py (design review 19),
    # so the front's import of localagents.router.decision went with it; and the store, the
    # relay and the config loader moved to hub/boot.py ("Who builds the hub"), so the front's
    # last three forbidden imports went with them and server.py left the list whole
    # story 7.10c: status.py reads the store no more (the read moved to hub/status_view.py,
    # the walk and the span rule to shared.py), so its entry went too and the list is empty:
    # every job-side module now reaches the store side through localagents.hub alone
}

# Story 7.7a: uses of the hub's ONE transitional accessor, ``Hub.live`` (spec "Settled by the
# design review", 10) — the job side's only door to the hub's live ``Job`` objects, which the
# data rule otherwise keeps closed. Counted over the same files as the imports above, by the
# same rule: delete a use and its count goes in the same commit; a new use, or a file the
# accessor spreads to, fails. Stories 7.8 and 7.9 drained it and story 7.10a DELETED the
# accessor (design review 19: launch.start_job answers the id, so nothing on the job side holds
# a live record): the empty dict is the line held at zero, and a ``.live(`` anywhere on the job
# side fails this test with no accessor left for it to reach.
KNOWN_LIVE: dict[str, int] = {}


def _files() -> list[Path]:
    out: list[Path] = []
    for name in JOB_SIDE:
        p = PKG / name
        out.extend(sorted(p.rglob("*.py")) if p.is_dir() else [p])
    return out


def _module_name(path: Path) -> str:
    parts = ("localagents", *path.relative_to(PKG).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imports(path: Path) -> set[str]:
    """Every module the file imports, anywhere in it (a function's own import counts), as an
    absolute dotted name. ``from . import db`` is ``localagents.db``; ``from .router import
    dispatch`` is ``localagents.router.dispatch``."""
    here = _module_name(path)
    package = here if path.name == "__init__.py" else here.rsplit(".", 1)[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                up = package.split(".")
                up = up[: len(up) - (node.level - 1)]
                base = ".".join([*up, base] if base else up)
            found.add(base)
            # ``from pkg import name`` may name a submodule: count both readings
            found.update(f"{base}.{a.name}" for a in node.names)
    return found


def _forbidden(name: str) -> str | None:
    for f in FORBIDDEN:
        if name == f or name.startswith(f + "."):
            return f
    return None


def violations() -> dict[str, set[str]]:
    """file (relative to the package) -> the forbidden modules it imports, each named at the
    depth it is imported (``localagents.router.dispatch``, not ``localagents.router``)."""
    out: dict[str, set[str]] = {}
    for path in _files():
        names = {n for n in _imports(path) if _forbidden(n)}
        # ``from .router import dispatch`` yields the package and the module: keep the deepest
        # name that is itself a module of the package, so one import is one entry
        mods = {n for n in names if (PKG.parent / Path(*n.split("."))).with_suffix(".py").exists()
                or (PKG.parent / Path(*n.split(".")) / "__init__.py").exists() or n == "sqlite3"}
        deepest = {n for n in mods if not any(m != n and m.startswith(n + ".") for m in mods)}
        if deepest:
            out[str(path.relative_to(PKG))] = deepest
    return out


def test_the_live_accessor_uses_only_shrink():
    """Story 7.7a, spec design review 10: the boundary test "lists every use of the accessor
    beside the imports". One text scan per job-side file for ``.live(``, held against
    ``KNOWN_LIVE`` in both directions, in KNOWN's style: growth fails, and so does an entry
    whose use has gone without the entry following it."""
    now: dict[str, int] = {}
    for path in _files():
        n = path.read_text().count(".live(")
        if n:
            now[str(path.relative_to(PKG))] = n
    grew = {f: n for f, n in now.items() if n > KNOWN_LIVE.get(f, 0)}
    assert not grew, (f"Hub.live is the transitional accessor and may only lose uses; "
                      f"new or extra uses of .live(: {grew}")
    gone = {f: n for f, n in KNOWN_LIVE.items() if n > now.get(f, 0)}
    assert not gone, f"these .live( uses are gone: delete them from KNOWN_LIVE in this commit: {gone}"


def test_no_job_side_module_gains_a_store_import():
    now = violations()
    new = {f: sorted(v - KNOWN.get(f, set())) for f, v in now.items() if v - KNOWN.get(f, set())}
    assert not new, f"job-side modules must reach the hub side through localagents.hub only: {new}"


def test_the_known_list_only_shrinks():
    now = violations()
    gone = {f: sorted(v - now.get(f, set())) for f, v in KNOWN.items() if v - now.get(f, set())}
    assert not gone, f"these imports are gone: delete them from KNOWN in this commit: {gone}"


def test_a_pathed_entry_scans_only_the_named_file():
    """Story 7.10e build 3: JOB_SIDE gained ``router/mcp.py``, an entry with a directory part.
    The walker takes it as that one file — the directory's other files (say ``dispatch.py``)
    stay the store's side — else the entry would read as a coverage it does not give."""
    files = {str(p.relative_to(PKG)) for p in _files()}
    assert "router/mcp.py" in files
    assert "router/dispatch.py" not in files


def test_the_hub_package_imports_nothing_at_load():
    """The status line loads a light module of the hub every few seconds (spec, Views)."""
    tree = ast.parse((PKG / "hub" / "__init__.py").read_text())
    assert not [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]


# The status line's import-cost guard (story 7.10c, spec design review 19 "status_view()"):
# the line runs every few seconds in its own short process with a 100 ms budget, and
# importing hub/core.py costs 105-120 ms against ~26 ms for status.py (measured by the
# review) — so what `import localagents.status` pulls in is pinned here as a SET of modules,
# not a clock (a timing test flakes). The probe pattern is tests/test_monitor_boundary.py's.
_STATUS_IMPORT_PROBE = """
import sys
import localagents.status
heavy = ("localagents.hub.core", "localagents.jobs", "localagents.registry",
         "localagents.hub.boot", "localagents.router")
loaded = sorted(m for m in heavy if m in sys.modules)
print(loaded)
sys.exit(1 if loaded else 0)
"""


def test_importing_status_loads_none_of_the_heavy_modules():
    """Story 7.10c: importing the status line — and, through it, hub/status_view.py — leaves
    the hub's core, the live record, the probes, the boot and the router out of the
    interpreter entirely, in a fresh process (the pattern test_monitor_boundary holds)."""
    src = Path(__file__).resolve().parent.parent / "src"
    p = subprocess.run([sys.executable, "-c", _STATUS_IMPORT_PROBE], cwd=src,
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stdout + p.stderr
    assert p.stdout.strip() == "[]"


# Part 2 of the boundary test (story 7.11): a fresh interpreter per job-side module, the pattern
# tests/test_monitor_boundary.py holds. Part 1's AST scan sees a module's own import statements;
# it cannot see a forbidden module arriving through a NEUTRAL module the job side may import (say
# a job-side file imports localagents.paths and one day paths imports localagents.db). Part 2
# catches that: importing one job-side module in a fresh interpreter loads no module
# ``_forbidden`` names. The way in is stood in for FIRST — every ``localagents.hub`` name the
# file imports, collected from the same AST scan rather than typed — so what loads afterwards is
# only what the module's own graph pulls. A stand-in is a ``types.ModuleType`` whose
# ``__getattr__`` answers every non-dunder name with a dummy, so ``from localagents.hub.boot
# import x`` and module-level uses like ``boot.local()`` succeed without the hub side loading.


_FRESH_INTERPRETER_PROBE = """
import importlib
import sys
import types

FORBIDDEN = {forbidden!r}
HUB_STANDINS = {standins!r}
MODULE = {module!r}


def _forbidden(name):
    # _forbidden()'s rule, over the list passed in (the test file's own FORBIDDEN, by repr):
    # the subprocess cannot import this test module, and importing it here would load the very
    # modules the probe is watching for
    for f in FORBIDDEN:
        if name == f or name.startswith(f + "."):
            return f
    return None


class _Dummy:
    def __call__(self, *args, **kwargs):
        return self

    def __getattr__(self, name):
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return self


_dummy = _Dummy()


def _standin(name):
    m = types.ModuleType(name)
    m.__path__ = []  # the package stand-in: no real submodule can be found through it
    def __getattr__(attr):
        if attr.startswith("__") and attr.endswith("__"):
            raise AttributeError(attr)
        return _dummy
    m.__getattr__ = __getattr__
    sys.modules[name] = m


for name in HUB_STANDINS:
    _standin(name)

importlib.import_module(MODULE)

loaded = sorted(m for m in sys.modules
                if _forbidden(m)
                # the module under test and its ancestor packages load by the import itself and
                # are the module's own identity, never a leak: localagents.router.mcp cannot be
                # imported without localagents.router (whose __init__ is a docstring), and the
                # router package's other modules would still print under their own names
                and m != MODULE and not MODULE.startswith(m + "."))
print(loaded)
sys.exit(1 if loaded else 0)
"""


def _hub_standins() -> list[str]:
    """The hub modules the job side imports, from part 1's own AST scan over EVERY job-side
    file — not only the one under test: a job-side file reaches the hub through names another
    job-side file's import already stood in for (``server.py`` imports ``launch``, and launch
    imports ``hub.tick``), so the union is what covers the module's whole graph. A from-import's
    attribute readings (``localagents.hub.tick.LOAD_SAMPLE_S``) are not modules and are filtered
    by existence; the package itself joins when any of its modules does."""
    real = set()
    for path in _files():
        for n in _imports(path):
            if n == "localagents.hub" or not n.startswith("localagents.hub."):
                continue
            p = PKG.parent / Path(*n.split("."))
            if p.with_suffix(".py").exists() or (p / "__init__.py").exists():
                real.add(n)
    if real:
        real.add("localagents.hub")
    return sorted(real)


@pytest.mark.parametrize("path", _files(), ids=lambda p: str(p.relative_to(PKG)))
def test_importing_a_job_side_module_loads_no_forbidden_module(path):
    """Part 2 (story 7.11), the spec's fresh interpreter: stand-ins for the way in first, then
    the one module, then every loaded module ``_forbidden`` names — the list must be empty. A
    module that cannot be imported under the stand-ins for a reason that is not a forbidden
    import fails here by its own traceback (the assert prints stdout and stderr), never by a
    skip: nothing is silently out of the net."""
    src = Path(__file__).resolve().parent.parent / "src"
    source = _FRESH_INTERPRETER_PROBE.format(forbidden=FORBIDDEN, standins=_hub_standins(),
                                             module=_module_name(path))
    p = subprocess.run([sys.executable, "-c", source], cwd=src,
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stdout + p.stderr
    assert p.stdout.strip() == "[]"


# ---------------------------------------------------------------- data only ("The boundary test", 3)


def test_every_public_act_of_the_hub_carries_the_data_only_check():
    """A later story cannot add an act that skips the check: every public method of Hub —
    coroutine or plain (story 7.5's session acts run where there may be no running loop) —
    must have been wrapped by core.data_only (which stamps the wrapper)."""
    acts = {n: v for n, v in vars(core.Hub).items()
            if not n.startswith("_") and inspect.isfunction(v)}
    assert acts, "Hub has no public coroutine acts at all: this test would pass in silence"
    # story 7.10a: the transitional accessor ``live`` is deleted (spec design review 10 closed,
    # 19 cut it), so every public method of the Hub is an act and this check has no exception.
    naked = sorted(n for n, v in acts.items() if not getattr(v, "_hub_data_only", False))
    assert not naked, f"these acts are not wrapped in @data_only: {naked}"
    # story 7.4b (interface rule 1): `progress` is the one non-data argument of the whole
    # interface, so the pass-through hole must stay exactly this wide: wait passes `progress`
    # and nothing else passes anything.
    passes = {n: sorted(getattr(v, "_hub_passthrough", frozenset())) for n, v in acts.items()}
    assert passes == {**{n: [] for n in passes}, "wait": ["progress"]}, \
        f"only the wait act may pass `progress` through the data check: {passes}"


def test_the_conftest_switch_runs_the_suite_through_the_check():
    """Part 3 says a conftest switch runs the whole suite through the check; without this pin
    the switch could rot (a renamed module, a moved fixture) and the suite would quietly stop
    being the boundary run. True here means the autouse fixture found this module's import."""
    assert core.CHECK_DATA is True


def test_an_act_returning_a_non_data_value_raises(monkeypatch):
    """The check's whole point (spec part 3): an act that hands back a row, a Job or any live
    object fails here, not in a caller holding a reference into the store."""
    monkeypatch.setattr(core, "CHECK_DATA", True)  # not left to the conftest switch: this test is about the flag

    class Broken(core.Hub):
        @core.data_only
        async def bad_act(self):
            return object()

    with pytest.raises(TypeError, match="bad_act"):
        asyncio.run(Broken(lambda: None).bad_act())


@pytest.fixture
def hub_store():
    """A real store on this test's redirected database (conftest), as tests/test_summary_db.py
    builds one; the acts read it through a Hub the way the tools do."""
    store = jobs.JobStore()
    yield store
    store.close()


def _new_job(store, **kw):
    kw.setdefault("task", "the brief")
    kw.setdefault("model", "served-model")
    kw.setdefault("endpoint", "llamacpp")
    kw.setdefault("base_url", "http://x:8080")
    kw.setdefault("cwd", "/tmp")
    kw.setdefault("run_cwd", "/tmp")
    kw.setdefault("isolation", "none")
    kw.setdefault("backend", "llama.cpp")
    kw.setdefault("host", "local")
    return store.new(**kw)


# The full reply dicts of all three acts are pinned tool-side (test_server.py, test_summary_db.py,
# test_database_error_paths.py): these tests pin that the ACT answers every case, and that the
# round trip changed nothing a caller could notice.


def test_job_record_act_own_job_another_processs_job_unknown_id(hub_store):
    hub = core.Hub(lambda: hub_store)  # store_of read at call time, as server's lambda reads its global

    mine = _new_job(hub_store)
    rec = asyncio.run(hub.job_record(mine.id))
    assert rec["id"] == mine.id and rec["status"] == mine.status == "queued"
    assert rec.get("error") is None
    assert {"queue", "forced", "ticket"} <= set(rec)  # the routing extras rode along

    foreign = _new_job(hub_store)
    del hub_store.jobs[foreign.id]  # the row is all a second process's job leaves here
    rec = asyncio.run(hub.job_record(foreign.id))
    assert rec["id"] == foreign.id and rec["status"] == "queued"
    assert rec.get("error") is None and {"queue", "forced", "ticket"} <= set(rec)

    rec = asyncio.run(hub.job_record("nosuchid"))
    assert rec["error"] == "unknown_job" and "nosuchid" in rec["message"]


def test_list_jobs_act_own_jobs_another_processs_job_limit(hub_store):
    hub = core.Hub(lambda: hub_store)
    a = _new_job(hub_store)
    b = _new_job(hub_store)

    out = asyncio.run(hub.list_jobs())
    assert [r["id"] for r in out] == [a.id, b.id]  # newest last, as the tool answers
    assert asyncio.run(hub.list_jobs(limit=1)) == out[-1:]

    del hub_store.jobs[a.id]  # not mine any more: only all=True can see it, from the row
    assert [r["id"] for r in asyncio.run(hub.list_jobs())] == [b.id]
    out_all = asyncio.run(hub.list_jobs(all=True))
    assert [r["id"] for r in out_all] == [a.id, b.id]
    assert all("row_error" not in r for r in out_all)


def test_job_log_act_own_job_another_processs_job_unknown_id_bad_argument(hub_store):
    hub = core.Hub(lambda: hub_store)
    mine = _new_job(hub_store)
    mine.log_text("[start] the own job's line")
    out = asyncio.run(hub.job_log(mine.id))
    assert out["job_id"] == mine.id and out["status"] == "queued"
    assert "the own job's line" in out["transcript"]
    assert "note" not in out  # the directory is there: nothing to say

    foreign = _new_job(hub_store)
    foreign.log_text("[start] the other process's line")
    del hub_store.jobs[foreign.id]
    out = asyncio.run(hub.job_log(foreign.id))
    assert out["job_id"] == foreign.id and out["status"] == "queued"
    assert "the other process's line" in out["transcript"]

    out = asyncio.run(hub.job_log("nosuchid"))
    assert out["error"] == "unknown_job" and "nosuchid" in out["message"]

    assert asyncio.run(hub.job_log(mine.id, tail_lines=-1))["error"] == "bad_argument"


def test_job_requests_act_counts_by_status_unknown_id_any_job_and_the_round_trip(hub_store):
    """Story 7.10f's new view, beside job_log's: a job with three request rows of two statuses,
    a job with none, the NULL status under ``none``, another server's job (the row path answers
    the same), the unknown id — and the data-only round trip: under the suite's CHECK_DATA every
    reply below IS the round-tripped one (the decorator raises on anything not plain data), so
    each equality against a plain dict is the check itself."""
    hub = core.Hub(lambda: hub_store)

    mine = _new_job(hub_store)
    for status in (200, 200, 500):
        mine.record_request({"path": "/v1/messages", "t": 1.0, "status": status, "stream": False})
    out = asyncio.run(hub.job_requests(mine.id))
    assert out == {"total": 3, "by_status": {"200": 2, "500": 1}}
    assert out == json.loads(json.dumps(out))  # the round trip changed nothing a caller sees

    bare = _new_job(hub_store)
    assert asyncio.run(hub.job_requests(bare.id)) == {"total": 0, "by_status": {}}

    unstatused = _new_job(hub_store)
    unstatused.record_request({"path": "/v1/messages", "t": 1.0, "status": None, "stream": False})
    assert asyncio.run(hub.job_requests(unstatused.id)) == {"total": 1, "by_status": {"none": 1}}

    foreign = _new_job(hub_store)
    foreign.record_request({"path": "/v1/messages", "t": 1.0, "status": 200, "stream": False})
    del hub_store.jobs[foreign.id]  # the row is all a second process's job leaves here
    assert asyncio.run(hub.job_requests(foreign.id)) == {"total": 1, "by_status": {"200": 1}}

    out = asyncio.run(hub.job_requests("nosuchid"))
    assert out["error"] == "unknown_job" and "nosuchid" in out["message"]
def test_status_view_act_answers_collect_over_live_rows(hub_store):
    """Story 7.10c (spec point 7): the act takes no caller and answers the same read as
    ``status.collect`` — one store with a queued, a running and a finished job — and the dict
    round-trips as plain data (the conftest switch already runs the call through the check;
    the explicit round-trip names what the act promises). The store setup is the one
    tests/test_status.py drives the same read with."""
    hub = core.Hub(lambda: hub_store)
    now = time.time()
    _new_job(hub_store)  # queued
    r = _new_job(hub_store)
    r.status, r.started_at = "running", now - 30
    r.changed()
    f = _new_job(hub_store)
    f.status, f.started_at, f.finished_at = "succeeded", now - 60, now - 10
    f.changed()

    out = asyncio.run(hub.status_view())  # the act's own clock, its own connection (WAL reads the rows)
    entries, loads = status.collect(now=now, conn=hub_store.conn)  # rows far from every window edge
    assert out == {"entries": entries, "loads": loads}
    assert sorted(e["status"] for e in out["entries"]) == ["queued", "running", "succeeded"]
    assert json.loads(json.dumps(out)) == out


def test_report_act_lands_on_the_live_record_and_the_rows(hub_store):
    """Story 7.8b: the act's own call, through the data-only wrapper — the event list
    round-trips as plain data and lands where the ``Job`` methods put it (the kinds, the
    refusals and the copies are pinned in tests/test_hub_report.py)."""
    hub = core.Hub(lambda: hub_store)
    mine = _new_job(hub_store)
    hub.report(mine.id, [
        {"kind": "log", "text": "[assistant] through the act"},
        {"kind": "tool_call", "t": 1.0, "tool": "Bash", "tool_use_id": "tu-1", "input": "date"},
        {"kind": "tool_result", "tool_use_id": "tu-1", "t": 2.0, "is_error": False},
        {"kind": "state", "write": True, "fields": {"num_turns": 2, "session_id": "s-9"}},
    ])
    out = asyncio.run(hub.job_log(mine.id, tools=1))
    assert "through the act" in out["transcript"]
    assert [r["tool"] for r in out["tool_calls"]] == ["Bash"]
    assert (mine.num_turns, mine.session_id) == (2, "s-9")
    row = hub_store.conn.execute("SELECT num_turns, session_id FROM jobs WHERE id = ?",
                                 (mine.id,)).fetchone()
    assert (row["num_turns"], row["session_id"]) == (2, "s-9")
    with pytest.raises(KeyError, match="unknown job"):  # the store's own answer, not a reply
        hub.report("nosuchid", [{"kind": "log", "text": "x"}])


def test_no_hub_module_imports_the_front():
    """The dependency runs one way: the front imports the hub. A hub module that imports
    ``localagents.server``, even inside a function for a test seam, turns it round (the
    acceptance read of 7.7a found one)."""
    found = {p.name for p in sorted((PKG / "hub").glob("*.py")) if "localagents.server" in _imports(p)}
    assert found == set()


def test_feedback_reads_no_tree():
    """Story 7.9a (design review 18, "The tree is the job side's"): the hub's feedback judges
    the diff facts the runner hands it and never a tree of its own — its source holds no
    call of the tree's readers."""
    src = (PKG / "router" / "feedback.py").read_text()
    assert "read_diff(" not in src and "tree_diff(" not in src


def test_the_gates_path_reads_no_file():
    """Story 7.10b (design review 19, "The brief's text rides with the job"): after submit the
    hub reads no file from a job's directory for the gates — the text rides on the live record
    (``Job._brief``), so the gates' path holds no pointer read. (``apply_verdict``'s two reads
    were story 7.10d's; they are gone — the next test below pins it.)"""
    from localagents.router import feedback
    for fn in (feedback._write_gates, feedback.gates, feedback._brief_of):
        assert "resolve_brief" not in inspect.getsource(fn)


def test_feedback_reads_no_brief_file():
    """Story 7.10d (design review 19, "The router's tools call acts"): ``apply_verdict`` takes
    the job's brief as a parameter — the verdict tool asks ``Hub.job_brief`` for the row's
    task and cwd, resolves the pointer itself and sends the text or the error — so
    ``router/feedback.py`` imports neither ``localagents.brief`` nor ``resolve_brief``, and
    reads no file of a job's (design review 19's table rows 6 and 7)."""
    path = PKG / "router" / "feedback.py"
    assert "localagents.brief" not in _imports(path)
    assert "resolve_brief" not in path.read_text()
