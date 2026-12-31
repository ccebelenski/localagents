"""The state dot's ring (docs/superpowers/specs/2026-12-30-calibration-indicator-design.md, "The
page"): the class per calibration state, the tooltip, and the one function every dot comes from.

app.js runs under node over tests/fakedom.js, the loader pattern from tests/test_window_format.py
(copied, never imported: ruling (o)). What the ring looks like is tools/smoke/ring.js's to read."""

import json
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from localagents.hub import calibration_state

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "src" / "localagents" / "monitor" / "static"
NODE = shutil.which("node") or "/home/linuxbrew/.linuxbrew/bin/node"
T = datetime(2026, 12, 28, 12, 0).timestamp()  # a local noon: the date is the same day either way


def _dots(tmp_path, calls):
    """``stateDot`` over a JavaScript list of argument lists: each element's tag and attributes."""
    script = tmp_path / "probe.js"
    script.write_text(
        "const path = require('path'), fs = require('fs');\n"
        f"require({json.dumps(str(ROOT / 'tests' / 'fakedom.js'))}).install();\n"
        f"(0, eval)(fs.readFileSync(path.join({json.dumps(str(STATIC))}, 'app.js'), 'utf8'));\n"
        "const M = window.localagentsMonitor;\n"
        f"process.stdout.write(JSON.stringify({calls}.map(function (a) {{\n"
        "  const el = M.stateDot.apply(null, a);\n"
        "  return { tag: el.tagName, attrs: el.attrs };\n"
        "})));\n")
    p = subprocess.run([NODE, str(script)], capture_output=True, timeout=60)
    assert p.returncode == 0, p.stderr.decode()
    return json.loads(p.stdout.decode())


def test_the_dot_keeps_its_state_class_and_gains_a_ring_class_per_state(tmp_path):
    states = list(calibration_state.STATES)
    dots = _dots(tmp_path, json.dumps([["live", {"state": s, "at": T}] for s in states]))
    assert [d["attrs"]["class"] for d in dots] == [
        "sdot sdot-live cal-none", "sdot sdot-live cal-calibrated",
        "sdot sdot-live cal-needs_recalibration", "sdot sdot-live cal-calibrating"]
    down, dormant = _dots(tmp_path, json.dumps([[s, {"state": "calibrated", "at": T}]
                                                for s in ("down", "dormant")]))
    assert down["attrs"]["class"] == "sdot sdot-down cal-calibrated"
    assert dormant["attrs"]["class"] == "sdot sdot-dormant cal-calibrated"
    css = (STATIC / "app.css").read_text()
    for s in states:  # and the stylesheet draws each
        assert re.search(r"\.sdot\.cal-" + s + r" \{[^}]*outline", css), s


def test_no_calibration_fact_draws_the_dot_as_it_was(tmp_path):
    calls = ("[['down', null], ['down', undefined], ['down'], ['down', {}], ['down', {state: 'bogus'}],"
             " ['down', {state: 7}], ['down', {state: 'toString'}], ['down', 'calibrated']]")
    dots = _dots(tmp_path, calls)
    assert len(dots) == 8
    for d in dots:
        assert d == {"tag": "SPAN", "attrs": {"class": "sdot sdot-down", "title": "down", "role": "img",
                                              "aria-label": "down"}}


def test_the_tooltip_says_both(tmp_path):
    dots = _dots(tmp_path, json.dumps([
        ["live", {"state": "none", "at": None}], ["live", {"state": "calibrated", "at": T}],
        ["down", {"state": "needs_recalibration", "at": T}], ["live", {"state": "calibrating", "at": T}],
        ["dormant", {"state": "calibrated", "at": T}],
        # a completed run whose finish was never written: no date to give, so none is made up
        ["live", {"state": "calibrated", "at": None}], ["live", {"state": "needs_recalibration", "at": None}]]))
    assert [d["attrs"]["title"] for d in dots] == [
        "live · not calibrated", "live · calibrated 2026-12-28",
        "down · needs recalibration (calibrated 2026-12-28)", "live · calibrating now",
        "dormant · calibrated 2026-12-28",
        "live · calibrated", "live · needs recalibration"]
    for d in dots:  # said to a screen reader as well as to a pointer
        assert d["attrs"]["aria-label"] == d["attrs"]["title"] and d["attrs"]["role"] == "img"
        assert "aria-hidden" not in d["attrs"]


def test_a_date_is_only_made_from_a_finite_number(tmp_path):
    """Review of the build (probe 4): NaN, Infinity and an ISO string printed "NaN-NaN-NaN"."""
    script = ('[["live", {state: "calibrated", at: NaN}], ["live", {state: "calibrated", at: Infinity}],'
              ' ["live", {state: "calibrated", at: "2026-12-28"}], ["live", {state: "calibrated", at: "1798000000"}],'
              ' ["down", {state: "needs_recalibration", at: NaN}], ["live", {state: "calibrated", at: {}}]]')
    assert [d["attrs"]["title"] for d in _dots(tmp_path, script)] == [
        "live · calibrated", "live · calibrated", "live · calibrated", "live · calibrated",
        "down · needs recalibration", "live · calibrated"]


def test_every_dot_on_the_page_comes_from_the_one_function():
    for name in ("app.js", "endpoint.js", "job.js"):
        text = (STATIC / name).read_text()
        outside = re.sub(r"  function stateDot\(.*?\n  }\n", "", text, flags=re.S)
        assert "sdot" not in re.sub(r"//.*", "", outside), name
    app, endpoint = (STATIC / "app.js").read_text(), (STATIC / "endpoint.js").read_text()
    assert app.count("stateDot(ep.state, ep.calibration)") == 3  # live, down, dormant
    assert endpoint.count("M.stateDot(ep.state, ep.calibration)") == 1  # the detail page's head
