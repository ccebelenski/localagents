"""A tab left open across `localagents monitor restart` onto other code reloads itself
(docs/superpowers/specs/2026-12-30-monitor-start-stop-restart-design.md, "A page open across a
restart"). Every snapshot carries the server's `build` (story 1.14); the page keeps the first one
it saw and reloads when a later snapshot names another. A dropped connection or a restart onto
the same code changes nothing.

The behavioural tests run the page scripts under node over tests/fakedom.js, the loader pattern
from tests/test_3_12f.py (copied, never imported: ruling (o))."""

import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "src" / "localagents" / "monitor" / "static"

NODE = shutil.which("node") or "/home/linuxbrew/.linuxbrew/bin/node"

_PROLOGUE = """
const path = require("path"), fs = require("fs");
require(%(fakedom)s).install();
%(before)s
for (const f of ["app.js", "job.js", "endpoint.js"]) (0, eval)(fs.readFileSync(path.join(%(static)s, f), "utf8"));
const M = window.localagentsMonitor;
const out = (function () {
%(body)s
})();
Promise.resolve(out).then(function (o) { process.stdout.write(JSON.stringify(o)); });
"""


def _page_js(tmp_path, body: str, before: str = ""):
    script = tmp_path / "page_probe.js"
    script.write_text(_PROLOGUE % {"fakedom": json.dumps(str(ROOT / "tests" / "fakedom.js")),
                                   "static": json.dumps(str(STATIC)), "body": body, "before": before})
    p = subprocess.run([NODE, str(script)], capture_output=True, text=False, timeout=60)
    assert p.returncode == 0, (p.stderr.decode(), p.stdout.decode())
    return json.loads(p.stdout.decode())


def test_the_first_build_is_the_pages_own_and_the_same_build_is_no_change(tmp_path):
    out = _page_js(tmp_path, """
      return [M.codeChanged("0.9+abc1234"), M.codeChanged("0.9+abc1234"), M.codeChanged("0.9+abc1234")];
    """)
    assert out == [False, False, False]


def test_another_build_is_a_change_and_stays_one(tmp_path):
    """The page's own build is the FIRST it saw: a later one does not become the new baseline, so
    a reload that somehow did not happen is asked for again at the next snapshot."""
    out = _page_js(tmp_path, """
      return [M.codeChanged("0.9+abc1234"), M.codeChanged("0.9+def5678"), M.codeChanged("0.9+def5678"),
              M.codeChanged("0.9+abc1234")];
    """)
    assert out == [False, True, True, False]


def test_a_missing_build_says_nothing_either_way(tmp_path):
    """A snapshot without a build (null, absent, empty) neither sets the page's build nor counts
    as a change: a server that cannot name its code never makes the page reload in a loop."""
    out = _page_js(tmp_path, """
      return [M.codeChanged(null), M.codeChanged(undefined), M.codeChanged(""),
              M.codeChanged("0.9+abc1234"),               // the first NAMED build is the page's own
              M.codeChanged(null), M.codeChanged(""),     // then silence is not a change
              M.codeChanged("0.9+def5678")];
    """)
    assert out == [False, False, False, False, False, False, True]


def test_a_build_that_is_not_a_string_says_nothing(tmp_path):
    """Review probe 4: an object build is a fresh object at every JSON.parse, so it differed from
    the page's own every time and the page reloaded on every snapshot, for ever. Only a non-empty
    string is a build: anything else neither sets the page's build nor counts as a change."""
    out = _page_js(tmp_path, """
      var obj = function () { return JSON.parse('{"v": "0.9+abc1234"}'); };
      return [M.codeChanged(obj()), M.codeChanged(obj()), M.codeChanged(0), M.codeChanged(7), M.codeChanged(true),
              M.codeChanged(["0.9"]),
              M.codeChanged("0.9+abc1234"),   // the first string is the page's own
              M.codeChanged(obj()), M.codeChanged(0),
              M.codeChanged("0.9+def5678")];
    """)
    assert out == [False] * 9 + [True]


# A stand-in EventSource that keeps its listeners, so a test can deliver stream events by hand.
_FAKE_STREAM = """
global.SOURCES = [];
global.EventSource = function (url) { this.url = url; this.on = {}; this.closed = false; SOURCES.push(this); };
global.EventSource.prototype.addEventListener = function (t, fn) { this.on[t] = fn; };
global.EventSource.prototype.close = function () { this.closed = true; };
global.RELOADS = 0;
// the shell's elements by id (fakedom has no index.html): one stand-in element per id asked for
global.BY_ID = {};
document.getElementById = function (id) { return BY_ID[id] || (BY_ID[id] = document.createElement("div")); };
"""


def test_a_snapshot_from_other_code_reloads_before_anything_is_drawn(tmp_path):
    """Through the real stream handler: the first snapshot is drawn, a second with the same build
    is drawn, a third with another build reloads the page and is NOT drawn (the old scripts never
    render the new server's data)."""
    out = _page_js(tmp_path, """
      window.location.reload = function () { RELOADS += 1; };
      var drawn = [];
      M.onSnapshot(function () { drawn.push(M.state.snap.build); });  // runs at the end of every render
      var es = M.connect();
      var send = function (build) {
        var snap = JSON.parse(JSON.stringify(BASE)); snap.build = build;
        try { es.on.snapshot({ data: JSON.stringify(snap) }); } catch (e) { return String(e); }
        return null;
      };
      var errs = [send("0.9+abc1234"), send("0.9+abc1234")];
      var before = RELOADS;
      errs.push(send("0.9+def5678"));
      return { errs: errs, before: before, after: RELOADS, drawn: drawn, held: M.state.snap.build };
    """, before=_FAKE_STREAM + "global.BASE = %s;" % json.dumps(_snapshot()))
    assert out["errs"] == [None, None, None], out["errs"]
    assert out["before"] == 0 and out["after"] == 1
    assert out["drawn"] == ["0.9+abc1234", "0.9+abc1234"]  # the third never reached the page
    assert out["held"] == "0.9+abc1234"


def _snapshot() -> dict:
    """The smallest snapshot the overview renders: the real route's answer over an empty store."""
    import asyncio
    import sqlite3

    from localagents import db
    from localagents.monitor import app as app_mod
    from localagents.monitor.config import MonitorSettings
    from localagents.registry import Registry

    import httpx

    path = Path(db.db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    db.open_db(path).close()
    reg = Registry.load()
    app = app_mod.make_app(lambda: db.open_db(path), reg, MonitorSettings(), asyncio.Event())

    async def get():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            return (await c.get("/api/snapshot")).json()

    return asyncio.run(get())
