"""Story 7.1 (docs/superpowers/specs/2026-12-26-hub-boundary-design.md, "Single owners"):
``hub.live`` is the one owner of a session's liveness. The three rules edge to edge: the
window's edge inclusive, a NULL heartbeat dead, a ``stopped`` row dead, a pid of None dead,
and the strict and lenient pid readings differing exactly where ``db.pid_alive`` says they do
(a pid owned by another user: live for the status line, gone for the lost sweep).
"""

from localagents import db
from localagents.hub import live

NOW = 1_000_000.0
EDGE = NOW - live.SERVER_LIVE_S  # the oldest beat that still counts (the edge is inclusive)
FOREIGN = 2 ** 30  # stands for a pid that raises PermissionError: another user's process


def _fake_pid_alive(calls):
    """A ``db.pid_alive`` that records every call and reads like the real one on the only pid
    the two readings differ on: FOREIGN (a foreign process) lives under the lenient reading
    and is gone under the strict one; every other pid lives."""
    def fake(pid, strict=False):
        calls.append((pid, strict))
        return not (strict and pid == FOREIGN)
    return fake


def test_the_window_is_the_specs_sixty_seconds():
    assert live.SERVER_LIVE_S == 60.0


def test_beats_edge_of_the_window_inclusive():
    assert live.beats(None, EDGE, NOW) is True
    assert live.beats(None, EDGE - 0.001, NOW) is False


def test_beats_null_heartbeat_is_dead():
    assert live.beats(None, None, NOW) is False  # a row that has never beaten


def test_beats_stopped_is_dead_whatever_the_last_beat():
    assert live.beats(NOW, NOW, NOW) is False
    assert live.beats(EDGE - 1, NOW, NOW) is False


def test_beats_fresh_is_live():
    assert live.beats(None, NOW, NOW) is True


def test_beat_then_pid_alive_reads_lenient_after_the_heartbeat(monkeypatch):
    calls = []
    monkeypatch.setattr(db, "pid_alive", _fake_pid_alive(calls))
    assert live.beat_then_pid_alive(None, NOW, 4242, NOW) is True
    assert calls == [(4242, False)]  # the lenient reading
    # heartbeat first, pid second (pids are reused): a stale or stopped server is never
    # pid-checked, exactly the order status.collect and the monitor's read keep
    calls.clear()
    assert live.beat_then_pid_alive(None, EDGE - 0.001, 4242, NOW) is False
    assert live.beat_then_pid_alive(NOW, NOW, 4242, NOW) is False  # stopped, fresh beat
    assert calls == []
    # a row with no pid is dead, and nothing is signalled
    assert live.beat_then_pid_alive(None, NOW, None, NOW) is False
    assert calls == []
    # the lenient reading: a foreign pid lives (the design's open point, kept as-is)
    assert live.beat_then_pid_alive(None, NOW, FOREIGN, NOW) is True


def test_sweep_is_dead_reads_strict(monkeypatch):
    calls = []
    monkeypatch.setattr(db, "pid_alive", _fake_pid_alive(calls))
    # a stale heartbeat with this user's live pid is a stalled server, not a dead one
    assert live.sweep_is_dead(None, EDGE - 0.001, 4242, NOW) is False
    # the same row read strict: a foreign pid is this user's server gone, pid reused
    calls.clear()
    assert live.sweep_is_dead(None, EDGE - 0.001, FOREIGN, NOW) is True
    assert calls == [(FOREIGN, True)]
    # stopped is dead with no pid read at all (the server wrote its own exit)
    calls.clear()
    assert live.sweep_is_dead(NOW, NOW, 4242, NOW) is True
    assert calls == []
    # no pid: dead
    calls.clear()
    assert live.sweep_is_dead(None, EDGE - 0.001, None, NOW) is True
    assert calls == []
    # a fresh heartbeat is never dead, whatever the pid (it is not even looked at: the sweep's
    # candidates are pre-filtered to the not-live, as NOT LIVE_OWNER)
    calls.clear()
    assert live.sweep_is_dead(None, NOW, None, NOW) is False
    assert calls == []
