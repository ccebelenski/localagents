"""Pure functions both sides read (Epic 7, story 7.10c; spec design review 19, "Small
moves"): the process-ancestry walk to the Claude Code session above us (story 1.9 item 9,
until here ``db.session_pid``), the one elapsed-span rule (story 7.3, until here
``derive.elapsed_span``), and from story 7.10e build 2 the definitions document's shape check
(``validate``, with the ``DIMENSIONS`` and ``BANDS`` it reads, until here
``router/definitions.py``) — the router's definitions tool keeps its argument check job side
(7.10d, design review 19), and the module that owns the check is the store side's. The status
line reads the first two, and it may not load the store or the readers to reach them (spec
"Settled by the design review", 7); they live here instead, and ``db``, ``derive`` and
``definitions`` re-export the names for the importers that still name them there.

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


# the seven dimensions, in the order d3's request carries them (router-design spec §5)
DIMENSIONS = ("software_dev", "language", "tool_use", "computer_use", "complexity", "specification",
              "context_load")
BANDS = ("0", "1", "2", "3", "4")


def validate(document) -> None:
    """The document's shape: all seven dimensions, each an entry with the type the spec pins
    for it (``choice`` for language, ``score`` for the other six — §5), a non-empty
    instruction and a non-empty criteria. A ``score`` entry's criteria are keyed exactly by the
    five bands; a ``choice`` entry's by its options, ``none`` among them. Raises ValueError
    naming the missing or malformed key."""
    if not isinstance(document, dict):
        raise ValueError(f"the document is a mapping of dimension to entry, got {type(document).__name__}")
    missing = [d for d in DIMENSIONS if d not in document]
    if missing:
        raise ValueError(f"the document is missing the dimensions: {', '.join(missing)}")
    unknown = sorted(set(document) - set(DIMENSIONS))
    if unknown:
        raise ValueError(f"the document carries dimensions the router does not ask: {', '.join(unknown)}")
    for name in DIMENSIONS:
        entry = document[name]
        if not isinstance(entry, dict):
            raise ValueError(f"{name}: an entry is a mapping, got {type(entry).__name__}")
        # the spec pins each dimension's kind (§5): language is the one choice question
        # (its answer is an option), the other six score (their answer is a band). A
        # revision that reshaped one would move every scorecard cell citing it
        expected_type = "choice" if name == "language" else "score"
        if entry.get("type") != expected_type:
            raise ValueError(f"{name}: type is '{expected_type}', got {entry.get('type')!r}")
        instruction = entry.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            raise ValueError(f"{name}: the instruction is a non-empty string")
        criteria = entry.get("criteria")
        if not isinstance(criteria, dict) or not criteria:
            raise ValueError(f"{name}: criteria is a non-empty mapping")
        if not all(isinstance(k, str) and k and isinstance(v, str) and v.strip() for k, v in criteria.items()):
            raise ValueError(f"{name}: every criterion is a non-empty string under a non-empty key")
        if entry["type"] == "score":
            if set(criteria) != set(BANDS):
                raise ValueError(f"{name}: a score's criteria are keyed exactly by the bands 0..4")
        elif "none" not in criteria:
            # language is neutral when none or uncertain (router-design §5), so none must be askable
            raise ValueError(f"{name}: a choice over languages carries 'none'")
