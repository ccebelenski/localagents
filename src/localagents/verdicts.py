"""The verdict's front steps, shared by the two ``verdict`` tools (R3).

The router server's ``verdict`` (router/mcp.py, §11) and the main server's ``verdict``
(server.py) record the same fact — the coordinator's accept or reject of a finished job — and
the steps before ``Hub.verdict`` are the same for both: the probe set's version (a fact the
act's set-upgrade notice needs, read from the caller's file), the job's ticket state
(``Hub.job_brief``), and the pointer brief the two branches that resolved it read (design
review 19: the job's directory is the front's to walk, so the front resolves the pointer and
the act reads no file). This module is job-side (tests/test_hub_boundary.py's JOB_SIDE): it
imports nothing on the store's side and reaches the hub only through the hub it is given.
"""

from __future__ import annotations

import os
from typing import Any

from .brief import BriefUnresolved, resolve_brief


async def record_verdict(hub: Any, job_id: str, accepted: bool,
                         dimensions: dict | None = None,
                         correction: dict | None = None) -> dict[str, Any]:
    """The two ``verdict`` tools' shared front: the probe set's version, ``Hub.job_brief``, the
    pointer read for a ticketless job or a correction, and ``Hub.verdict`` — the request the act
    takes, ``{"job_id", "accepted", "dimensions", "correction", "brief", "set_version"}``. The
    hub is the caller's (``boot.local()`` on both servers); an unknown job id answers the
    ``unknown_job`` dict ``job_brief`` gives, before any verdict is asked for."""
    # the probe set is the caller's file: its version rides in the request for the act's
    # set-upgrade notice (7.10d); a malformed manifest only silences that notice, as it did
    # in both tools before the move
    from . import calibrate

    try:
        set_version = calibrate.load_set().version
    except Exception:  # noqa: BLE001 -- a malformed manifest is operator input; answer, never raise
        set_version = None
    jb = await hub.job_brief(job_id)
    if "error" in jb:
        return jb  # unknown_job: the dict the tools answer for one
    # 7.10d: the pointer read is the caller's. job_brief answers whether the job has a ticket,
    # and the read happens when the job has none OR the verdict carries a correction — the two
    # branches that resolved it in apply_verdict before the move — and the text or the refusal
    # rides as data; the act reads no file.
    brief = None
    if not jb["ticketed"] or correction is not None:
        try:
            brief = {"text": resolve_brief(jb["task"] or "", jb["cwd"] or os.getcwd())}
        except BriefUnresolved as e:
            brief = {"error": e.to_dict()}
    return await hub.verdict({"job_id": job_id, "accepted": accepted,
                              "dimensions": dimensions, "correction": correction,
                              "brief": brief, "set_version": set_version})
