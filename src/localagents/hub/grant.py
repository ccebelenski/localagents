"""The grant: a job's session settings as plain data (Epic 7, story 7.7c, spec design review 1).

Two builders, one on each side of the handover:

``session_settings`` — everything the session runs with that is known at ``submit``: the policy
resolved against the config the job was decided on (harnesses/policy.py, the one resolver), the
session's wall clock, the two Bash timeouts and the metrics probe timeout, and the resume id.
The act stores the result on the live record (``job._session``); nothing else resolves these.

``build`` — that, plus the facts of the resolution the job was *admitted* on (a wake may have
diverted it between record and turn): the endpoint's name, url and ``env`` map, the served model,
the context and its source, the relay URL, the job's log directory, the ``[start]`` line's
sampling label, and the ``job`` entry: the facts of the live record the session and the runner
read and never see the object for — id, task and ``log_events`` (story 7.8b: the harness works
on a ``harnesses/session.py`` ``Session`` built from this grant, not on the ``Job``), and since
story 7.9b the cwd, the run directory, the isolation, the harness and a deep copy of the worktree
(a resume's earlier tree; None when the job has none). ``probe_timeout_s`` stays in
``job._session`` alone: the metrics probes are the hub's (hub/run.py), and the grant does not
carry it. ``wait_turn`` answers it on both granted paths (hub/turn.py).

The grant carries JSON types only and NEVER the endpoint's key (``Endpoint.api_key``: the key is
swapped in by the relay, never handed to the session), and never an ``Endpoint``, ``Resolution``,
``Registry`` or ``Defaults`` object. It returns copies: mutating a grant touches no live record
and no endpoint. ``run_job`` and the harnesses read the grant and nothing of the config."""

from __future__ import annotations

import copy
from typing import Any

from .. import sampling
from ..harnesses import policy


def session_settings(defaults: Any, *, background_tasks: bool | None = None,
                     timeout_s: int | None = None, resume_session: str | None = None,
                     permission_mode: str | None = None, max_turns: int | None = None,
                     allowed_tools: list[str] | None = None,
                     system_prompt_append: str | None = None,
                     mcp_servers: dict[str, Any] | None = None,
                     thinking: bool | None = None, effort: str | None = None,
                     strict_mcp_config: bool | None = None,
                     setting_sources: list[str] | None = None) -> dict[str, Any]:
    """The part of the grant known at ``submit``, resolved against ``defaults`` (the config the
    job is decided on — one config object for the check and the job, the 6.8 review). Every
    caller value: None means the config's, exactly as the keyword settings resolved it inside
    ``run_job`` before this story (``allowed_tools=[]``: the config's; ``setting_sources=[]``:
    the caller's own). ``background_tasks`` is resolved here to the value the job runs with and
    to ``job._background_tasks`` (where run_job set it until 7.7c)."""
    background = defaults.background_tasks if background_tasks is None else background_tasks
    pol = policy.resolve(
        defaults, background=background, permission_mode=permission_mode, max_turns=max_turns,
        allowed_tools=allowed_tools, system_prompt_append=system_prompt_append,
        mcp_servers=mcp_servers, thinking=thinking, effort=effort,
        strict_mcp_config=strict_mcp_config, setting_sources=setting_sources)
    return {
        "policy": policy.to_data(pol),
        "timeout_s": timeout_s or defaults.timeout_s,  # the session's wall clock, resolved
        "bash_timeout_s": defaults.bash_timeout_s,
        "bash_max_timeout_s": defaults.bash_max_timeout_s,
        "probe_timeout_s": defaults.probe_timeout_s,  # the hub's own (hub/run.py's metrics reads): `build` keeps it off the grant
        "resume_session": resume_session,
    }


def build(job: Any, relay_url: str) -> dict[str, Any]:
    """The whole grant for a job ``submit`` admitted: ``job._session`` plus the facts of
    ``job._resolution`` (the resolution it was admitted on — wait_turn sets it to the wake's
    before building, so a diverted job carries the one its session runs on), the ``[start]``
    line's sampling label, the log directory and the relay URL.

    Copies all the way through: the session dict, its policy and the endpoint's env are not the
    live objects. Reads no config and touches no file system (the relay URL arrives as an
    argument)."""
    res = job._resolution
    ep = res.endpoint
    levers = job.levers
    session = copy.deepcopy(job._session)
    # the metrics probes are the hub's (hub/run.py's begin and finish read this key off the
    # live record): the session that receives the grant has no use for it (story 7.9b)
    session.pop("probe_timeout_s")
    return {
        **session,
        "sampling_label": (sampling.describe(levers["sampling"])
                           if levers and levers.get("sampling") else None),
        "log_dir": job.log_dir,
        "relay_url": relay_url,
        "endpoint": ep.name,
        "endpoint_url": ep.url,
        "env": dict(ep.env),
        "served_model": res.served_model,
        "context": res.context,
        "context_source": res.context_source,
        "job": {"id": job.id, "task": job.task, "log_events": job.log_events,
                # story 7.9b (design review 18): what the runner reads off the live record —
                # the cwd the tree is made from, the run directory, the isolation and harness
                # the run follows, and a resume's earlier tree (None when it has none)
                "cwd": job.cwd, "run_cwd": job.run_cwd, "isolation": job.isolation,
                "harness": job.harness, "worktree": copy.deepcopy(job.worktree)},
    }
