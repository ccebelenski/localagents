"""Story 7.8b: the session a harness works on (harnesses/session.py).

A list-collecting ``report`` stands for the hub act: these tests pin what the session SENDS
— state is what was assigned (not what changed), the assigned set clears only after a
returned report, the ``tasks`` dict goes as a copy, the flush is the one send with
``write`` false, and every write is its own one-event report. The receiving end (where
each event lands on the live record) is pinned in tests/test_hub_report.py."""

import pytest

from localagents.harnesses.session import Session
from localagents.hub import report as hub_report


class Sent:
    """The report callable of these tests: keeps the event lists it was called with, and
    hands out the events flat (``.events``) beside the calls themselves (``.calls``) — no
    batching means every call is one event."""

    def __init__(self) -> None:
        self.calls: list = []

    def __call__(self, events) -> None:
        self.calls.append(events)

    @property
    def events(self) -> list:
        return [ev for call in self.calls for ev in call]


def _session(**over):
    """A session whose report collects: returns (session, the collector)."""
    sent = Sent()
    kw = dict(id="j1", task="the brief", run_cwd="/work", log_dir="/state/jobs/j1",
              log_events=False, report=sent)
    kw.update(over)
    return Session(**kw), sent


def test_the_ten_state_names_are_exactly_the_hub_state_fields():
    """Spec design review 17, last bullet, until 7.11 gives the lists one owner: the two
    derivations of the field list are held equal by this test, not by agreeing silently."""
    wire = {a[1:] if a.startswith("_") else a for a in Session.STATE_ATTRS}
    assert wire == set(hub_report.STATE_FIELDS)
    assert len(Session.STATE_ATTRS) == 10


def test_the_constructor_primes_the_jobs_defaults_and_reports_nothing():
    s, sent = _session()
    assert (s.session_id, s.result, s.error, s.num_turns, s.compactions, s.last_activity,
            s._tasks, s._after_result, s._result_at, s._session_over) == \
        (None, None, None, 0, 0, "", {}, False, None, False)
    s.changed()  # the constructor's own defaults do not count as assignments
    assert sent.events == [{"kind": "state", "fields": {}, "write": True}]


def test_an_assignment_of_the_same_value_twice_sends_it_twice():
    """Assigned, not changed: the hub's stall scan writes ``last_activity`` between two
    messages, and the session re-assigning the same text must replace it (the through-the-
    runner construction is in tests/test_harnesses.py)."""
    s, sent = _session()
    s.last_activity = "the same text"
    s.changed()
    s.last_activity = "the same text"
    s.changed()
    assert [e["fields"] for e in sent.events] == [{"last_activity": "the same text"},
                                           {"last_activity": "the same text"}]
    assert all(e["write"] is True for e in sent.events)


def test_changed_after_changed_sends_an_empty_state():
    s, sent = _session()
    s.num_turns = 1
    s.changed()
    s.changed()
    assert [e["fields"] for e in sent.events] == [{"num_turns": 1}, {}]


def test_a_raising_report_leaves_the_assigned_set_as_it_was():
    """The assigned set clears only after ``report`` returned: a failed send loses no
    field, and the next send carries them again."""
    sent: list = []

    def report(events):
        sent.extend(events)
        raise RuntimeError("the transcript write failed")

    s = Session(id="j1", task="t", run_cwd="/w", log_dir="/l", log_events=False, report=report)
    s.num_turns = 2
    with pytest.raises(RuntimeError):
        s.changed()
    assert sent == [{"kind": "state", "fields": {"num_turns": 2}, "write": True}]
    s.last_activity = "reading"
    with pytest.raises(RuntimeError):
        s.changed()
    assert [e["fields"] for e in sent] == [{"num_turns": 2}, {"num_turns": 2, "last_activity": "reading"}]


def test_task_set_and_task_end_send_tasks_as_a_copy_never_our_own():
    s, sent = _session()
    s.task_set("t1", "watch the tests")
    s.changed()
    s.task_set("t2", "build")
    s.task_end("t1")
    s.changed()
    assert [e["fields"] for e in sent.events] == [{"tasks": {"t1": "watch the tests"}},
                                           {"tasks": {"t2": "build"}}]
    sent.events[0]["fields"]["tasks"]["t1"] = "mutated after the send"
    assert s._tasks == {"t2": "build"}  # the sent dict was never the session's own


def test_task_end_of_an_unknown_id_still_sends_tasks():
    s, sent = _session()
    s.task_end("never-started")
    s.changed()
    assert sent.events == [{"kind": "state", "fields": {"tasks": {}}, "write": True}]


def test_flush_sends_once_with_write_false_and_only_when_assigned():
    s, sent = _session()
    s.flush()
    assert sent.events == []  # nothing assigned: nothing sent
    s.result, s.error = "done", None
    s.flush()
    assert sent.events == [{"kind": "state", "fields": {"result": "done", "error": None}, "write": False}]
    s.flush()
    assert len(sent.events) == 1  # the send cleared the set


def test_each_write_is_its_own_one_event_report():
    s, sent = _session()
    s.log_text("[assistant] hi")
    s.record_tool_call(1.0, "Bash", "tu-1", "ls")
    s.record_tool_result("tu-1", 2.0, True)
    assert all(len(call) == 1 for call in sent.calls)  # no batching
    assert sent.events == [
        {"kind": "log", "text": "[assistant] hi"},
        {"kind": "tool_call", "t": 1.0, "tool": "Bash", "tool_use_id": "tu-1", "input": "ls"},
        {"kind": "tool_result", "tool_use_id": "tu-1", "t": 2.0, "is_error": True},
    ]


def test_log_event_is_off_unless_the_grant_says_log_events():
    s, sent = _session()
    s.log_event({"type": "init", "data": {"session_id": "s-1"}})
    assert sent.events == []

    s, sent = _session(log_events=True)
    s.log_event({"type": "SystemMessage", "data": {"x": 1}})
    assert sent.events == [{"kind": "event", "obj": {"type": "SystemMessage", "data": {"x": 1}}}]


def test_log_event_sends_the_plain_data_the_file_write_makes():
    """``Job.log_event`` writes ``json.dumps(obj, default=str)``: what travels is that line
    read back, so a non-JSON leaf arrives as the string the file would have held."""
    class Odd:
        def __str__(self):
            return "odd"

    s, sent = _session(log_events=True)
    s.log_event({"v": Odd()})
    assert sent.events == [{"kind": "event", "obj": {"v": "odd"}}]


def test_from_grant_reads_the_job_entry_and_the_log_dir():
    grant = {"job": {"id": "j9", "task": "the brief", "log_events": True},
             "log_dir": "/state/jobs/j9"}
    s = Session.from_grant(grant, run_cwd="/elsewhere", report=lambda events: None)
    assert (s.id, s.task, s.run_cwd, s.log_dir, s.log_events) == \
        ("j9", "the brief", "/elsewhere", "/state/jobs/j9", True)
