"""``report``: the one act a session's writes arrive through (Epic 7, story 7.8b, spec
"Settled by the design review", 17).

The hub keeps the ``Job`` as its live record; the harness sees a ``Session``
(``harnesses/session.py``) and every write it made to the ``Job`` directly becomes an event
in a list sent here. ``apply`` CHECKS the whole list first and then applies the events in
order through the ``Job`` methods that own those writes today — ``log_text``,
``log_event``, ``record_tool_call``, ``record_tool_result``, and ``changed`` for a
``state`` event's row rewrite. There is no SQL and no file write in this module: a second
derivation of those is a defect even while it agrees.

The event kinds: ``log`` (one transcript line), ``event`` (one raw SDK message, which the
session sends only when the grant said ``log_events``), ``tool_call`` and ``tool_result``
(the two rows, with the job side's wall-clock time) and ``state`` (the fields the session
assigned since its last send, under the wire names of ``STATE_FIELDS``; ``write`` says
whether the row is rewritten as ``Job.changed()`` does, and the ``false`` path is the
runner's one flush, which 7.9 removes).

An unknown job raises the store's ``KeyError``, an unknown kind or field ``ValueError``:
a caller's bug, never a reply. ``apply`` does not look at the job's status: today's writes
have no such check, and whether a finished job may still be written to is 7.9's question.
Store failures on a row or a tool call are swallowed into the ``[db-error]`` line the
``Job`` methods already write; a failing transcript or event write raises to the caller,
which fails the job as it does today."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..jobs import Job, JobStore

# A ``state`` event's wire name -> the ``Job`` attribute it carries (``harnesses/session.py``
# holds the same ten names as its own attributes; a test in tests/test_session.py pins that
# the two lists agree, in the standing of spec design review 17's last bullet until 7.11
# gives them one owner). ``tasks`` is the runner's view of the SDK's task lifecycle
# (jobs.py, ``Job._tasks``): it holds no column, and the row rewrite ``changed`` performs
# carries the fields that do.
STATE_FIELDS: dict[str, str] = {
    "session_id": "session_id",
    "result": "result",
    "error": "error",
    "num_turns": "num_turns",
    "compactions": "compactions",
    "last_activity": "last_activity",
    "tasks": "_tasks",
    "after_result": "_after_result",
    "result_at": "_result_at",
    "session_over": "_session_over",
}

# kind -> the keys it needs. An event without one of them is a caller bug, refused with the
# whole list unapplied; extra keys are the transport's business (step 2 may add some), not
# this check's.
_REQUIRED: dict[str, tuple[str, ...]] = {
    "log": ("text",),
    "event": ("obj",),
    "tool_call": ("t", "tool", "tool_use_id", "input"),
    "tool_result": ("tool_use_id", "t", "is_error"),
    "state": ("fields", "write"),
}


def _check(i: int, ev: Any) -> None:
    """One event, refused by name: the index and the event's own (short) text ride in the
    error, so the caller's bug points at itself."""
    if not isinstance(ev, dict):
        raise ValueError(f"report event {i} is not a dict: {ev!r:.200}")
    kind = ev.get("kind")
    required = _REQUIRED.get(kind)
    if required is None:
        raise ValueError(f"report event {i} has unknown kind {kind!r}; "
                         f"one of {', '.join(_REQUIRED)}: {ev!r:.200}")
    if missing := [k for k in required if k not in ev]:
        raise ValueError(f"report event {i} of kind {kind!r} lacks {', '.join(missing)}: {ev!r:.200}")
    if kind == "state":
        fields = ev["fields"]
        if not isinstance(fields, dict):
            raise ValueError(f"report event {i}: a state event's fields must be a mapping "
                             f"of names to values: {ev!r:.200}")
        if unknown := sorted(set(fields) - set(STATE_FIELDS)):
            raise ValueError(f"report event {i}: unknown state field(s) {', '.join(unknown)}; "
                             f"one of {', '.join(STATE_FIELDS)}: {ev!r:.200}")
        # the one field whose apply can raise on its value (``dict(value)``): refused here, so
        # no earlier field of the same event is set first (review of 7.8b)
        if "tasks" in fields and not isinstance(fields["tasks"], dict):
            raise ValueError(f"report event {i}: a state event's tasks must be a mapping "
                             f"of task id to description: {ev!r:.200}")
        if not isinstance(ev["write"], bool):
            raise ValueError(f"report event {i}: a state event's write must be a bool, "
                             f"got {ev['write']!r}: {ev!r:.200}")


def apply(job: Job, events: list[dict[str, Any]]) -> None:
    """Check the whole list, then apply the events in order (spec: in process each call is
    applied before it returns, so rows move exactly when they do today). NOTHING is applied
    when one event is refused; an event method's own failure (a failing transcript write)
    stops the list where it stands and propagates, as that write did at the harness."""
    for i, ev in enumerate(events):
        _check(i, ev)
    for ev in events:
        kind = ev["kind"]
        if kind == "log":
            job.log_text(ev["text"])
        elif kind == "event":
            job.log_event(ev["obj"])
        elif kind == "tool_call":
            job.record_tool_call(ev["t"], ev["tool"], ev["tool_use_id"], ev["input"])
        elif kind == "tool_result":
            job.record_tool_result(ev["tool_use_id"], ev["t"], ev["is_error"])
        else:  # "state"
            for name, value in ev["fields"].items():
                # the tasks dict lands as a NEW dict, never the caller's object: the session
                # keeps assigning to its own afterwards
                setattr(job, STATE_FIELDS[name], dict(value) if name == "tasks" else value)
            if ev["write"]:
                job.changed()


def report(store: JobStore, job_id: str, events: list[dict[str, Any]]) -> None:
    """The act's body: the store's own ``KeyError`` (naming the known ids) for a job this
    store does not hold, then ``apply``."""
    apply(store.get(job_id), events)
