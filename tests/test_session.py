"""Stories 7.8b and 7.9b: the session a harness works on (harnesses/session.py).

A list-collecting ``report`` stands for the hub act: these tests pin what the session SENDS
— state is what was assigned (not what changed), the assigned set clears only after a
returned report, the ``tasks`` dict and the worktree go as copies, the runner's calls are
``clock`` and the ending's ``end`` (one report, the two events of design review 18), and
every harness write is its own one-event report. The receiving end (where each event lands
on the live record) is pinned in tests/test_hub_report.py."""

import sys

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


def test_the_state_names_are_exactly_the_hub_state_fields():
    """Spec design review 17, last bullet, until 7.11 gives the lists one owner: the two
    derivations of the field list are held equal by this test, not by agreeing silently.
    (7.9b grew it: worktree and run_cwd.)"""
    wire = {a[1:] if a.startswith("_") else a for a in Session.STATE_ATTRS}
    assert wire == set(hub_report.STATE_FIELDS)
    assert len(Session.STATE_ATTRS) == 12


def test_the_constructor_primes_the_jobs_defaults_and_reports_nothing():
    s, sent = _session()
    assert (s.session_id, s.result, s.error, s.num_turns, s.compactions, s.last_activity,
            s._tasks, s._after_result, s._result_at, s._session_over, s.worktree) == \
        (None, None, None, 0, 0, "", {}, False, None, False, None)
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


# --- the runner's calls (story 7.9b, spec design review 18) --------------------------------------


def test_clock_sends_one_clock_event_with_the_duration():
    s, sent = _session()
    s.clock(120)
    assert sent.calls == [[{"kind": "clock", "timeout_s": 120}]]


def test_end_is_one_report_with_the_assigned_state_then_ended():
    """The ending's call, the list of two: what the harness assigned without a changed()
    (OpenCode's finish, above all) lands in memory, and the runner's decision rides in the
    same call — where the flush was 7.8b's half of it, ``end`` is the whole."""
    s, sent = _session()
    s.result, s.error = "done", None
    s.end("succeeded", 42.0)
    assert sent.calls == [[
        {"kind": "state", "fields": {"result": "done", "error": None}, "write": False},
        {"kind": "ended", "status": "succeeded", "error": None, "finished_at": 42.0},
    ]]
    s.result = "again"
    s.end("succeeded", 43.0)  # an assignment after the ending is marked again, as always
    assert len(sent.calls) == 2 and sent.calls[1][0]["fields"] == {"result": "again"}
    s.changed()  # and a good ``end`` cleared the set, as a good ``changed()`` does
    assert sent.calls[2][0]["fields"] == {}


def test_end_sends_ended_even_with_nothing_assigned_and_reads_its_own_error():
    """The cancel path assigns nothing new but the error: ``ended`` carries the session's
    own, and a session that assigned nothing still ends with the same one call."""
    s, sent = _session()
    s.end("cancelled", 7.5)
    assert sent.calls == [[{"kind": "state", "fields": {}, "write": False},
                           {"kind": "ended", "status": "cancelled", "error": None,
                            "finished_at": 7.5}]]
    s, sent = _session()
    s.error = "exceeded timeout of 5s"
    s.end("timeout", 9.0)
    assert sent.calls[0][1]["error"] == "exceeded timeout of 5s"


def test_end_leaves_the_assigned_set_as_it_was_when_the_report_raises():
    """The changed() rule (7.8b) around the new call: a failed ending send loses nothing —
    the guard around it is the runner's, whose line is ``log_safe``'s."""
    sent: list = []

    def report(events):
        sent.extend(events)
        raise RuntimeError("the act refused")

    s = Session(id="j1", task="t", run_cwd="/w", log_dir="/l", log_events=False, report=report)
    s.result = "kept"
    try:
        s.end("succeeded", 1.0)
    except RuntimeError:
        pass
    assert sent == [{"kind": "state", "fields": {"result": "kept"}, "write": False},
                    {"kind": "ended", "status": "succeeded", "error": None, "finished_at": 1.0}]
    assert "result" in s._assigned  # stands, as it does for a failed changed()


def test_a_worktree_assignment_sends_a_deep_copy():
    """7.9b: the runner assigns ``worktree`` (the tree dict it keeps mutating through the
    finish); the event must carry a copy of the whole shape, never the live dict."""
    s, sent = _session()
    wt = {"repo": "/r", "root": "/wt", "branch": "b", "base": "abc", "files": ["a.py"]}
    s.worktree = wt
    s.changed()
    sent.events[0]["fields"]["worktree"]["files"].append("b.py")
    assert wt["files"] == ["a.py"]  # the sent dict was a deep copy
    assert s.worktree is wt  # the session's own attribute is the tree, unread copies aside


def test_run_cwd_assignment_is_tracked_like_the_other_state():
    """7.9b: the worktree step moves the run directory; the assignment marks it, so the
    ending (or a changed()) carries it — the cancel path needs no changed() of its own."""
    s, sent = _session()
    s.run_cwd = "/wt/sub"
    s.changed()
    assert sent.events == [{"kind": "state", "write": True, "fields": {"run_cwd": "/wt/sub"}}]


def test_log_safe_never_raises_and_prints_the_job_safe_line(capsys):
    """The runner's ending lines ride this (design review 18): a failing write falls back to
    stderr with ``Job._log_safe``'s wording and the session's id; a good one is a log event."""
    s, sent = _session()
    s.log_safe("[cancel] through the file")
    assert sent.events == [{"kind": "log", "text": "[cancel] through the file"}]

    def dying(events):
        raise OSError("ENOSPC")

    s = Session(id="j2", task="t", run_cwd="/w", log_dir="/l", log_events=False, report=dying)
    s.log_safe("[cancel] only stderr can hold it")  # never raises
    err = capsys.readouterr().err
    assert "localagents: job j2: [cancel] only stderr can hold it (transcript write failed: ENOSPC)" in err


def test_log_safe_survives_a_stderr_that_cannot_take_the_line(monkeypatch):
    """7.9c: the same guard as ``Job._log_safe`` — this is that rule's session-side copy, and
    the ending writes through it after the session: a stderr whose write raises (a closed
    pipe, the race review's probe t/review79b-opus/p7_stderr.py) is swallowed too, so the
    line can never strand the ending it sits inside."""

    def dying(events):
        raise OSError("ENOSPC")

    class DeadPipe:
        def write(self, *a):
            raise BrokenPipeError(32, "Broken pipe")

    s = Session(id="j3", task="t", run_cwd="/w", log_dir="/l", log_events=False, report=dying)
    monkeypatch.setattr(sys, "stderr", DeadPipe())
    s.log_safe("[cancel] nowhere left to say it")  # before the fix: BrokenPipeError escapes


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
    """7.9b: run_cwd and the worktree come from the grant's ``job`` entry (the live record's
    facts at the handover) — ``from_grant`` takes no run directory of its own any more."""
    wt = {"repo": "/r", "root": "/wt", "path": "/wt/sub", "branch": "b", "base": "abc"}
    grant = {"job": {"id": "j9", "task": "the brief", "log_events": True,
                     "cwd": "/work", "run_cwd": "/wt/sub", "isolation": "worktree",
                     "harness": "claude-code", "worktree": wt},
             "log_dir": "/state/jobs/j9"}
    sent = Sent()
    s = Session.from_grant(grant, report=sent)
    assert (s.id, s.task, s.run_cwd, s.log_dir, s.log_events, s.worktree) == \
        ("j9", "the brief", "/wt/sub", "/state/jobs/j9", True, wt)
    # the tree arrives unmarked: a session that never touches it sends no worktree state
    assert s._assigned == set()
    s.changed()
    assert sent.events == [{"kind": "state", "fields": {}, "write": True}]
    assert s.worktree is wt  # the grant's own dict: the grant is the session's to hold
