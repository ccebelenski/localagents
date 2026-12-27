"""The session a harness works on (Epic 7, story 7.8b, spec "Settled by the design review", 17).

The hub keeps the ``Job`` as its live record; a harness no longer sees it. A harness gets
this ``Session``, built by ``run_job`` from the grant and the run directory, and every write
it used to make to the ``Job`` becomes an event sent through one act: ``report(events)``, the
callable it was built with (the server hands it ``lambda events: hub.report(job.id,
events)``). The attribute and method names are the ``Job``'s own so a harness body reads the
same; the state moves at the acts, not at the assignment — in process the act is applied
before it returns, so a harness suspends nowhere between an assignment and its ``changed()``
(spec, "Consequences to check in review").

State is what was *assigned*: every assignment to one of the ten names
(``STATE_ATTRS`` — the same ten the ``Job`` holds, with the same defaults) marks that name,
and ``changed()`` sends the marked ones under their wire names (the attribute without its
leading underscore) whether or not the value changed, as copies. That is what an assignment
to the ``Job`` does today, and it matters where the hub also writes a field: the stall scan
writes ``last_activity`` on the live record, and a session that assigns the same text again
must replace the stall notice. The names hold no secrets of the store: this module is
standard library only, and the boundary test (``FORBIDDEN``) keeps it that way.

No batching: every call is its own ``report`` with one event, so the transcript, the rows
and every in-process reader see what they see today, in order. A failing ``report`` (a
transcript write, or a caller bug the act refuses) raises to the harness, which fails the
job as the direct write did; the assigned set then stands, so the next send carries what the
failed one could not deliver."""

from __future__ import annotations

import json
from typing import Any, Callable


class Session:
    """A harness's record of its session: the grant's job facts, the run and log
    directories, the ten state fields, and the writes as one-event ``report`` calls."""

    # The ten state fields as the live record holds them (jobs.py, class Job). The wire
    # names are these with the leading underscore dropped; a test in
    # tests/test_session.py pins that they are exactly ``hub.report.STATE_FIELDS``' keys
    # (the spec's standing arrangement until 7.11 gives the two lists one owner).
    STATE_ATTRS: tuple[str, ...] = ("session_id", "result", "error", "num_turns",
                                    "compactions", "last_activity", "_tasks",
                                    "_after_result", "_result_at", "_session_over")

    def __init__(self, *, id: str, task: str, run_cwd: str, log_dir: str, log_events: bool,
                 report: Callable[[list[dict[str, Any]]], None]) -> None:
        o = object.__setattr__  # the constructor's own values are not assignments it reports
        o(self, "id", id)
        o(self, "task", task)
        o(self, "run_cwd", run_cwd)
        o(self, "log_dir", log_dir)
        o(self, "log_events", log_events)
        o(self, "_report", report)
        o(self, "_assigned", set())
        # Job's defaults, each one (jobs.py:177-290): a session that assigns nothing sends
        # an empty state, and the live record keeps what it holds.
        o(self, "session_id", None)
        o(self, "result", None)
        o(self, "error", None)
        o(self, "num_turns", 0)
        o(self, "compactions", 0)
        o(self, "last_activity", "")
        o(self, "_tasks", {})
        o(self, "_after_result", False)
        o(self, "_result_at", None)
        o(self, "_session_over", False)

    @classmethod
    def from_grant(cls, grant: dict[str, Any], *, run_cwd: str,
                   report: Callable[[list[dict[str, Any]]], None]) -> "Session":
        """The session as the grant brought it (hub/grant.py): the ``job`` entry's three
        facts and the log directory. ``run_cwd`` is the runner's own fact — the worktree
        step may have moved the run directory since the grant was built — so it arrives by
        argument, not from the grant."""
        j = grant["job"]
        return cls(id=j["id"], task=j["task"], log_dir=grant["log_dir"],
                   log_events=j["log_events"], run_cwd=run_cwd, report=report)

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name in self.STATE_ATTRS:
            # assigned, not "changed": assigning the same value again still sends it
            self._assigned.add(name)

    # ----- the state, as events ----------------------------------------------------------

    def changed(self) -> None:
        """The session's visible state moved: send the assigned fields with ``write`` true,
        empty when nothing was assigned — the hub then rewrites the whole row as
        ``Job.changed()`` does. The assigned set clears only once ``report`` returned."""
        self._send_state(write=True)

    def flush(self) -> None:
        """Send what is still assigned with ``write`` false — the one flush without a row
        write (spec design review 17): the runner's ending reads the session's result and
        error off the live record, as it does today, without moving the row out of order.
        The only user is ``run_job``'s ``finally`` after its harness returns or raises, and
        7.9 removes it. Nothing assigned, nothing sent."""
        if self._assigned:
            self._send_state(write=False)

    def _send_state(self, *, write: bool) -> None:
        fields: dict[str, Any] = {}
        for attr in self._assigned:
            value = getattr(self, attr)
            wire = attr[1:] if attr.startswith("_") else attr
            fields[wire] = dict(value) if attr == "_tasks" else value  # a copy, never ours
        self._report([{"kind": "state", "fields": fields, "write": write}])
        self._assigned.clear()

    def task_set(self, tid: str, description: str) -> None:
        """Add or re-describe one background task (the runner's view of the SDK's task
        lifecycle, ``Job._tasks``). The harness changed that dict in place on the ``Job``;
        an in-place change cannot be seen by the assignment-tracking ``__setattr__``, so
        the act is here and marks ``_tasks`` assigned. Reads of ``_tasks`` stay reads."""
        self._tasks[tid] = description
        self._assigned.add("_tasks")

    def task_end(self, tid: str) -> None:
        """A task reached a terminal status: remove it (unknown ids pass, as the ``pop``
        they replace did) and mark ``_tasks`` assigned."""
        self._tasks.pop(tid, None)
        self._assigned.add("_tasks")

    # ----- the writes, one event each ------------------------------------------------------

    def log_text(self, text: str) -> None:
        self._report([{"kind": "log", "text": text}])

    def log_event(self, obj: Any) -> None:
        """One raw SDK message. Off unless the grant said ``log_events`` — the rule
        ``Job.log_event`` applies to its own file (it carried every tool result and was 98%
        of one 6 GB state directory), kept here so the events are not even sent when the
        file would not take them. Sent as plain data the way the file write makes it:
        ``json`` with ``default=str``, round-tripped — the event holds what the line
        would."""
        if not self.log_events:
            return
        self._report([{"kind": "event", "obj": json.loads(json.dumps(obj, default=str))}])

    def record_tool_call(self, t: float, tool: str, tool_use_id: str,
                         input_text: str | None) -> None:
        self._report([{"kind": "tool_call", "t": t, "tool": tool,
                       "tool_use_id": tool_use_id, "input": input_text}])

    def record_tool_result(self, tool_use_id: str, t: float, is_error: bool | None) -> None:
        self._report([{"kind": "tool_result", "tool_use_id": tool_use_id, "t": t,
                       "is_error": is_error}])
