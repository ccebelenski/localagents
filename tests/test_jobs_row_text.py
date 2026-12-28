"""Story 7.9c: text from a session never prevents a row write.

The race review's probe (t/review79b-opus/p6_more.py): a string holding a lone surrogate —
what ``json.loads('"echo \\ud83d"')`` hands back for a Bash tool call, and the same in a
result or an error — makes sqlite3 raise ``UnicodeEncodeError``, which is not an
``sqlite3.Error``. It escaped ``changed()``, and because the value stays on the record EVERY
later row write failed too, the terminal one included: the row stayed ``running`` and the job
held its endpoint slot.

The rule: text from a session never prevents a row write; what cannot be encoded is replaced,
and the write happens. The record keeps what the session said (its attributes are untouched
here); the row gets what the database can hold — U+FFFD where the surrogate was
(``db.utf8_clean``, applied by ``Job._row_update`` and the ``tool_calls`` insert). The
backstop beside it: ``_row_update``'s handler catches ``Exception``, not only sqlite's.
"""

import json
import time
from pathlib import Path

import pytest

from localagents import jobs

SUR = json.loads('"echo \\ud83d"')  # 'echo <lone U+D83D>', the probe's exact value
CLEAN = "echo \ufffd"  # 'echo ' + one U+FFFD, what the row holds


@pytest.fixture
def row_store():
    """A real store on this test's redirected database, as tests/test_hub_run.py builds one."""
    store = jobs.JobStore()
    yield store
    store.close()


def _new_job(store, **kw):
    kw.setdefault("task", "the brief")
    kw.setdefault("model", "served-model")
    kw.setdefault("endpoint", "llamacpp")
    kw.setdefault("base_url", "http://x:8080")
    kw.setdefault("cwd", "/srv/79c")
    kw.setdefault("run_cwd", "/srv/79c")
    kw.setdefault("isolation", "none")
    kw.setdefault("backend", "llama.cpp")
    kw.setdefault("host", "local")
    return store.new(**kw)


def _row(store, jid, cols="*"):
    return store.conn.execute(f"SELECT {cols} FROM jobs WHERE id = ?", (jid,)).fetchone()


def _transcript(job):
    p = Path(job.log_dir) / "transcript.txt"
    return p.read_text() if p.exists() else ""


def test_a_surrogate_in_last_activity_lands_in_the_row_replaced(row_store):
    """The probe's carrier: an assistant tool call's echo text becomes ``last_activity`` and
    is bound by every later row write. The write lands, the row holds U+FFFD, and the record
    keeps what the session said."""
    job = _new_job(row_store)
    job.status, job.started_at = "running", time.time()
    job.changed()
    job.last_activity = SUR
    job.changed()  # before the fix: UnicodeEncodeError escapes here
    assert _row(row_store, job.id, "last_activity")["last_activity"] == CLEAN
    assert job.last_activity == SUR  # sanitising happens at the row, never on the record


def test_a_surrogate_in_result_lands_in_the_row_replaced(row_store):
    job = _new_job(row_store)
    job.status, job.started_at = "running", time.time()
    job.result = SUR
    job.changed()
    assert _row(row_store, job.id, "result")["result"] == CLEAN
    assert job.result == SUR


def test_a_surrogate_in_error_lands_in_the_row_replaced(row_store):
    job = _new_job(row_store)
    job.status, job.error = "failed", SUR
    job.changed()
    assert _row(row_store, job.id, "error")["error"] == CLEAN
    assert job.error == SUR


def test_a_surrogate_in_a_tool_call_input_lands_in_the_row_replaced(row_store):
    """The insert the probe drove: the Bash tool's ``echo <surrogate>`` as the call's input."""
    job = _new_job(row_store)
    job.record_tool_call(1.0, "Bash", "tu-1", SUR)
    r = row_store.conn.execute("SELECT input FROM tool_calls WHERE job_id = ?",
                               (job.id,)).fetchone()
    assert r["input"] == CLEAN


def test_a_job_that_ends_after_a_surrogate_value_has_a_terminal_row(row_store):
    """The stranding the probe ended on ("ROW running", "cancel_job ... row still running"):
    the bad value poisoned every later write, the terminal one included. With the replacement
    at the write, the ending's row arrives and says terminal."""
    job = _new_job(row_store)
    job.status, job.started_at = "running", time.time()
    job.changed()
    job.last_activity = SUR
    job.changed()
    job.status, job.result, job.finished_at = "succeeded", "answered", time.time()
    job.changed()
    row = _row(row_store, job.id, "status, last_activity")
    assert row["status"] == "succeeded"
    assert row["last_activity"] == CLEAN


def test_a_non_sqlite_failure_inside_the_row_write_is_a_db_error_line(row_store, monkeypatch):
    """The backstop: the handler catches Exception. The rule is the record_transcript doc-
    string's ("an escaping MemoryError or bug would strand the row `running` for good"), and
    the line is the sqlite one's, with the exception's type name added for a non-sqlite
    error."""
    from contextlib import contextmanager

    job = _new_job(row_store)
    real, fired = jobs.db.immediate, []

    @contextmanager
    def dying(conn):
        # one failure, then the store's own close works again (teardown outlives the patch)
        if not fired:
            fired.append(1)
            raise RuntimeError("the writer itself died")
        with real(conn) as c:
            yield c

    monkeypatch.setattr(jobs.db, "immediate", dying)
    job.changed()  # before the fix: RuntimeError escapes
    assert "[db-error] job row update: RuntimeError: the writer itself died" in _transcript(job)


def test_a_job_holding_a_surrogate_is_still_readable_as_a_record(row_store):
    """Rule: what leaves the hub as a job's record can be sent (review of 7.9c: the row was
    clean but the record built from memory still carried the surrogate, and the MCP kernel's
    encoder refused every reply about that job until the server restarted). The record and
    the row are built from one mapping, so the mapping is where the text is cleaned."""
    import pydantic_core

    job = _new_job(row_store)
    job.result = job.error = job.last_activity = SUR
    job.status = "failed"
    job.changed()
    rec = job.summary()
    pydantic_core.to_json(rec)  # the kernel's encoder: raises on a lone surrogate
    assert (rec["result"], rec["error"], rec["last_activity"]) == (CLEAN, CLEAN, CLEAN)
    assert job.result == SUR  # the live attribute keeps what the session said
