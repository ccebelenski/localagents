"""The client a localagents server serves: the coordinator that calls its tools (Epic 6.1).

Two clients, Claude Code and OpenCode. Each has its own module holding the sentences that are
true of it alone; the text both share lives here with a named slot for each client sentence.
Which client: declared by ``serve --client``; else, on stdio (one client per process), the name
the client gives in its ``initialize`` request (``clientInfo.name``: Claude Code sends
``claude-code``, OpenCode ``opencode`` — captured 2026-11-17, Claude Code 2.1.239, opencode
2.3.1); else Claude Code, every registration made before 6.1. OpenCode does not mark the
environment of the MCP servers it starts (6.1's end-to-end run), so the environment says nothing.

Nothing here is about the harness a job runs in (harnesses/): which harness runs a job is
``run_agent(harness=)``'s, whichever client started it, so the sentences about it are shared.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .. import sampling
from . import claude_code, opencode

CLIENTS = {claude_code.NAME: claude_code, opencode.NAME: opencode}
DEFAULT = claude_code.NAME

# The server's instructions. Slots: `wait` (how the client lives with a call that blocks until
# the job ends, and how it runs several), `wait_more` (the rest of it, after the shared
# model_unavailable lines), `reviewer` (what the local models are compared with).
INSTRUCTIONS = """\
Delegate work to agents on LOCAL models (llama.cpp / vLLM) on the user's hardware. A `run_agent`
job is a headless agent session (Claude Code, or OpenCode with harness=) on a local model.

Workflow:
  1. `list_models` first: live endpoints and what they serve; `list_models(brief=True)` is the
     short form, cheap to repeat. Nothing is vetted; you judge suitability.
     Prefer instruct/coder ids with `context` >= 128k (`context_warning` = too small). Say which
     served model you use; ask the user about an unfamiliar or chat-looking id.
  2. `run_agent(task, model=<served id>, wait_s=<the job's timeout_s, default 1800>)` blocks until
     the job ends and returns the record. {wait}
     `run_agent` refuses a named model that was not in a listing from the last 15 minutes with
     `look_first`: repeat `list_models(brief=True)` and choose from what it shows.
     `model_unavailable`: tell the user what is up, ask them to start a model, retry when told.
     `endpoint=` picks between live endpoints.
{wait_more}\
  3. `cancel_job` stops a job; `list_jobs` / `job_status` / `job_log` follow one.
  4. Review the work (`diff_files`: a worktree job's changes, null without one; `files_touched`
     misses shell writes): local models are less reliable than {reviewer}; treat output as a draft.
     After reviewing a job, record `verdict(job_id, accepted)`.
`local_complete`: cheap one-shot generation, no tools (summaries, drafts, classification).
"""

# Claude Code cuts each MCP tool description, and the server instructions, at this many
# characters when they load up front (its default since 2.1.296, up from 2,048; tool search loads
# a description with 16,384; CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH overrides both). An
# argument's own description in the input schema is not cut (checked on 2.1.330: a 6,000-character
# one arrived whole either way), so run_agent's argument text lives there (RUN_AGENT_ARGS).
DESCRIPTION_CAP = 4096

# run_agent's description: what the tool is and how to brief it. It was the raw docstring
# before 6.1, with an `Args:` block after these lines; that block is RUN_AGENT_ARGS now.
RUN_AGENT = """Delegate a task to an agent on a local model and (with `wait_s`) wait for the result.

    A headless agent session in the working tree (project CLAUDE.md): brief it like a
    junior engineer (what, where, how to verify).
    """

# Each run_agent argument's description, written into the tool's input schema by apply().
# Slots: `infer` (what local models are compared with) and `wait_s` (the client's half of the
# wait_s argument). Epic 6.7 tightened four of these, and `effort`/`sampling` three more, to fit
# a 2,048-character description; out of the description there is no cap, so the 6.7 wording of
# `model` and `endpoint` is back to the original and the others are as they were before.
# tests/test_clients.py holds each against the 6.1 snapshot's `Args:` block.
RUN_AGENT_ARGS = {
    "task": "The brief; be explicit, local models infer less than {infer}.",
    "model": "Served id, glob or fuzzy name from a `list_models` listing of the last 15 minutes "
             "(use `list_models(brief=True)` to repeat it cheaply), or a router entry's name to "
             "route (the record names the real endpoint and model, plus `routed_by`). A named model "
             "outside that listing is refused with `look_first`.",
    "endpoint": "Force an endpoint (no `model`: whatever it serves). A router entry routes alone: "
                "a real `model` or `endpoint` beside it is bad_argument.",
    "cwd": "Working directory (default: the server's).",
    "isolation": "none | worktree (git worktree on local-agent/<job id>, kept only if changed).",
    "wait_s": "If > 0, block (through the queue: `queued #n, ~m min`) for the final record, else "
              "return the job id. Counts from admission, like timeout_s. Pass the job's timeout "
              "(shorter: `running` while the session works); {wait_s}",
    "permission_mode": "acceptEdits (default) | bypassPermissions | default | plan.",
    "max_turns": "Turn cap.",
    "allowed_tools": "Override auto-approved tools.",
    "system_prompt_append": "Appended to the system prompt.",
    "resume_job": "Continue a job's session with `task` on its model, endpoint, cwd and isolation "
                  "unless a real `model` is given. Refused while it runs.",
    "timeout_s": "Session wall-clock cap, from admission.",
    "priority": "urgent | normal | background.",
    "admit": "queue | now (would_queue, no job, no wait) | force (skip the wait).",
    "tolerance": "Routed: acceptable shortfall distance from the best row.",
    "avoid_job": "A job id (routed or named); routing never picks its model, naming it too is "
                 "bad_argument.",
    "background_tasks": "false: foreground only, the job ends at its result; true (config default) "
                        "allows background commands; a resume keeps its job's.",
    "harness": "claude-code (config default) | opencode; a resume keeps its job's.",
    # the values and keys from their one owner, sampling.py (the 4dd1df5 review)
    "effort": f"Reasoning effort: {sampling.efforts_text()} (unset: the model's default); a resume "
              "keeps its job's.",
    "sampling": "Sampler settings, laid over the defaults set_sampling gave the model on its "
                f"endpoint (list_models shows them): any of {sampling.keys_text()}. A key set to "
                "null drops its default for this job; a resume keeps its job's.",
}


# Returned inside tool results too: server instructions are far back in the prompt by the time a
# model is chosen, and the served list is whatever the user left running, vetted by nobody.
# (Moved here from server.py in story 7.7a: the hub's refusals carry it, and this is the one
# text module both sides may import; server.GUIDANCE stays as an imported name of the same text.)
GUIDANCE = (
    "Served models are whatever is running, not a curated list. Verify and validate unknown or "
    "novel models before delegating to them, and confirm with the user that using one is appropriate. "
    "Prefer instruct/coder ids with context >= 128k; a context_warning means the window is too small "
    "for an agent session. Say which served model you are using."
)


def from_client_info(params: Mapping[str, Any] | None) -> str | None:
    """The client an ``initialize`` request's ``clientInfo.name`` names, or None for a name that is
    not one of ours (or no clientInfo at all)."""
    info = (params or {}).get("clientInfo") or {}
    name = info.get("name") if isinstance(info, Mapping) else None
    return name if name in CLIENTS else None


# OpenCode's key for the calling session on a tool call's ``_meta`` (its MCP docs, "Context":
# "an opaque correlation value", absent for calls without session context)
OPENCODE_SESSION_META = "ai.opencode/sessionID"


def owner_session(ctx: Any) -> str | None:
    """The calling client's own session id from the tool call's ``_meta`` (Epic 6.4), or None:
    no context, no meta, or a client that sends none (Claude Code). Never raises: the job is
    recorded either way."""
    try:
        meta = ctx.request_context.meta if ctx is not None else None
    except Exception:  # noqa: BLE001 -- no request context
        return None
    if meta is None:
        return None
    value = meta.get(OPENCODE_SESSION_META) if isinstance(meta, Mapping) else getattr(meta, "model_extra", {}).get(
        OPENCODE_SESSION_META) if getattr(meta, "model_extra", None) else None
    return value if isinstance(value, str) and value else None


def instructions(client: str) -> str:
    c = CLIENTS[client]
    return INSTRUCTIONS.format(wait=c.WAIT, wait_more=c.WAIT_MORE, reviewer=c.REVIEWER)


def run_agent_description(client: str) -> str:
    return RUN_AGENT


def run_agent_args(client: str) -> dict[str, str]:
    c = CLIENTS[client]
    return {name: text.format(infer=c.REVIEWER, wait_s=c.WAIT_S)
            for name, text in RUN_AGENT_ARGS.items()}


def apply(mcp: Any, client: str) -> None:
    """Give a server the client's text: the instructions sent at initialize, run_agent's
    description and each of its arguments' descriptions in the input schema. Called at import
    for the default client and again before the server runs (initialize reads the instructions
    then). An argument the schema does not have, or one left undescribed, is a KeyError here:
    the text and the signature never drift apart in silence."""
    mcp._lowlevel_server.instructions = instructions(client)
    tool = mcp._tool_manager.get_tool("run_agent")
    tool.description = run_agent_description(client)
    properties = tool.parameters["properties"]
    args = run_agent_args(client)
    if set(args) != set(properties):
        raise KeyError(f"run_agent arguments without text: {sorted(set(properties) - set(args))}; "
                       f"text without an argument: {sorted(set(args) - set(properties))}")
    for name, text in args.items():
        properties[name]["description"] = text


def adapt_at_handshake(mcp: Any, on_client: Any) -> None:
    """Answer each ``initialize`` with the text of the client it names (stdio only: one client per
    process, and the tool descriptions are the process's). The SDK builds the result in
    ``ServerRunner._handle_initialize`` from options fixed before the handshake, so the hook sets
    the tools' text, then overwrites the result's instructions. ``on_client(client, info)`` is
    told what was chosen. A test pins the SDK method this wraps."""
    from mcp.server.runner import ServerRunner

    original = ServerRunner._handle_initialize

    def handle(self: Any, params: Mapping[str, Any] | None) -> Any:
        client = from_client_info(params) or DEFAULT
        apply(mcp, client)
        result = original(self, params)
        result.instructions = instructions(client)
        on_client(client, (params or {}).get("clientInfo"))
        return result

    ServerRunner._handle_initialize = handle
