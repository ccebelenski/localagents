"""A context window reads the same in the terminal and on the page from a million up: 1,048,576
is ``1.0M`` in ``localagents list`` and on the monitor's ctx tile (the operator's listing printed
``1049k``, 2026-12-30). Below a million the page keeps its own figures (one decimal under 100k).

The page side runs app.js under node over tests/fakedom.js, the loader pattern from
tests/test_3_12f.py (copied, never imported: ruling (o))."""

import json
import shutil
import subprocess
from pathlib import Path

from localagents import fleet_list

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "src" / "localagents" / "monitor" / "static"
NODE = shutil.which("node") or "/home/linuxbrew/.linuxbrew/bin/node"

WINDOWS = [999_500, 1_000_000, 1_048_576, 1_050_000, 2_097_152, 10_000_000]


def _compact(tmp_path, values):
    script = tmp_path / "probe.js"
    script.write_text(
        "const path = require('path'), fs = require('fs');\n"
        f"require({json.dumps(str(ROOT / 'tests' / 'fakedom.js'))}).install();\n"
        f"(0, eval)(fs.readFileSync(path.join({json.dumps(str(STATIC))}, 'app.js'), 'utf8'));\n"
        f"const M = window.localagentsMonitor;\n"
        f"process.stdout.write(JSON.stringify({json.dumps(values)}.map(function (v) {{ return M.fmt.compact(v); }})));\n")
    p = subprocess.run([NODE, str(script)], capture_output=True, timeout=60)
    assert p.returncode == 0, p.stderr.decode()
    return json.loads(p.stdout.decode())


def test_the_page_and_the_terminal_agree_from_a_million_up(tmp_path):
    page = _compact(tmp_path, WINDOWS)
    assert page == ["1.0M", "1.0M", "1.0M", "1.1M", "2.1M", "10.0M"]
    assert page == [fleet_list._window(v) for v in WINDOWS]


def test_the_page_keeps_its_figures_below_a_million(tmp_path):
    assert _compact(tmp_path, [0, 999, 1_500, 99_949, 131_072, 262_144, 786_432, 999_499, None]) == [
        "0", "999", "1.5k", "99.9k", "131k", "262k", "786k", "999k", ""]
