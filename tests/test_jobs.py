"""Story 7.11 (2a): the status vocabulary's two halves — ``LIVE_STATUSES`` (owner: hub/live.py,
re-exported by jobs.py beside ``TERMINAL_STATUSES``) and ``TERMINAL_STATUSES`` (jobs.py) — are
disjoint and together are exactly the statuses the schema's ``jobs.status`` CHECK admits, and the
live pair's literal text lives in the owner's file and the schema alone. The CHECK is read from a
freshly opened database's ``sqlite_master`` text for the jobs table, never restated here.
"""
import re
from pathlib import Path

from localagents import db, jobs
from localagents.hub import live

SRC = Path(__file__).resolve().parent.parent / "src" / "localagents"


def test_the_live_and_terminal_tuples_are_the_checks_two_halves(tmp_path):
    """The two tuples partition the CHECK's set, and the re-export IS the owner's tuple (a
    redefined copy in jobs.py would fail the identity line): one fact, one owner, two names."""
    conn = db.open_db(tmp_path / "statuses.db")
    try:
        (create,) = (r["sql"] for r in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"))
        check = re.search(r"status\s+TEXT\s+CHECK\s*\(status IN \(([^)]*)\)\)", create)
        assert check, f"the jobs table's status CHECK was not found in {create!r:.200}"
        admitted = set(re.findall(r"'([^']+)'", check.group(1)))
    finally:
        conn.close()
    assert admitted, "the CHECK named no statuses: this test would pass in silence"
    assert jobs.LIVE_STATUSES is live.LIVE_STATUSES  # the re-export is the owner's tuple
    assert not (set(jobs.LIVE_STATUSES) & set(jobs.TERMINAL_STATUSES))
    assert set(jobs.LIVE_STATUSES) | set(jobs.TERMINAL_STATUSES) == admitted


def test_the_live_statuses_literal_lives_only_in_its_owner_and_the_schema():
    """A scan test, so a new literal cannot appear: the text ``'queued', 'running'`` is in no
    file under src/localagents/ but the owner (hub/live.py, which builds the one SQL fragment
    from the tuple) and db.py (the schema's CHECK, which story 7.11 does not touch). The owner's
    own tuple is written with Python's double quotes; what the scan keeps out of the other files
    is the SQL spelling every statement used to carry."""
    owners = {"hub/live.py", "db.py"}
    hits = sorted(str(p.relative_to(SRC)) for p in SRC.rglob("*.py")
                  if str(p.relative_to(SRC)) not in owners
                  and "'queued', 'running'" in p.read_text())
    assert not hits, f"the live statuses' SQL literal belongs to the owner alone: {hits}"