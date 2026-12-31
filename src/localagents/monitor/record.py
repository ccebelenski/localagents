"""What a running monitor says about itself: ``<state dir>/monitor-<port>.json``, one per port.

The serving process writes it once it answers and removes it on the way out (serve.py), so
``stop``, ``restart`` and ``status`` (daemon.py) find a monitor however it was started. This
module is the only reader and writer of the file, and the only judge of whether a pid is a
monitor. Standard library and ``paths`` only."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

from ..paths import state_dir

# ``localagents monitor`` as two adjacent words of a command line, the first one a program or
# module name: ``.../bin/localagents monitor`` and ``python -m localagents monitor``. Both words
# somewhere in the line is not enough: an editor on this package's own files has that.
_COMMAND = re.compile(r"(?:^|[\s/])localagents\s+monitor(?:\s|$)")

_FIELDS = {"pid": int, "host": str, "port": int, "argv": list, "cwd": str, "started": (int, float)}


def record_path(port: int) -> Path:
    return state_dir() / f"monitor-{port}.json"


def log_path(port: int) -> Path:
    """Where a detached monitor's output goes (a foreground one keeps its terminal)."""
    return state_dir() / f"monitor-{port}.log"


def write(port: int, host: str, argv: list[str]) -> Path:
    """Record this process as the monitor on ``port``, replacing what a dead one left. ``argv`` is
    the flags it was started with, and ``cwd`` is what makes them mean the same thing again: a
    relative ``--config`` or ``--db``, and ``./models.yaml`` itself, resolve against it."""
    path = record_path(port)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"pid": os.getpid(), "born": born(os.getpid()), "host": host, "port": port,
                               "argv": argv, "cwd": os.getcwd(), "started": time.time()}))
    os.replace(tmp, path)
    return path


def read(port: int) -> dict | None:
    """The record, or None when there is none to act on: no file, an unreadable one, or anything
    but the whole record ``write`` leaves."""
    try:
        rec = json.loads(record_path(port).read_text())
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(rec, dict):
        return None
    for key, kind in _FIELDS.items():
        if not isinstance(rec.get(key), kind) or isinstance(rec[key], bool):
            return None
    if not isinstance(rec.get("born"), (str, type(None))) or "born" not in rec:
        return None
    return rec if all(isinstance(flag, str) for flag in rec["argv"]) else None


def remove(port: int, pid: int) -> bool:
    """Delete the record if it is ``pid``'s: a monitor that exits late must not take the record of
    the one that replaced it."""
    rec = read(port)
    if rec is None or rec["pid"] != pid:
        return False
    record_path(port).unlink(missing_ok=True)
    return True


def born(pid: int) -> str | None:
    """A mark of WHICH process holds ``pid``: the same for as long as that process lives, and
    another for any later process the pid is given to. On Linux the kernel's own start tick
    (``/proc/<pid>/stat``, field 22: clock ticks after boot, fixed when the process is made, so no
    clock that can be stepped is read); elsewhere ``ps -o lstart=``, the start as the kernel
    stamped it. None when neither can be read (no such process, or no way to look)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return "tick " + stat.rpartition(")")[2].split()[19]  # after "pid (comm)": field 22 is the 20th
    except (OSError, IndexError):
        pass
    if Path("/proc/self/stat").exists():
        return None  # this is Linux and the process is not there: ps's lstart would only wobble
    out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, errors="replace")
    return "lstart " + " ".join(out.stdout.split()) if out.returncode == 0 and out.stdout.strip() else None


def is_monitor(pid: int, mark: str | None = None) -> bool:
    """Is ``pid`` a running localagents monitor, by its command line? A pid another program took
    after a crash or a reboot is not. ``ps`` is the one way that works on Linux and macOS; ``-ww``
    because it otherwise cuts the line to ``COLUMNS``. An ``OSError`` when ``ps`` cannot be run at
    all: not having looked is not an answer, and False would have the caller drop the record of a
    monitor that is still up.

    ``mark`` is a record's ``born``: with it, the process must also be the very one that wrote the
    record, so a later process on a reused pid is not the monitor whatever its command line carries
    (review of the build: the two words alone let a stop signal such a process). A process whose
    mark cannot be read now is not it either: a stop that could not look does not signal. A record
    written where no mark could be read carries None, and the command line decides alone."""
    out = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(pid)], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, errors="replace")
    if out.returncode != 0 or _COMMAND.search(out.stdout) is None:
        return False
    return mark is None or born(pid) == mark
