"""``localagents monitor start | stop | restart | status``: the monitor as a process of its own,
detached from the terminal (docs/superpowers/specs/2026-12-30-monitor-start-stop-restart-design.md).

``start`` runs the ordinary foreground command in a new session and waits for it to answer; the
others find a running monitor through the record it keeps (record.py), however it was started.
serve.py hands over here before it parses anything, and owns the flags, the port and the question
whether a monitor answers on it."""

from __future__ import annotations

import argparse
import os
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime

from . import record, serve

VERBS = ("start", "stop", "restart", "status")
START_WAIT_S = 30.0  # a migration and the witness backfill run before the page answers
STOP_WAIT_S = 10.0  # past uvicorn's own GRACEFUL_SHUTDOWN_S for open pages
POLL_S = 0.1

_NOT_GIVEN = object()


def _say(text: str, file=None) -> None:
    print(f"localagents monitor: {text}", file=file or sys.stdout, flush=True)


def _given(flags: list[str]) -> set[str]:
    """The names of the flags that are there, whatever their value: ``--host 127.0.0.1`` is given."""
    blank = argparse.Namespace(**dict.fromkeys(vars(serve.parse_args([])), _NOT_GIVEN))
    return {name for name, value in vars(serve.parse_args(flags, blank)).items() if value is not _NOT_GIVEN}


def _address(flags: list[str]) -> tuple[str, int]:
    a = serve.parse_args(flags)
    return a.host, serve.settings_and_port(a)[2]


def _answers(port: int, *hosts: str) -> bool:
    """Does a monitor answer on ``port`` at any of ``hosts`` or either loopback? For a command that
    has no record to say where the monitor is bound: one on ``::`` answers on ``::1`` alone, and
    the default host would call it stopped (review of the build)."""
    return any(serve.already_serving(h, port) for h in dict.fromkeys([*hosts, "127.0.0.1", "::1"]))


def _running(rec: dict | None) -> bool:
    """Is the process a record names still that monitor?"""
    return rec is not None and record.is_monitor(rec["pid"], rec["born"])


def _unrecorded(port: int, rec: dict | None) -> str:
    """Why a monitor that answers cannot be stopped from here: no record, or one that names
    another process than the one answering (review of the build: the first sentence was said for
    both, and the record was deleted under a monitor that was up)."""
    if rec is None:
        return (f"a monitor answers on port {port} and has no record here (an older version, or "
                "another state directory)")
    return (f"a monitor answers on port {port}, and the record here names pid {rec['pid']}, which is "
            "not that process; the record is kept")


def _find(verb: str, flags: list[str]) -> tuple[str, int]:
    """``_address`` for a command that only looks a monitor up."""
    if _given(flags) - {"port", "config"}:
        _say(f"{verb} takes --port and --config only, to find the monitor", sys.stderr)
        sys.exit(2)
    return _address(flags)


def start(flags: list[str]) -> int:
    a = serve.parse_args(flags)
    host, port = _address(flags)
    url = serve.browse_url(host, port)
    if serve.already_serving(host, port):
        _say(f"already running at {url}")
        if a.open_:
            serve.open_browser(url)
        return 0
    child_flags = [f for f in flags if f != "--open"]
    if not (a.open_ or a.no_open):
        child_flags.append("--no-open")
    path = record.log_path(port)
    with path.open("ab") as log:
        begin = log.tell()
        # -P: `-m` alone would import from the current directory first, which the script does not
        child = subprocess.Popen([sys.executable, "-P", "-m", "localagents", "monitor", *child_flags],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    deadline = time.monotonic() + START_WAIT_S
    while True:
        rc = child.poll()
        if rc is not None:
            with path.open("rb") as log:
                log.seek(begin)  # the log is kept across runs: only this one's lines explain it
                said = log.read().decode(errors="replace").split("\n")
            last = next((line for line in reversed(said) if line.strip()), "it said nothing")
            _say(f"exited at once (status {rc}): {last} · log {path}", sys.stderr)
            return rc if rc > 0 else 1
        # the child's own record, not only an answer: another monitor may have taken the port since,
        # and a stop right after this returns must find it
        rec = record.read(port)
        if rec is not None and rec["pid"] == child.pid and serve.already_serving(host, port):
            _say(f"started at {url} · pid {child.pid} · log {path}")
            return 0
        if time.monotonic() >= deadline:
            _say(f"still starting after {START_WAIT_S:.0f} s, left running · pid {child.pid} · log {path}", sys.stderr)
            return 1
        time.sleep(POLL_S)


def _stop(host: str, port: int) -> int:
    rec = record.read(port)
    if _running(rec):
        pid = rec["pid"]
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # it ended by itself since the look
        deadline = time.monotonic() + STOP_WAIT_S
        while _running(rec):
            if time.monotonic() >= deadline:
                _say(f"pid {pid} still running {STOP_WAIT_S:.0f} s after SIGTERM; record kept", sys.stderr)
                return 1
            time.sleep(POLL_S)
        record.remove(port, pid)  # it does this itself, unless it died some other way
        _say(f"stopped (pid {pid})")
        return 0
    if _answers(port, host, *([rec["host"]] if rec else [])):
        _say(_unrecorded(port, rec) + ": stop it by its pid, or where it was started", sys.stderr)
        return 1  # with the record kept: only a port nothing answers on has a record to clear
    if rec is not None:
        record.remove(port, rec["pid"])
    _say(f"stopped (nothing recorded for port {port})" if rec is None
         else f"stopped (pid {rec['pid']} was not running; record removed)")
    return 0


def stop(flags: list[str]) -> int:
    return _stop(*_find("stop", flags))


def restart(flags: list[str]) -> int:
    host, port = _address(flags)
    rec = record.read(port)
    if rec is not None and _given(flags) <= {"port"}:
        # as it was started: the same flags, read in the same directory, on the same port. All of
        # it is settled before the stop, so what cannot come back is not taken down.
        os.chdir(rec["cwd"])
        flags = rec["argv"]
        if _address(flags)[1] != port:  # the config's port, and the config has changed
            flags = [*flags, "--port", str(port)]
    # everything a start can know is wrong, before the stop: the config, the endpoints, the
    # database and the host (prepare exits 2), and the log this command writes (an OSError, exit 2)
    serve.prepare(serve.parse_args(flags))
    record.log_path(_address(flags)[1]).open("ab").close()
    return _stop(host, port) or start(flags)


def status(flags: list[str]) -> int:
    host, port = _find("status", flags)
    rec = record.read(port)
    if _running(rec):
        since = datetime.fromtimestamp(rec["started"]).isoformat(timespec="seconds")
        print(f"running · pid {rec['pid']} · {serve.browse_url(rec['host'], port)} · since {since} · "
              f"flags {shlex.join(rec['argv']) or '(none)'}")
        return 0
    if _answers(port, host, *([rec["host"]] if rec else [])):
        print(f"running · port {port} · {_unrecorded(port, rec)}")
        return 0
    print("stopped")
    return 1


def main(argv: list[str]) -> None:
    verb, flags = argv[0], argv[1:]
    try:
        code = {"start": start, "stop": stop, "restart": restart, "status": status}[verb](flags)
    except OSError as e:  # no state directory or log to write, no `ps` to look with, another user's process
        _say(f"{verb}: {type(e).__name__}: {e}", sys.stderr)
        code = 2
    sys.exit(code)
