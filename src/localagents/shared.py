"""Two pure functions both sides read (Epic 7, story 7.10c; spec design review 19, "Small
moves"): the process-ancestry walk to the Claude Code session above us (story 1.9 item 9,
until here ``db.session_pid``) and the one elapsed-span rule (story 7.3, until here
``derive.elapsed_span``). The status line reads both, and it may not load the store or the
readers to reach them (spec "Settled by the design review", 7); they live here instead, and
``db`` and ``derive`` re-export the names for the importers that still name them there.

Standard library only, importing nothing from the package, so both sides may import it, as
``tree.py`` is."""

from __future__ import annotations

import os
import time


def elapsed_span(started_at: float | None, created_at: float | None,
                 finished_at: float | None = None,
                 now: float | None = None) -> float | None:
    """The seconds a job spans — the one rule (story 7.3; spec "Single owners": a job's
    elapsed time, one function where the code had seven). Its start is ``started_at``, or
    ``created_at`` before it started; the span runs to ``finished_at`` when that is set, else
    to ``now``, the caller's clock (``time.time()`` when none is given). None when no start is
    known: showing "no start" is the caller's own choice (0, 0.0, None), as is rounding."""
    start = started_at or created_at
    if start is None:
        return None
    end = finished_at if finished_at is not None else (time.time() if now is None else now)
    return end - start


def _is_claude(pid: int, comm: str) -> bool:
    """Is ``pid`` the Claude Code session? The native binary's ``comm`` is ``claude``; an
    npm-installed one runs as ``node`` with the npm shim's entry (``.../bin/claude``) as an
    argument, so its ``cmdline`` is what names it. Modern node names its main thread in
    ``comm`` — ``node-MainThread`` on node 26 — so the comm test accepts ``node`` and
    ``node-…`` alike (review of 1.9a, row 2). Only argv[0] and argv[1] are compared with
    ``claude``: the interpreter slot and the script slot, where npm's shim lands. A
    ``claude`` further along is an argument to some other program (``node something.js
    --name claude``), not this process being the session. A cmdline that cannot be read is
    not the session and the walk goes on (story 1.9a row 5)."""
    if comm == "claude":
        return True
    if not (comm == "node" or comm.startswith("node-")):
        return False
    try:
        with open(f"/proc/{pid}/cmdline") as f:
            args = f.read().split("\0")
    except OSError:
        return False
    return any(os.path.basename(arg) == "claude" for arg in args[:2])


def session_pid(start_pid: int | None = None) -> int | None:
    """Pid of the nearest Claude Code process above ``start_pid`` (default: this process): the
    session this process runs under, native ``claude`` or an npm-installed one running as
    ``node`` (story 1.9a row 5). Lives here because both ``status`` (the walk the status line
    does) and ``jobs`` (the ``mcp_servers.owner`` the line matches against) need the same
    answer — the server wrote its parent pid while the line walked to claude, so a session's own
    jobs rendered as "+N other" (story 1.9 item 9). None when there is no such ancestor. Stdlib
    only; ``open`` goes through the module global so a test can fake /proc."""
    pid = os.getpid() if start_pid is None else start_pid
    for _ in range(12):
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read()
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
            with open(f"/proc/{ppid}/comm") as f:
                comm = f.read().strip()
        except (OSError, ValueError, IndexError):
            return None
        if _is_claude(ppid, comm):
            return ppid
        if ppid <= 1:
            return None
        pid = ppid
    return None
