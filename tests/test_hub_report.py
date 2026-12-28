"""Story 7.8b: ``report`` — the one act a session's writes arrive through (hub/report.py,
spec "Settled by the design review", 17).

Every test runs over a real ``JobStore`` job (conftest redirects the state), because the
act's whole promise is that each event lands where the ``Job`` method that owns that write
puts it today: the transcript file, ``events.jsonl`` only when the job logs events, the
``tool_calls`` row and its finish, the state fields and the row. The check-before-apply
rule, the refusals and the copies are pinned here; the Hub act's data-only round trip is
pinned in tests/test_hub_boundary.py, beside the other acts."""

import json
import time
from pathlib import Path

import pytest

from localagents import jobs
from localagents.hub import report as hub_report


@pytest.fixture
def hub_store():
    """A real store on this test's redirected database, as tests/test_hub_boundary.py builds one."""
    store = jobs.JobStore()
    yield store
    store.close()


def _new_job(store, **kw):
    kw.setdefault("task", "the brief")
    kw.setdefault("model", "served-model")
    kw.setdefault("endpoint", "llamacpp")
    kw.setdefault("base_url", "http://x:8080")
    kw.setdefault("cwd", "/tmp")
    kw.setdefault("run_cwd", "/tmp")
    kw.setdefault("isolation", "none")
    kw.setdefault("backend", "llama.cpp")
    kw.setdefault("host", "local")
    return store.new(**kw)


def _row(store, jid):
    return store.conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()


def _transcript(job):
    p = Path(job.log_dir) / "transcript.txt"
    return p.read_text() if p.exists() else ""


# --- where each kind lands (the Job methods' own destinations, in order) -------------------------


def test_a_log_event_lands_in_the_transcript_file(hub_store):
    job = _new_job(hub_store)
    hub_report.report(hub_store, job.id, [{"kind": "log", "text": "[assistant] hello"}])
    assert _transcript(job) == "[assistant] hello\n"


def test_an_event_lands_in_events_jsonl_only_when_the_job_logs_events(hub_store):
    job = _new_job(hub_store)
    hub_report.report(hub_store, job.id, [{"kind": "event", "obj": {"type": "init"}}])
    assert not (Path(job.log_dir) / "events.jsonl").exists()  # Job.log_event's own rule

    job.log_events = True
    hub_report.report(hub_store, job.id, [{"kind": "event", "obj": {"type": "init", "x": 1}}])
    lines = (Path(job.log_dir) / "events.jsonl").read_text().splitlines()
    assert [json.loads(x) for x in lines] == [{"type": "init", "x": 1}]


def test_a_tool_call_lands_in_its_row_and_its_result_finishes_it(hub_store):
    job = _new_job(hub_store)
    hub_report.report(hub_store, job.id, [
        {"kind": "tool_call", "t": 100.0, "tool": "Bash", "tool_use_id": "tu-1", "input": "ls"},
        {"kind": "tool_result", "tool_use_id": "tu-1", "t": 101.5, "is_error": True},
    ])
    rows = hub_store.conn.execute(
        "SELECT * FROM tool_calls WHERE job_id = ?", (job.id,)).fetchall()
    assert len(rows) == 1
    r = rows[0]
    assert (r["t"], r["tool"], r["tool_use_id"], r["input"]) == (100.0, "Bash", "tu-1", "ls")
    assert r["finished"] == 101.5 and r["is_error"] == 1


def test_a_tool_result_for_an_unseen_call_is_ignored_as_the_method_does(hub_store):
    job = _new_job(hub_store)
    hub_report.report(hub_store, job.id, [
        {"kind": "tool_result", "tool_use_id": "tu-none", "t": 1.0, "is_error": False}])


def test_a_state_event_sets_the_fields_and_rewrites_the_row(hub_store):
    job = _new_job(hub_store)
    tasks = {"t1": "watch the tests"}
    hub_report.report(hub_store, job.id, [{
        "kind": "state", "write": True,
        "fields": {"session_id": "s-1", "num_turns": 3, "compactions": 1,
                   "last_activity": "reading", "result": "done", "error": None,
                   "tasks": tasks, "after_result": True, "result_at": 123.0,
                   "session_over": True},
    }])
    assert (job.session_id, job.num_turns, job.compactions, job.last_activity) == \
        ("s-1", 3, 1, "reading")
    assert (job.result, job.error) == ("done", None)
    assert (job._tasks, job._after_result, job._result_at, job._session_over) == \
        ({"t1": "watch the tests"}, True, 123.0, True)
    assert job._tasks is not tasks  # a NEW dict, never the caller's object
    row = _row(hub_store, job.id)  # the changed() the write says to perform
    assert row["session_id"] == "s-1" and row["num_turns"] == 3
    assert row["compactions"] == 1 and row["last_activity"] == "reading"
    assert row["result"] == "done"


def test_a_state_event_with_write_false_changes_memory_and_not_the_row(hub_store):
    job = _new_job(hub_store)
    hub_report.report(hub_store, job.id,
                      [{"kind": "state", "write": True, "fields": {"last_activity": "first"}}])
    hub_report.report(hub_store, job.id, [{"kind": "state", "write": False,
                                           "fields": {"last_activity": "second", "error": "boom"}}])
    assert job.last_activity == "second" and job.error == "boom"
    row = _row(hub_store, job.id)
    assert row["last_activity"] == "first" and row["error"] is None  # the runner's one flush


def test_a_state_event_carries_worktree_and_run_cwd_and_applies_the_tree_as_a_copy(hub_store):
    """Story 7.9b (design review 18): the runner sends the tree and the run directory once
    the worktree step is done, with a row write — where it set the fields and called
    ``changed()`` itself before the move."""
    job = _new_job(hub_store)
    wt = {"repo": "/repo", "root": "/wt", "path": "/wt/sub", "branch": "local-agent/j", "base": "abc"}
    hub_report.report(hub_store, job.id, [{
        "kind": "state", "write": True,
        "fields": {"worktree": wt, "run_cwd": "/wt/sub"},
    }])
    assert job.worktree == wt and job.worktree is not wt  # a NEW dict, never the caller's
    assert job.run_cwd == "/wt/sub"
    row = _row(hub_store, job.id)
    assert json.loads(row["worktree"]) == wt  # the changed() the write says to perform


def test_a_worktree_that_is_neither_a_dict_nor_none_is_refused(hub_store):
    """Checked like ``tasks`` (7.9b): a value the record cannot hold is refused before any
    field of the list is set."""
    job = _new_job(hub_store)
    with pytest.raises(ValueError, match="worktree must be a dict or None"):
        hub_report.apply(job, [{"kind": "state", "write": False,
                                "fields": {"run_cwd": "/x", "worktree": "/wt"}}])
    assert job.run_cwd == "/tmp"  # the other field of the refused event was not set


# --- the clock and ended kinds (story 7.9b, design review 18) ------------------------------------


def test_a_clock_event_arms_the_session_clock_on_the_hub_clock(hub_store):
    """Design review, 9 and 18: the event carries the duration, the hub computes the
    deadline on its own clock when it arrives — the two lines the runner wrote itself."""
    job = _new_job(hub_store)
    before = time.monotonic()
    hub_report.report(hub_store, job.id, [{"kind": "clock", "timeout_s": 90}])
    after = time.monotonic()
    assert job._session_timeout_s == 90.0 and isinstance(job._session_timeout_s, float)
    assert before + 90.0 <= job._session_deadline <= after + 90.0


def test_a_clock_event_without_a_number_is_refused(hub_store):
    """apply's ``float()`` must not raise mid-list (the tasks rule, review of 7.8b)."""
    job = _new_job(hub_store)
    for bad in ("90", None, True):
        with pytest.raises(ValueError, match="timeout_s must be a number"):
            hub_report.apply(job, [{"kind": "log", "text": "not applied"},
                                   {"kind": "clock", "timeout_s": bad}])
    assert _transcript(job) == ""


def test_an_ended_event_sets_the_three_in_memory_and_never_writes_the_row(hub_store):
    """The runner's decision, for memory only (design review 18): the row turns terminal at
    ``close``, after the finish step."""
    job = _new_job(hub_store)
    job.status, job.started_at = "running", 100.0
    job.changed()  # the row says running
    hub_report.report(hub_store, job.id, [{"kind": "ended", "status": "succeeded",
                                           "error": None, "finished_at": 180.5}])
    assert (job.status, job.error, job.finished_at) == ("succeeded", None, 180.5)
    row = _row(hub_store, job.id)
    assert row["status"] == "running" and row["finished_at"] is None  # the row waits for close


def test_an_ended_event_with_a_non_terminal_status_is_refused_with_nothing_applied(hub_store):
    """Checked with the rest of the list before anything is applied (7.9b): ``lost`` and
    ``dropped`` end on the hub's own paths, and ``queued`` is no ending at all."""
    job = _new_job(hub_store)
    for bad in ("queued", "lost", "dropped", "succeeded "):
        with pytest.raises(ValueError, match="ended event's status"):
            hub_report.apply(job, [{"kind": "log", "text": "not applied"},
                                   {"kind": "ended", "status": bad,
                                    "error": None, "finished_at": 2.0}])
        assert _transcript(job) == ""
        assert (job.status, job.finished_at) == ("queued", None)


def test_the_ending_call_is_one_report_with_the_assigned_state_then_ended(hub_store):
    """The runner's ending call, as ``Session.end`` sends it: a list of two (design review
    18) — what the session still holds assigned lands in memory without a row write, and
    the decision rides in the same call, in order."""
    job = _new_job(hub_store)
    hub_report.report(hub_store, job.id, [
        {"kind": "state", "write": False, "fields": {"result": "done", "error": None}},
        {"kind": "ended", "status": "succeeded", "error": None, "finished_at": 42.0},
    ])
    assert (job.result, job.status, job.finished_at) == ("done", "succeeded", 42.0)
    row = _row(hub_store, job.id)
    assert row["status"] == "queued" and row["result"] is None  # neither write touched the row


def test_events_apply_in_order(hub_store):
    job = _new_job(hub_store)
    hub_report.report(hub_store, job.id, [
        {"kind": "log", "text": "one"},
        {"kind": "state", "write": False, "fields": {"num_turns": 1}},
        {"kind": "log", "text": "two"},
    ])
    assert _transcript(job).splitlines() == ["one", "two"]
    assert job.num_turns == 1  # between the two lines, as listed


# --- the check: whole list first, nothing applied on a refusal ----------------------------------


def test_a_list_with_one_bad_event_applies_none_of_it(hub_store):
    job = _new_job(hub_store)
    job.log_text("[start] kept")
    job.num_turns = 7  # memory a refused list must not move
    with pytest.raises(ValueError, match="unknown state field"):
        hub_report.apply(job, [
            {"kind": "log", "text": "[assistant] not applied"},
            {"kind": "tool_call", "t": 1.0, "tool": "Bash", "tool_use_id": "tu-1", "input": None},
            {"kind": "state", "write": True, "fields": {"nope": 1}},
            {"kind": "log", "text": "[done] not applied"},
        ])
    assert "not applied" not in _transcript(job)
    assert job.num_turns == 7
    assert hub_store.conn.execute("SELECT COUNT(*) c FROM tool_calls WHERE job_id = ?",
                                  (job.id,)).fetchone()["c"] == 0


def test_a_tasks_value_that_is_not_a_mapping_is_refused_before_any_field_is_set(hub_store):
    """Review of 7.8b (DeepSeek, probe 3d): the check read names, not values, so a bad
    ``tasks`` raised inside the apply after an earlier field of the same event was set."""
    job = _new_job(hub_store)
    job.last_activity = "before"
    with pytest.raises(ValueError, match="tasks must be a mapping"):
        hub_report.apply(job, [
            {"kind": "log", "text": "[assistant] not applied"},
            {"kind": "state", "write": False,
             "fields": {"last_activity": "after", "tasks": ["not", "a", "mapping"]}},
        ])
    assert job.last_activity == "before"
    assert "not applied" not in _transcript(job)


def test_unknown_kind_unknown_field_and_unknown_job_raise(hub_store):
    job = _new_job(hub_store)
    with pytest.raises(ValueError, match="unknown kind"):
        hub_report.apply(job, [{"kind": "finished", "status": "succeeded"}])  # not a kind of ours
    with pytest.raises(ValueError, match="unknown state field"):
        hub_report.apply(job, [{"kind": "state", "write": False, "fields": {"status": "succeeded"}}])
    with pytest.raises(KeyError, match="unknown job"):
        hub_report.report(hub_store, "nosuchid", [{"kind": "log", "text": "x"}])


def test_events_that_are_not_dicts_lack_a_key_or_misjudge_write_raise(hub_store):
    job = _new_job(hub_store)
    bad = [
        "not a dict",
        {},  # no kind
        {"kind": "log"},  # no text
        {"kind": "tool_call", "t": 1.0},  # no tool, tool_use_id, input
        {"kind": "tool_result", "tool_use_id": "tu"},  # no t, is_error
        {"kind": "state", "write": 1, "fields": {}},  # write must be a bool
        {"kind": "state", "write": True, "fields": ["last_activity"]},  # fields must be a mapping
        {"kind": "state", "write": True},  # no fields
        {"kind": "clock"},  # 7.9b: no timeout_s
        {"kind": "ended", "status": "failed"},  # 7.9b: no error, no finished_at
    ]
    for ev in bad:
        with pytest.raises(ValueError):
            hub_report.apply(job, [{"kind": "log", "text": "not applied"}, ev])
    assert _transcript(job) == ""  # every refusal applied none of its list
