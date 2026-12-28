"""Epic 6.3: the harness seam, Claude Code behind it.

runner.py keeps what every harness shares (worktree, metrics, the session's clock, status,
cancel, finish); the session itself is the harness's module in harnesses/. Nothing of Claude
Code may live in the core: the operator's rule for the epic, "if we need two versions of things,
then factor out the common stuff and create the versions". The behaviour is unchanged (the move
was checked by replaying one scripted session through the old and the new tree: identical record,
transcript, tool rows and session options).
"""

import ast
import asyncio
from pathlib import Path

import pytest

from localagents import harnesses, runner
from localagents.harnesses import SessionSpec, claude_code
from localagents.registry import Defaults, Endpoint, Registry, Resolution

SRC = Path(runner.__file__).resolve().parent


def test_the_registry_names_each_harness_once():
    assert harnesses.names() == ["claude-code", "opencode"]  # 6.7 registered OpenCode's
    assert harnesses.DEFAULT == "claude-code"
    assert harnesses.get("claude-code") is claude_code
    with pytest.raises(ValueError, match="unknown harness 'nope'"):
        harnesses.get("nope")


def test_the_core_holds_nothing_of_claude_code():
    """The core imports no SDK, sets no Claude Code variable and names none of its message types
    or tools; comments may name the harness, code may not."""
    tree = ast.parse((SRC / "runner.py").read_text())
    imported = {(n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any("claude_agent_sdk" in m for m in imported), imported
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not [s for s in strings if "CLAUDE_CODE_" in s or "ANTHROPIC_" in s]
    for claude_only in ("ClaudeAgentOptions", "query", "AssistantMessage", "ResultMessage", "SystemMessage",
                        "build_env", "FOREGROUND_NOTE", "FOREGROUND_DISALLOWED", "_apply_message"):
        assert claude_only not in names, claude_only


def test_the_harness_module_owns_its_session():
    for name in ("run", "build_env", "FOREGROUND_NOTE", "FOREGROUND_DISALLOWED", "_apply_message",
                 "_track_task", "_session_goes_on", "query", "ClaudeAgentOptions"):
        assert hasattr(claude_code, name), name
    assert asyncio.iscoroutinefunction(claude_code.run)


def test_run_job_hands_the_session_to_the_harness(monkeypatch, tmp_path):
    """The core calls ``harness.run(session, spec)`` once, inside its clock, with the grant's
    resolved settings; the status follows what the harness left behind — since 7.8b the
    harness writes to a ``Session``, and since 7.9b the result reaches the live record
    through the ending's ``end`` (the write-false state event), before ``close``."""
    calls = []

    async def fake_run(session, spec):
        calls.append(spec)
        session.result = "ok"

    async def nothing(*a, **kw):
        return None

    monkeypatch.setattr(claude_code, "run", fake_run)
    from localagents.hub import run as hub_run

    monkeypatch.setattr(hub_run, "fetch_metrics", nothing)

    async def no_finish(*a, **kw):
        return None

    monkeypatch.setattr(runner, "_finish", no_finish)
    from localagents.jobs import Job
    from sessions import acts_for, grant_for, hub_facts

    ep = Endpoint(name="e", base_url="http://e:8080", backend="llama.cpp")
    defaults = Defaults(job_retention_days=0, background_tasks=False)
    res = Resolution(endpoint=ep, served_model="m")
    job = Job(id="j", task="t", model="m", endpoint="e", base_url=ep.url, cwd=str(tmp_path), run_cwd=str(tmp_path),
              isolation="none", log_dir=str(tmp_path / "log"))
    Path(job.log_dir).mkdir()
    monkeypatch.setattr(job, "record_transcript", lambda: None)
    monkeypatch.setattr(job, "changed", lambda: None)
    hub_facts(job, res)
    asyncio.run(runner.run_job(
        grant_for(job, defaults, res, permission_mode="plan", max_turns=7, allowed_tools=None,
                  system_prompt_append="x", resume_session=None, timeout_s=5,
                  relay_url="http://shim"), acts_for(job)))
    assert job.status == "succeeded" and job.result == "ok"
    assert len(calls) == 1
    spec = calls[0]
    assert isinstance(spec, SessionSpec)
    assert (spec.policy.permission_mode, spec.policy.max_turns, spec.policy.caller_append,
            spec.policy.background, spec.relay_url) == ("plan", 7, "x", False, "http://shim")
    assert not hasattr(spec, "defaults")  # 7.7c: the spec is grant data, not the config object


def _job_with_runner_fakes(monkeypatch, tmp_path):
    """The plumbing ``test_run_job_hands_the_session_to_the_harness`` sets up around a bare
    job: no metrics, no finish, no transcript row. Returns (job, the grant): since 7.9b
    ``begin`` reads the record's own facts (``hub_facts``) and the grant is built from them
    (``grant_for``)."""
    from localagents.jobs import Job
    from sessions import grant_for, hub_facts

    async def nothing(*a, **kw):
        return None

    from localagents.hub import run as hub_run

    monkeypatch.setattr(hub_run, "fetch_metrics", nothing)
    monkeypatch.setattr(runner, "_finish", nothing)
    ep = Endpoint(name="e", base_url="http://e:8080", backend="llama.cpp")
    res = Resolution(endpoint=ep, served_model="m")
    job = Job(id="j", task="t", model="m", endpoint="e", base_url=ep.url, cwd=str(tmp_path),
              run_cwd=str(tmp_path), isolation="none", log_dir=str(tmp_path / "log"))
    Path(job.log_dir).mkdir()
    monkeypatch.setattr(job, "record_transcript", lambda: None)
    hub_facts(job, res)
    return job, grant_for(job, Defaults(job_retention_days=0), res, timeout_s=5,
                          relay_url="http://shim")


def test_the_ending_lands_an_assigned_field_from_a_raising_harness(monkeypatch, tmp_path):
    """Story 7.8b (spec design review 17) kept whole through 7.9b: a harness that assigns a
    field and raises WITHOUT a changed() still reaches the live record — the ending's ``end``
    carries the assigned state (write false) before the finish step, where the flush did it
    before the move."""
    from sessions import acts_for

    async def dying_run(session, spec):
        session.result = "reported then died"
        raise RuntimeError("the harness died")

    monkeypatch.setattr(claude_code, "run", dying_run)
    job, grant = _job_with_runner_fakes(monkeypatch, tmp_path)
    asyncio.run(runner.run_job(grant, acts_for(job)))
    assert job.status == "failed" and job.error == "RuntimeError: the harness died"
    assert job.result == "reported then died"  # on the record at the ending
    assert job.done and job.finished_at is not None


def test_a_transcript_write_that_fails_inside_the_harness_fails_the_job(monkeypatch, tmp_path):
    """Story 7.8b (spec design review 17, "Failures as today"): a transcript line now rides
    a report event to the ``Job`` method, which raises — and the raise reaches the harness
    and fails the job, as the direct write did. (The transcript path is a directory here:
    the open fails, as on a broken disk. run_job's own ``[error]`` line rides the same
    broken write and escapes the runner — its behavior here is today's, unchanged: the job
    failed and settled before it, and the ending's guards turn every later write failure
    into a stderr line rather than a second exception.)"""
    from sessions import acts_for

    async def logging_run(session, spec):
        session.log_text("[assistant] this write dies")
        raise AssertionError("not reached: the log_text above must raise")

    monkeypatch.setattr(claude_code, "run", logging_run)
    job, grant = _job_with_runner_fakes(monkeypatch, tmp_path)
    (Path(job.log_dir) / "transcript.txt").mkdir()  # the append open fails
    with pytest.raises(IsADirectoryError):
        asyncio.run(runner.run_job(grant, acts_for(job)))
    assert job.status == "failed"
    assert job.error.startswith("IsADirectoryError")  # the harness failed with the write error
    assert job.done and job.finished_at is not None  # and it settled, as it did today
