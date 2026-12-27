"""The harness a job's session runs in (Epic 6.3): one module per harness, the seam here.

runner.run_job owns everything every harness shares — the worktree, the metrics, the session's
clock, the status, the cancel and the finish — and hands the session itself to the harness:
``await harness.run(session, spec)`` runs it to its end, applying what it does (transcript
lines, turns, tool calls and results, the session id, the result or error) through the
``Session`` the runner built it on (harnesses/session.py, story 7.8b): the harness never sees
the hub's live record, and every write reaches it through the ``report`` act. It raises what
its session raises. ``spec`` carries the job's resolved settings; a harness translates the
ones it has and states the ones it has not (6.8).

Since 7.7c the spec is the job side's typed view of the grant (hub/grant.py, built by
``from_grant``): the config is read once at submit and nothing here reads it — the spec carries
no ``Defaults``, no ``Resolution``, no endpoint object, and no key.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import ModuleType
from typing import Any

from . import policy


@dataclass(frozen=True)
class SessionSpec:
    """A job's session settings as the grant brought them: ``policy`` resolved at submit
    (hub/grant.py over policy.resolve), the rest the facts of the resolution the job was
    admitted on. The harnesses read this and nothing of the config."""

    policy: policy.Policy
    relay_url: str
    served_model: str
    context: int | None
    context_source: str
    endpoint: str
    endpoint_url: str
    env: dict[str, str]
    bash_timeout_s: int
    bash_max_timeout_s: int
    resume_session: str | None = None

    @classmethod
    def from_grant(cls, grant: dict[str, Any]) -> "SessionSpec":
        """The grant (hub/grant.py, the answer of ``wait_turn``) as the typed spec."""
        return cls(
            policy=policy.from_data(grant["policy"]),
            relay_url=grant["relay_url"],
            served_model=grant["served_model"],
            context=grant["context"],
            context_source=grant["context_source"],
            endpoint=grant["endpoint"],
            endpoint_url=grant["endpoint_url"],
            env=grant["env"],
            bash_timeout_s=grant["bash_timeout_s"],
            bash_max_timeout_s=grant["bash_max_timeout_s"],
            resume_session=grant["resume_session"],
        )


def _modules() -> dict[str, ModuleType]:
    # imported here, not at the top: a harness module imports SessionSpec from this package
    from . import claude_code, opencode

    return {claude_code.NAME: claude_code, opencode.NAME: opencode}


DEFAULT = "claude-code"


def names() -> list[str]:
    return sorted(_modules())


def get(name: str) -> ModuleType:
    mods = _modules()
    if name not in mods:
        raise ValueError(f"unknown harness {name!r}; one of {', '.join(sorted(mods))}")
    return mods[name]
