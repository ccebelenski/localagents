"""The session a harness works on (Epic 7, stories 7.8b and 7.9b, spec "Settled by the design
review", 17 and 18).

The hub keeps the ``Job`` as its live record; a harness no longer sees it. A harness gets
this ``Session``, built by ``run_job`` from the grant alone, and every write it used to make
to the ``Job`` becomes an event sent through one act: ``report(events)``, the callable it was
built with (the server hands it ``lambda events: hub.report(job.id, events)``). The attribute
and method names are the ``Job``'s own so a harness body reads the same; the state moves at
the acts, not at the assignment — in process the act is applied before it returns, so a
harness suspends nowhere between an assignment and its ``changed()`` (spec, "Consequences to
check in review").

State is what was *assigned*: every assignment to one of the state names (``STATE_ATTRS`` —
the same the ``Job`` holds, with the same defaults; ``worktree`` and ``run_cwd`` joined with
7.9b) marks that name, and ``changed()`` sends the marked ones under their wire names (the
attribute without its leading underscore) whether or not the value changed, as copies. That
is what an assignment to the ``Job`` does today, and it matters where the hub also writes a
field: the stall scan writes ``last_activity`` on the live record, and a session that assigns
the same text again must replace the stall notice. The names hold no secrets of the store:
this module is standard library only, and the boundary test (``FORBIDDEN``) keeps it that way.

No batching: every call is its own ``report``, so the transcript, the rows and every
in-process reader see what they see today, in order. A failing ``report`` (a transcript
write, or a caller bug the act refuses) raises to the harness, which fails the job as the
direct write did; the assigned set then stands, so the next send carries what the failed one
could not deliver. The runner's own calls are the exceptions to one event: ``end`` is the
ending's call with its list of two (7.9b), and ``log_safe`` is the never-raising line the
ending writes through once the session is over."""

from __future__ import annotations

import copy
import json
import sys
from typing import Any, Callable


class Session:
    """A harness's record of its session: the grant's job facts, the run and log
    directories, the state fields, and the writes as one-event ``report`` calls."""

    # The state fields as the live record holds them (jobs.py, class Job). The wire names
    # are these with the leading underscore dropped; a test in tests/test_session.py pins
    # that they are exactly ``hub.report.STATE_FIELDS``' keys (the spec's standing
    # arrangement until 7.11 gives the two lists one owner). run_cwd and worktree arrived
    # with 7.9b (design review 18): the runner sends them once the tree is made, and its
    # cancel path assigns them without a changed() — the ending's ``end`` carries them.
    STATE_ATTRS: tuple[str, ...] = ("session_id", "result", "error", "num_turns",
                                    "compactions", "last_activity", "_tasks",
                                    "_after_result", "_result_at", "_session_over",
                                    "worktree", "run_cwd")

    def __init__(self, *, id: str, task: str, run_cwd: str, log_dir: str, log_events: bool,
                 report: Callable[[list[dict[str, Any]]], None],
                 worktree: dict[str, Any] | None = None) -> None:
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
        # the tree: the grant's job entry carries a resume's earlier one (7.9b); the runner
        # replaces it when it makes the tree, and the ending sends what it became
        o(self, "worktree", worktree)

    @classmethod
    def from_grant(cls, grant: dict[str, Any], *,
                   report: Callable[[list[dict[str, Any]]], None]) -> "Session":
        """The session as the grant brought it (hub/grant.py): the ``job`` entry's facts
        (7.9b: run_cwd and the earlier worktree among them) and the log directory."""
        j = grant["job"]
        return cls(id=j["id"], task=j["task"], log_dir=grant["log_dir"],
                   log_events=j["log_events"], run_cwd=j["run_cwd"],
                   worktree=j.get("worktree"), report=report)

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

    def clock(self, timeout_s: float) -> None:
        """The session armed with its timeout (7.9b, design review 9 and 18): one ``clock``
        event carrying the duration; the hub computes the deadline on its own clock when it
        arrives — the two lines the runner set on the live record itself before the move."""
        self._report([{"kind": "clock", "timeout_s": timeout_s}])

    def end(self, status: str, finished_at: float) -> None:
        """The session's ending, one ``report`` with a list of two (spec design review 18):
        a ``state`` event of whatever is still assigned with ``write`` false (OpenCode's
        result and error land after its last row write — this carries them to the live
        record in memory, where the ending and the cancel wording read them), then ``ended``
        with the runner's status, this session's error and the finish time — memory only,
        the row turns terminal at ``close``. It replaces 7.8b's flush; the state event rides
        even when nothing was assigned, so the ending's call is always this one shape."""
        self._report([{"kind": "state", "fields": self._state_fields(), "write": False},
                      {"kind": "ended", "status": status, "error": self.error,
                       "finished_at": finished_at}])
        self._assigned.clear()

    def _state_fields(self) -> dict[str, Any]:
        """The assigned fields under their wire names, each as a copy where the value is a
        mutable container: the tasks dict shallow (its values are strings), the worktree
        deep (7.9b) — the caller keeps assigning to its own afterwards."""
        fields: dict[str, Any] = {}
        for attr in self._assigned:
            value = getattr(self, attr)
            wire = attr[1:] if attr.startswith("_") else attr
            if attr == "_tasks":
                value = dict(value)  # a copy, never ours
            elif attr == "worktree" and value is not None:
                value = copy.deepcopy(value)
            fields[wire] = value
        return fields

    def _send_state(self, *, write: bool) -> None:
        self._report([{"kind": "state", "fields": self._state_fields(), "write": write}])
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

    def log_safe(self, text: str) -> None:
        """A transcript line that must not raise (spec design review 18): the job side's
        copy of ``Job._log_safe``'s rule (jobs.py, the one wording — this is that rule read
        from the session's side), for the lines the runner writes after the session, where a
        failed write must end in stderr and never strand the ending — and a stderr that
        cannot take the line either (a closed pipe, 7.9c) is swallowed too, the same last
        carrier rule."""
        try:
            self.log_text(text)
        except Exception as e:  # noqa: BLE001
            try:
                print(f"localagents: job {self.id}: {text} (transcript write failed: {e})",
                      file=sys.stderr)
            except Exception:  # noqa: BLE001
                pass  # a dead stderr: the line has nowhere left to go, and never a raise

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
