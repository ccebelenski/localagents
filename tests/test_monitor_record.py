"""The monitor's per-port record (monitor/record.py) and ``python -m localagents``: written and
read whole or not at all, removed only by the process it names, and a pid counts as a monitor
only when its command line runs one. The autouse fixture in conftest.py gives every test a state
directory of its own."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from localagents.monitor import record

_SRC = Path(__file__).resolve().parent.parent / "src"


def _sleeper(*argv):
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", *argv])


def test_write_then_read_round_trips():
    p = record.write(8765, "127.0.0.1", ["--no-collect"])
    assert p == record.record_path(8765) and p.name == "monitor-8765.json"
    r = record.read(8765)
    assert r["pid"] == os.getpid() and r["host"] == "127.0.0.1" and r["port"] == 8765
    assert r["argv"] == ["--no-collect"] and isinstance(r["started"], float)
    assert r["cwd"] == os.getcwd()
    assert os.listdir(p.parent) == [p.name]  # the temp file is gone


def test_write_replaces_the_record_of_a_dead_process():
    record.record_path(8765).write_text(json.dumps({"pid": 2 ** 22 + 12345, "host": "x"}))
    record.write(8765, "127.0.0.1", [])
    assert record.read(8765)["pid"] == os.getpid()


def test_read_is_none_for_a_missing_file():
    assert record.read(1) is None


@pytest.mark.parametrize("text", ["", "{", "[]", '{"pid": "7"}', '{"host": "x"}', '{"pid": 7}', "\x00", "[" * 100_000])
def test_read_is_none_for_a_damaged_file(text):
    record.record_path(8765).write_text(text)
    assert record.read(8765) is None


def test_read_is_none_for_bytes_that_are_not_text():
    record.record_path(8765).write_bytes(b"\xff\xfe{")
    assert record.read(8765) is None


@pytest.mark.parametrize("key, value", [("argv", "--no-collect"), ("argv", [1]), ("host", None), ("started", "now"),
                                        ("pid", True), ("cwd", 3)])
def test_read_is_none_when_a_field_has_the_wrong_type(key, value):
    p = record.write(8765, "127.0.0.1", [])
    p.write_text(json.dumps({**record.read(8765), key: value}))
    assert record.read(8765) is None


def test_remove_only_deletes_the_named_pid():
    record.write(8765, "127.0.0.1", [])
    assert record.remove(8765, os.getpid() + 1) is False and record.read(8765) is not None
    assert record.remove(8765, os.getpid()) is True and record.read(8765) is None
    assert record.remove(8765, os.getpid()) is False  # already gone: no error


def test_two_ports_do_not_collide():
    record.write(8765, "127.0.0.1", [])
    record.write(9000, "127.0.0.1", ["--port", "9000"])
    assert record.read(8765)["argv"] == [] and record.read(9000)["argv"] == ["--port", "9000"]
    assert record.log_path(8765) != record.log_path(9000)


def test_is_monitor_is_false_for_this_test_process_and_for_no_process():
    assert record.is_monitor(os.getpid()) is False      # pytest is not a monitor
    assert record.is_monitor(2 ** 22 + 12345) is False  # above the default pid_max


@pytest.mark.parametrize("argv", [("localagents", "monitor"), ("/opt/x/bin/localagents", "monitor", "--port", "9000")])
def test_is_monitor_is_true_for_a_process_whose_command_line_says_so(argv, monkeypatch):
    # a sleeper whose argv carries the two words, the shape `python -m localagents monitor` has.
    # COLUMNS: ps cuts its output to that width unless told otherwise, and the words are at the end
    monkeypatch.setenv("COLUMNS", "20")
    proc = _sleeper(*argv)
    try:
        assert record.is_monitor(proc.pid) is True
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize("argv", [("/home/x/localagents/src/monitor/serve.py",), ("/x/monitor/bin/localagents", "statusline"),
                                  ("localagents", "--monitor"), ("localagents", "monitoring")])
def test_is_monitor_is_false_for_a_process_that_only_mentions_the_words(argv):
    """An editor on this repository's files, or the MCP server run from a path with "monitor" in
    it, carries both words and is not a monitor: a recycled pid must not be signalled for that."""
    proc = _sleeper(*argv)
    try:
        assert record.is_monitor(proc.pid) is False
    finally:
        proc.kill()
        proc.wait()


def test_is_monitor_raises_when_ps_cannot_run(monkeypatch, tmp_path):
    """A look that could not see never says "gone": a caller would drop a live monitor's record."""
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(OSError):
        record.is_monitor(os.getpid())


def test_python_dash_m_runs_the_cli(tmp_path):
    out = subprocess.run([sys.executable, "-m", "localagents", "monitor", "--help"], capture_output=True,
                         text=True, cwd=_SRC, timeout=60,
                         env={**os.environ, "XDG_STATE_HOME": str(tmp_path / "state")})
    assert out.returncode == 0 and "localagents monitor" in out.stdout


# --- the reviews of the build (DeepSeek, then Hy4.1-flash, 2026-12-30) --------------------------


def test_born_is_the_same_for_a_process_and_differs_between_two():
    one = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    time.sleep(0.05)  # a tick apart, whatever the clock rate
    two = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert record.born(one.pid) is not None
        assert record.born(one.pid) == record.born(one.pid) and record.born(one.pid) != record.born(two.pid)
    finally:
        for p in (one, two):
            p.kill()
            p.wait()
    assert record.born(2 ** 22 + 12345) is None  # no such process


def test_a_record_carries_the_mark_of_the_process_that_wrote_it():
    record.write(8765, "127.0.0.1", [])
    assert record.read(8765)["born"] == record.born(os.getpid())


def test_a_process_with_the_words_is_the_monitor_only_with_the_records_mark():
    """Review probe 1(c): the command line alone let a stop signal a process that only carries the
    two words. Second review: a clock compared against the record's time failed open on a ps it
    could not read, and dropped a live monitor's record after a clock step. The mark is the
    kernel's start tick: it reads no clock, and a mark that cannot be read is not a match."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "localagents", "monitor"])
    try:
        assert record.is_monitor(proc.pid) is True                             # the words alone
        assert record.is_monitor(proc.pid, record.born(proc.pid)) is True      # and its own mark
        assert record.is_monitor(proc.pid, record.born(os.getpid())) is False  # another process's
        assert record.is_monitor(proc.pid, "tick 0") is False
    finally:
        proc.kill()
        proc.wait()


def test_a_mark_that_cannot_be_read_now_is_not_a_match(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "localagents", "monitor"])
    try:
        mark = record.born(proc.pid)
        monkeypatch.setattr(record, "born", lambda pid: None)
        assert record.is_monitor(proc.pid, mark) is False
        assert record.is_monitor(proc.pid) is True
    finally:
        proc.kill()
        proc.wait()
