"""Render the Claude Code status line from the shared SQLite tables (story 1.5a).

Every MCP server keeps its ``mcp_servers`` row alive with a heartbeat and writes its jobs,
requests and tool calls to the database; ``render()`` reads the live servers' jobs and prints
one line, e.g. ``local: ⟳ Qwen3.8-Flash-Next 1m18s 4 calls · ✓ Muse-Glimmer-30B 3m02s``.
``render_lines()`` (story 1.11) is the multi-line form: one header per endpoint the session's
jobs run on, one indented row per job (mark, model, elapsed, calls, files, ctx, t/s,
compactions, last activity), a trailing line for other sessions' jobs. The
``localagents statusline`` command runs ``render_lines()`` by default and ``render()`` under
``--one-line``, and nothing else, so it stays fast enough for every status-line refresh:
stdlib plus ``shared`` and the hub's one store-read module (``hub.status_view``, story
7.10c — it loads ``db``/``derive``, the liveness module ``hub.live``, and the shared pure
functions, and nothing of the job side), under 100 ms, and it never creates or fails on the
database (no live servers or no database yet prints the empty line).
"""

from __future__ import annotations

import time
from typing import Any

from . import shared
# The store read and the helpers both sides use (story 7.10c): BY NAME, so status.collect,
# status._job_root, status.read_sample and the rest keep resolving for the tick and the tests
# while the definitions live on the hub side (since story 7.11 the monitor reads _job_root
# from its owner, hub/status_view.py, directly). `collect` is bound here too:
# render and render_lines call the bare name, so a test patching status.collect reaches them.
from .hub.status_view import (  # noqa: F401 -- re-exported for the callers that name them on status
    KEEP_FINISHED_S, _SESSIONS_SQL, _job_root, _n, collect, load_sample, read_sample,
    sessions_text, with_queued,
)

MAX_ACTIVITY = 60


def short_model(served_id: str) -> str:
    """``unsloth/Qwen3.8-Flash-Next-GGUF:UD-IQ4_XS`` -> ``Qwen3.8-Flash-Next``."""
    name = served_id.rsplit("/", 1)[-1].split(":", 1)[0]
    for suffix in ("-GGUF", "-gguf", "-EXL3", "-exl3"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name or served_id


def fmt_elapsed(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def load_summary(probe: dict[str, Any], queued: int = 0) -> str | None:
    """Compact endpoint load from a registry probe: ``1/1 slots`` (llama.cpp; strata adds
    ``2 wait`` when requests are queued) or ``2 run 1 wait kv 34%`` (vLLM), then ``q<n>`` when
    ``queued`` jobs wait in our queue (``with_queued``). None when there is none of these.

    The OLD sample format (status-sessions): the sampler writes ``load_sample`` now, but a
    server still running older code writes this text into the same table, so ``read_sample``
    still reads it; this function is that format's definition, and the reader's tests parse
    its output."""
    slots = probe.get("slots") or {}
    load = probe.get("load") or {}
    out: str | None = None
    if "busy" in slots and "total" in slots:
        out = f"{slots['busy']}/{slots['total']} slots"
        if load.get("requests_waiting"):  # strata reports its queue depth beside the slots
            out += f" {load['requests_waiting']} wait"
    elif "requests_running" in load:
        parts = [f"{load['requests_running']} run"]
        if load.get("requests_waiting"):
            parts.append(f"{load['requests_waiting']} wait")
        if load.get("kv_cache_usage") is not None:
            parts.append(f"kv {round(100 * load['kv_cache_usage'])}%")
        out = " ".join(parts)
    return with_queued(out, queued)


def my_owner() -> int | None:
    """Pid of the nearest Claude Code process above us (native ``claude``, or an npm install
    running as ``node``): the session whose status line is asking. None when there is none
    (then every job counts as ours). The walk lives in ``shared.session_pid`` — the server
    writes the same answer as its row's ``owner``, so a session's own jobs match instead of
    folding into "+N other" (story 1.9 item 9; the module is 7.10c's)."""
    return shared.session_pid()


def display_activity(text: str | None, root: str | None, limit: int = MAX_ACTIVITY) -> str | None:
    """The status row's view of a job's raw ``last_activity`` (story 1.11b): ONE line — every
    run of whitespace, newlines of a multi-line Bash command included, collapses to a single
    space, then stripped — with paths under the job's root shown relative to it (every
    occurrence of ``root + "/"`` goes, so the 60-char budget reaches the file name instead of
    the worktree prefix), and cut to ``limit`` characters AFTER relativising. None in, None
    out. Pure: the raw text on the job row and in ``derive.last_tool`` is never touched —
    only the row's rendering changes here."""
    if text is None:
        return None
    text = " ".join(text.split())
    if root:
        text = text.replace(root + "/", "")
    return text[:limit]


# dropped (router 11): a job that left the queue without ever running; the down arrow reads as
# "fell off the queue", is one cell wide in every terminal font, and is no other status's mark
MARK = {"queued": "…", "running": "⟳", "succeeded": "✓", "failed": "✗", "timeout": "⏱", "cancelled": "∅", "lost": "†",
        "dropped": "↓"}


def _entry_bits(e: dict[str, Any]) -> list[str]:
    """The bits render_entry (one line) and the multi-line row builder share: calls, files,
    ctx, t/s for a running job; files for a succeeded one (story 1.5a's set, unchanged)."""
    if e.get("status") != "running":
        return [_n(e["files"], "file")] if e.get("status") == "succeeded" and e.get("files") else []
    bits: list[str] = []
    if e.get("tool_calls"):
        bits.append(_n(e["tool_calls"], "call"))
    if e.get("files"):
        bits.append(_n(e["files"], "file"))
    if e.get("ctx_pct") is not None:
        bits.append(f"ctx {e['ctx_pct']}%")
    if e.get("gen_tps"):
        bits.append(f"{e['gen_tps']} t/s")
    return bits


def _row_bits(e: dict[str, Any]) -> list[str]:
    """The multi-line row's bits (story 1.11): the shared bits, plus the compaction count
    (when > 0, on finished rows too — a trailing indicator of a tuning problem, ruling on the
    1.11 review) and the last activity, which stays running-only. The one-line form shows
    neither."""
    bits = _entry_bits(e)
    if e.get("compactions"):
        bits.append(_n(e["compactions"], "compaction"))
    if e.get("status") == "running":
        activity = display_activity(e.get("last_activity"), e.get("root"))
        if activity:  # one line, relative, cut to MAX_ACTIVITY (story 1.11b)
            bits.append(activity)
    return bits


# Epic 6.4: the harness every job ran in before there was a choice; only another one is marked
DEFAULT_HARNESS = "claude-code"


def _cal_mark(e: dict[str, Any]) -> str:
    """The marks beside a job's status mark: `cal` for a calibration probe (router 8, spec §10),
    and the harness's name for a job that did not run in Claude Code (Epic 6.4)."""
    harness = e.get("harness") or DEFAULT_HARNESS
    return ("cal " if e.get("calibration") else "") + ("" if harness == DEFAULT_HARNESS else f"{harness} ")


def _head_elapsed(e: dict[str, Any], now: float) -> str:
    """The head's elapsed text, shared by render_entry and _job_row: the one span rule
    (story 7.3; ``shared.elapsed_span`` since 7.10c). The entry's ``started_at`` is already
    started_at-or-created_at (collect's reduction, in hub/status_view.py now), so the line
    passes `now` as the rule's second start candidate: an
    entry with no start at all counts from now, exactly as these heads did before the span
    had one owner, and `or None` keeps the finished_at-or-now fallback identical."""
    span = shared.elapsed_span(e.get("started_at"), now, e.get("finished_at") or None, now)
    return fmt_elapsed(span)


def render_entry(e: dict[str, Any], now: float) -> str:
    head = (f"{MARK.get(e.get('status', ''), '?')} {_cal_mark(e)}"
            f"{short_model(e.get('model', ''))} {_head_elapsed(e, now)}")
    bits = _entry_bits(e)
    if not bits:
        return head
    return f"{head} " + " ".join(bits)


def _job_row(e: dict[str, Any], now: float) -> str:
    """One indented multi-line row (story 1.11): the same head as render_entry, the row's
    bits joined by ` · `."""
    head = (f"  {MARK.get(e.get('status', ''), '?')} {_cal_mark(e)}"
            f"{short_model(e.get('model', ''))} {_head_elapsed(e, now)}")
    bits = _row_bits(e)
    if not bits:
        return head
    return f"{head} · " + " · ".join(bits)


def _split_by_owner(entries: list[dict[str, Any]], owner: int | None,
                    sessions: frozenset[str] | None = None) -> tuple[list[dict[str, Any]], int]:
    """This session's entries, and the number of other-session jobs that count as traffic.
    A calibration probe is shown like any job when it is ours, but it is not traffic: another
    session's probe adds nothing to the `+N` count (router 8, spec §10).

    ``sessions`` (Epic 6.12): an OpenCode session's family — itself and the relay subagents it
    started — matched against each job's ``owner_session`` instead of the server's owner pid. An
    OpenCode process tree has no Claude Code process to find, and a relay's job runs under the
    relay's own session."""
    if sessions is not None:
        def ours(e: dict[str, Any]) -> bool:
            return e.get("owner_session") in sessions
    else:
        def ours(e: dict[str, Any]) -> bool:
            return owner is None or e.get("owner") == owner
    mine = [e for e in entries if ours(e)]
    others = sum(1 for e in entries if not e.get("calibration") and not ours(e))
    return mine, others


def render(now: float | None = None, prefix: str = "local: ", sep: str = " · ", owner: int | None = None) -> str:
    """One line for the status bar, or an empty string when no live server has jobs to show.

    Jobs of this Claude Code session (same ``owner`` pid) are shown in full, followed by the
    sessions text of the endpoints they run or wait on (``sessions_text``: our sessions over
    the capacity, foreign use, the server's wait, our queue's ``q<n>``); other sessions' jobs are folded into ``+N other``, because the
    boxes are shared and knowing one is busy matters even when the job isn't yours.

    It must never print a traceback: the database is somebody else's process's file, so a
    too-new schema, a lock or any sqlite failure renders as the empty line.
    """
    now = now or time.time()
    try:
        entries, loads = collect(now)
    except Exception:
        # The rule (7.10c): never print a traceback. The old list named five types —
        # db.SchemaError (a too-new schema), sqlite3.Error (a lock or any sqlite failure),
        # OSError (the directory), OverflowError and ValueError (a corrupt row's values,
        # review of 1.7, finding 9) — and a TypeError over a corrupt value escaped it; the
        # rule is the whole catch now.
        return ""
    if not entries:
        return ""
    if owner is None:
        owner = my_owner()
    mine, others = _split_by_owner(entries, owner)
    parts = [render_entry(e, now) for e in mine]
    # router 14a: a queued job's endpoint shows too, so the line says what it waits behind
    for name in dict.fromkeys(e["endpoint"] for e in mine
                              if e.get("status") in ("running", "queued") and e.get("endpoint")):
        if loads.get(name):
            parts.append(f"{name} {loads[name]}")
    if others:
        parts.append(f"+{others} other")
    return prefix + sep.join(parts)


def render_lines(now: float | None = None, owner: int | None = None,
                 sessions: frozenset[str] | None = None) -> list[str]:
    """The multi-line status line (story 1.11; the one-line render() is unchanged): one
    header per endpoint this session's jobs run on — first-seen order of the entries, which
    collect returns in row order (``_order_key``) — with that endpoint's sessions text when
    the map has one,
    one indented row per job, and a trailing line for other sessions' jobs. Jobs with no
    endpoint go under ``local ?``.

    [] when there is nothing to show, and the same exception set as render never raises
    (it yields the empty line, which the operator's script -n-tests; render_lines yields
    [] so the CLI prints exactly that one empty line)."""
    now = now or time.time()
    try:
        entries, loads = collect(now)
    except Exception:
        # render's promise, unchanged (7.10c): every failure of the read — the five the old
        # list named and the TypeError over a corrupt value that escaped it — yields the
        # empty list, never a traceback.
        return []
    if not entries:
        return []
    if owner is None and sessions is None:
        owner = my_owner()
    mine, others = _split_by_owner(entries, owner, sessions)
    lines: list[str] = []
    for name in dict.fromkeys(e["endpoint"] or "?" for e in mine):
        header = f"local {name}"
        if loads.get(name):
            header += f" · {loads[name]}"
        lines.append(header)
        for e in mine:
            if (e["endpoint"] or "?") == name:
                lines.append(_job_row(e, now))
    if others == 1:
        lines.append("+1 job in another session")
    elif others:
        lines.append(f"+{others} jobs in other sessions")
    return lines
