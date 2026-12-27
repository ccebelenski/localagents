"""The line shapes a session writes and a reader shows (moved here from derive.py by story 7.8a,
their docstrings and comments with them).

Pure strings: the standard library and this package's vocabulary, no database and no store, so
both sides of the hub boundary may use them — the harnesses and the runner write these lines
(``last_activity``, the held-open line, the timeout error's naming), and derive re-exports every
name here for the hub-side readers, so ``derive.activity_line`` and the others are the same
objects they always were."""

from __future__ import annotations

from . import tools as harness_tools

# what a reader is SHOWN of a Bash command (last_activity, last_tool and the progress lines,
# job_log's tool list, the monitor's tool_call_log): today's form, kept when the store grew
TOOL_DISPLAY_CHARS = 120


def display_input(tool: str | None, text: str | None, harness: str | None = None) -> str | None:
    """A stored input as a reader is shown it: a shell command's first TOOL_DISPLAY_CHARS,
    any other tool's input as stored (its path, or its JSON already cut at TOOL_INPUT_CHARS).
    ``harness`` names the vocabulary the tool name is read in (None: Claude Code's)."""
    shell = harness_tools.vocabulary(harness).kind(tool) == "shell"
    return text[:TOOL_DISPLAY_CHARS] if shell and text is not None else text


def activity_line(tool: str, text: str | None, harness: str | None = None) -> str:
    """``"<tool>: <shown input>"``, or just the tool when there is no input: the one shape of
    last_tool and of the runner's last_activity, so job_status's two fields read alike."""
    shown = display_input(tool, text, harness)
    return f"{tool}: {shown}" if shown is not None else tool


# A session whose result has arrived while background tasks it started are still alive (the
# 2026-11-15 incident): the harness waits for them and takes another turn, so the job is not
# over. The most tasks a line names by description (the rest are counted), each description's
# shown cut, and the prefix every held-open line starts with (held_open reads it back).
TASKS_NAMED = 3
TASK_DESCRIPTION_CHARS = 80
HELD_OPEN_PREFIX = "result reported; "


def background_tasks_named(descriptions: list[str]) -> str:
    """``"1 background task: <d>"``, ``"2 background tasks: <a>; <b>"``, past TASKS_NAMED
    ``"...; <c> and 2 more"``: the naming the held-open activity line and the runner's
    timeout error share. Each description is one line, cut to TASK_DESCRIPTION_CHARS."""
    n = len(descriptions)
    shown = "; ".join(" ".join(d.split())[:TASK_DESCRIPTION_CHARS] or "(no description)"
                      for d in descriptions[:TASKS_NAMED])
    more = f" and {n - TASKS_NAMED} more" if n > TASKS_NAMED else ""
    return f"{n} background task{'s' if n != 1 else ''}: {shown}{more}"


def held_open_line(descriptions: list[str]) -> str:
    """The runner's last_activity while a reported result waits on background tasks: one line
    a coordinator reads in job_status, the progress line and the status line. With none left
    (the last one ended; the harness takes its turn with the outcome next) it says that."""
    if descriptions:
        return f"{HELD_OPEN_PREFIX}waiting on {background_tasks_named(descriptions)}"
    return f"{HELD_OPEN_PREFIX}its background tasks ended"


def held_open(last_activity: str | None) -> bool:
    """The activity text is a held_open_line: the progress lines show it in place of the last
    tool (the last tool is what started the task, not what the job is doing)."""
    return bool(last_activity) and last_activity.startswith(HELD_OPEN_PREFIX)
