"""A job's session policy, read once (Epic 6.8, resolved at submit since 7.7c): the run_agent
arguments against the config's defaults, in one place, for every harness to translate in its own
module and for the grant to carry as data (hub/grant.py).

The values are in the vocabulary the arguments and models.yaml have always used — Claude Code's
(``permission_mode``: default | acceptEdits | bypassPermissions | plan; tool names ``Read``,
``Bash``, ``mcp__<server>[__<tool>]``; setting sources user | project | local): Claude Code takes
them as they are (harnesses/claude_code.py), OpenCode translates each one and refuses what has no
equivalent (harnesses/opencode_policy.py). The resolution is the one Claude Code's options always
used: the caller's value, else the config's (``allowed_tools``: an empty list is the config's too;
``setting_sources``: an empty list is the caller's own — a calibration job's "none").

``submit`` is the only caller of ``resolve`` (hub/submit.py: once for the job, and once more for
the OpenCode refusal's from-config set); ``to_data``/``from_data`` are the one form the policy
travels in across the boundary, so no second derivation of these values exists anywhere else.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Policy:
    permission_mode: str
    allowed_tools: tuple[str, ...]
    disallowed_tools: tuple[str, ...]
    max_turns: int
    config_append: str  # the config's system_prompt_append ("" when none)
    caller_append: str  # the call's ("" when none)
    setting_sources: tuple[str, ...]
    background: bool
    thinking: bool | None
    effort: str | None
    mcp_servers: dict[str, Any]
    strict_mcp_config: bool | None


def resolve(defaults: Any, *, background: bool, permission_mode: str | None = None,
            max_turns: int | None = None, allowed_tools: list[str] | None = None,
            system_prompt_append: str | None = None, mcp_servers: dict[str, Any] | None = None,
            thinking: bool | None = None, effort: str | None = None,
            strict_mcp_config: bool | None = None,
            setting_sources: list[str] | None = None) -> Policy:
    """The job's policy: the caller's values (None: the config's) laid over ``defaults``
    (the config's Defaults object — this module reads the config through that one argument and
    imports nothing of it: the resolution runs in ``submit``, hub/grant.py's one resolver).
    ``background`` arrives resolved (the caller's value or the config's; run_job resolved it
    until 7.7c, and submit does now)."""
    return Policy(
        permission_mode=permission_mode or defaults.permission_mode,
        allowed_tools=tuple(allowed_tools or defaults.allowed_tools),
        disallowed_tools=tuple(defaults.disallowed_tools),
        max_turns=max_turns or defaults.max_turns,
        config_append=defaults.system_prompt_append or "",
        caller_append=system_prompt_append or "",
        setting_sources=tuple(defaults.setting_sources if setting_sources is None else setting_sources),
        background=background,
        thinking=thinking,
        effort=effort,
        mcp_servers=dict(mcp_servers or {}),
        strict_mcp_config=strict_mcp_config,
    )


def to_data(pol: Policy) -> dict[str, Any]:
    """The policy as plain JSON data (the grant's ``policy`` key): tuples to lists, a copy of
    ``mcp_servers``; the caller levers' None stays None (the SDK field's "unset", 6.8)."""
    return {
        "permission_mode": pol.permission_mode,
        "allowed_tools": list(pol.allowed_tools),
        "disallowed_tools": list(pol.disallowed_tools),
        "max_turns": pol.max_turns,
        "config_append": pol.config_append,
        "caller_append": pol.caller_append,
        "setting_sources": list(pol.setting_sources),
        "background": pol.background,
        "thinking": pol.thinking,
        "effort": pol.effort,
        "mcp_servers": dict(pol.mcp_servers),
        "strict_mcp_config": pol.strict_mcp_config,
    }


def from_data(d: dict[str, Any]) -> Policy:
    """``to_data`` inverted: the grant's dict back to the typed policy the harnesses translate
    (SessionSpec.from_grant). Keys are to_data's, so a grant built by a matching hub reads whole."""
    return Policy(
        permission_mode=d["permission_mode"],
        allowed_tools=tuple(d["allowed_tools"]),
        disallowed_tools=tuple(d["disallowed_tools"]),
        max_turns=d["max_turns"],
        config_append=d["config_append"],
        caller_append=d["caller_append"],
        setting_sources=tuple(d["setting_sources"]),
        background=d["background"],
        thinking=d["thinking"],
        effort=d["effort"],
        mcp_servers=dict(d["mcp_servers"]),
        strict_mcp_config=d["strict_mcp_config"],
    )
