"""``localagents list``: which endpoints are up and what they serve, once, on a terminal.

A rendering of ``hub.fleet.fleet_view``, the function behind ``list_models``, so the two cannot
disagree. It asks ``fleet`` directly and not the ``Hub``: the hub's act also remembers a look for
``run_agent``, and that memory belongs to a running MCP server.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from functools import cached_property
from pathlib import Path
from typing import Any

from . import db
from .hub import fleet, look
from .registry import DEFAULT_CONFIG_LOCATIONS, Registry, config_path

HEADER = ["ENDPOINT", "BACKEND", "STATE", "MODEL", "CONTEXT", "SLOTS", "QUEUE", "JOBS"]

# The model's calibration state (hub.calibration_state.STATES), printed after the state word.
GLYPHS = {"none": "●", "calibrated": "◉", "needs_recalibration": "◎", "calibrating": "◌"}


class _Reader:
    """What ``fleet_view`` reads of a store: its connection, opened inside the view's own guard so
    a database that cannot be opened is the view's ``facts_error``. Not a ``JobStore``, whose first
    use registers this process as an MCP server (a row kept for good); the status line reads the
    database the same way, through ``db.open_db``."""

    @cached_property
    def conn(self) -> sqlite3.Connection:
        return db.open_db()


def _up_names(view: dict) -> set[str]:
    """The names of the entries that are up, a router entry included."""
    real, _ = look.real_and_down(view)
    return {n for n, _ in real} | {n for n, e in view["endpoints"].items() if e.get("router") and e.get("up")}


def _tilde(path: str | Path) -> str:
    try:
        return f"~/{Path(path).relative_to(Path.home())}"
    except ValueError:
        return str(path)


def _window(tokens: int | None) -> str:
    """A window as a person reads it: 131072 is ``131k``, 1048576 is ``1.0M`` (the operator's
    fleet printed ``1049k``); under 1000 as it is. Halves round up, not to even. The monitor
    page's ``fmt.compact`` writes the same figures from a million up."""
    if tokens is None:
        return "-"
    if tokens < 1000:
        return str(tokens)
    thousands = (tokens + 500) // 1000
    if thousands < 1000:
        return f"{thousands}k"
    tenths = (tokens + 50_000) // 100_000
    return f"{tenths // 10}.{tenths % 10}M"


def _jobs(sessions: dict | None) -> str:
    s = sessions or {}
    return ", ".join(f"{s[key]} {word}" for key, word in (("ours", "running"), ("foreign", "foreign"))
                     if s.get(key)) or "-"


def _up(entry: dict, model: str) -> str:
    """The STATE cell of a served model: the word, and its glyph when the view has the fact."""
    known = (entry.get("calibration") or {}).get(model)
    glyph = GLYPHS.get(known.get("state")) if isinstance(known, dict) else None  # anything else is no fact
    return f"up {glyph}" if glyph else "up"


def _rows(name: str, entry: dict, up: bool) -> list[list[str]]:
    head = [name, entry["backend"], "up" if up else "down"]
    if not up:
        # one line: httpx's status errors carry a second one that only links to documentation
        reason = (entry.get("error") or "no reason given").partition("\n")[0]
        return [[*head, f"({reason})"]]
    models = entry.get("models") or ["-"]  # up and serving nothing still has its row
    if entry.get("router"):
        window = "-".join(dict.fromkeys(map(_window, entry.get("context_range") or []))) or "-"
        return [[*head, m, window, "", "", ""] for m in models]
    free, queued = fleet.free_and_queued(entry)
    sessions = entry.get("sessions")
    load = ["-" if free is None else f"{free}/{sessions['capacity']} free",
            "-" if queued is None else str(queued), _jobs(sessions)]
    context = entry.get("context") or {}
    return [[*head[:2], _up(entry, m), m, _window(context.get(m)), *load] for m in models]


def render(view: dict[str, Any]) -> str:
    """The table and its closing line, from a full ``fleet_view`` dict. A down row ends at its
    reason, which is a sentence and not a cell: it widens no column."""
    endpoints, config = view["endpoints"], view["config"]
    if not endpoints:
        # config_path answers its first default when it found none: then it looked in them all
        missed = Path(config) == DEFAULT_CONFIG_LOCATIONS[0] and not Path(config).exists()
        looked = DEFAULT_CONFIG_LOCATIONS if missed else [config]
        return f"No endpoints configured (looked in {', '.join(map(_tilde, looked))})."
    up = _up_names(view)
    rows = [HEADER, *(r for name, entry in endpoints.items() for r in _rows(name, entry, name in up))]
    full = [r for r in rows if len(r) == len(HEADER)]
    widths = [max(len(r[i]) for r in (rows if i < 3 else full)) for i in range(len(HEADER))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]
    return "\n".join([*lines, "", f"{len(up)} of {len(endpoints)} up · config {_tilde(config)}"])


async def _view(reg: Registry) -> dict[str, Any]:
    store = _Reader()
    try:
        return await fleet.fleet_view(store, reg)
    finally:
        if "conn" in vars(store):
            store.conn.close()


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(
        prog="localagents list",
        description="which endpoints are up and what they serve: probes each one once and prints a "
                    "table; the mark after `up` is the model's calibration: ● none, ◉ calibrated, "
                    "◎ needs recalibration, ◌ calibrating now; exits 0 when at least one model "
                    "server is up, 1 when none is, 2 when the config cannot be read or --config "
                    "names no file")
    ap.add_argument("--config", help="path to models.yaml (default: LOCALAGENTS_CONFIG, ./models.yaml, "
                                     "~/.config/localagents/models.yaml)")
    ap.add_argument("--json", action="store_true",
                    help="print the short listing as JSON, as list_models(brief=true) returns it")
    a = ap.parse_args(argv)
    config = Path(a.config).expanduser().resolve() if a.config else config_path()
    if a.config and not config.is_file():
        # a path that was typed and is not there is a mistake, where a default lookup that finds
        # nothing is an empty fleet (Registry.load reads a missing file as empty)
        print(f"localagents list: no config file at {config}", file=sys.stderr)
        sys.exit(2)
    try:
        reg = Registry.load(config)
    except Exception as e:  # noqa: BLE001  the file is operator input: say it, never a traceback
        print(f"localagents list: cannot read the config {config}: {type(e).__name__}: "
              + " ".join(str(e).split()), file=sys.stderr)
        sys.exit(2)
    view = asyncio.run(_view(reg))
    # flushed: piped, stdout is block-buffered and the stderr line below would land above the table
    print(json.dumps(fleet.brief(view), indent=1) if a.json else render(view), flush=True)
    if "facts_error" in view:
        print("localagents list: the job facts (SLOTS, QUEUE, JOBS) are missing: "
              + " ".join(view["facts_error"].split()), file=sys.stderr)
    # a real endpoint, as --json's `models` are: a router entry that answers while every server
    # behind it is down has nothing to run a job on
    sys.exit(0 if look.real_and_down(view)[0] else 1)
