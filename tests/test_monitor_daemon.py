"""``localagents monitor start | stop | restart | status`` (monitor/daemon.py), driven as the
operator drives it: one command per call, each its own process, over a port, a state directory, a
database and a config of the test's own. The config names the port too, so a command run without
``--port`` still finds this test's monitor and never the default port's."""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from localagents.monitor import daemon, record

GONE = 2 ** 22 + 12345  # above the default pid_max: no process has it


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Mon:
    def __init__(self, tmp_path):
        self.port = _free_port()
        self.state = tmp_path / "state"
        self.cwd = tmp_path / "here"
        self.cwd.mkdir()
        self.cfg = tmp_path / "models.yaml"
        self.cfg.write_text(f"monitor:\n  port: {self.port}\n")
        self.opened = tmp_path / "opened"
        browser = tmp_path / "browser"
        browser.write_text(f'#!/bin/sh\necho "$1" >> {self.opened}\n')
        browser.chmod(0o755)
        self.env = {**os.environ, "XDG_STATE_HOME": str(self.state), "LOCALAGENTS_DB": str(tmp_path / "x.db"),
                    "LOCALAGENTS_CONFIG": str(self.cfg), "BROWSER": str(browser)}

    def cli(self, *args, cwd=None, env=None):
        # -P: this process must not import from the directory the command is run in either
        return subprocess.run([sys.executable, "-P", "-m", "localagents", "monitor", *args], capture_output=True,
                              text=True, cwd=cwd or self.cwd, env={**self.env, **(env or {})}, timeout=60)

    def run(self, verb, *flags, default_flags=True, **kw):
        """The verb on this test's port. A start (or restart) also gets --no-collect, so nothing is
        probed; ``default_flags=False`` passes only what the test names."""
        base = []
        if default_flags:
            base = ["--port", str(self.port)] + (["--no-collect"] if verb in ("start", "restart") else [])
        return self.cli(verb, *base, *flags, **kw)

    def patched_start(self, patch):
        """``start`` on this test's port in a process where ``patch`` ran first."""
        code = (f"import sys; from localagents.monitor import daemon, serve; {patch}; "
                f"daemon.main(['start', '--port', '{self.port}', '--no-collect'])")
        return subprocess.run([sys.executable, "-P", "-c", code], capture_output=True, text=True, cwd=self.cwd,
                              env=self.env, timeout=60)

    @property
    def log(self):
        return self.state / "localagents" / f"monitor-{self.port}.log"

    def _in_state(self, call):
        with pytest.MonkeyPatch.context() as m:
            m.setenv("XDG_STATE_HOME", str(self.state))
            return call()

    def record(self):
        return self._in_state(lambda: record.read(self.port))

    def write_record(self, pid, argv=(), **fields):
        """The record ``pid`` would have written (its own mark), with ``fields`` laid over it."""
        def put():
            path = record.write(self.port, "127.0.0.1", list(argv))
            body = {**json.loads(path.read_text()), "pid": pid, "born": record.born(pid), "cwd": str(self.cwd), **fields}
            path.write_text(json.dumps(body))
        self._in_state(put)

    def drop_record(self):
        self._in_state(lambda: record.record_path(self.port).unlink())

    def pids(self):
        """Every monitor started here: by the test's port on its command line, recorded or not, and
        by any record in the test's state directory, whatever its port."""
        out = subprocess.run(["pgrep", "-f", f"localagents monitor .*--port {self.port}"], capture_output=True, text=True)
        return ({int(p) for p in out.stdout.split()}
                | {json.loads(p.read_text())["pid"] for p in self.state.glob("localagents/monitor-*.json")})

    def cleanup(self):
        for pid in self.pids():
            if record.is_monitor(pid):
                os.kill(pid, signal.SIGKILL)


@pytest.fixture
def mon(tmp_path):
    m = Mon(tmp_path)
    try:
        yield m
    finally:
        m.cleanup()


def _wait_for(ready, seconds=30):
    deadline = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < deadline, f"not ready within {seconds} s"
        time.sleep(0.05)


def _one_sentence(out):
    assert "Traceback" not in out.stderr and out.stderr.count("\n") == 1, out.stderr
    return True


# --- start, status, stop ------------------------------------------------------------------------


def test_start_then_status_then_stop(mon):
    out = mon.run("start")
    assert out.returncode == 0 and f"started at http://127.0.0.1:{mon.port}/" in out.stdout, out.stderr
    pid = mon.record()["pid"]
    assert f"pid {pid}" in out.stdout and str(mon.log) in out.stdout
    assert "--no-open" in mon.record()["argv"]  # a detached start opens no browser
    st = mon.run("status")
    assert st.returncode == 0 and st.stdout.startswith(f"running · pid {pid} · http://127.0.0.1:{mon.port}/ · since 2")
    assert f"flags --port {mon.port} --no-collect --no-open" in st.stdout
    sp = mon.run("stop")
    assert sp.returncode == 0 and f"stopped (pid {pid})" in sp.stdout
    assert mon.record() is None and not record.is_monitor(pid)
    st = mon.run("status")
    assert st.returncode == 1 and st.stdout == "stopped\n"
    assert not mon.opened.exists()


def test_the_started_monitor_is_in_its_own_session(mon):
    mon.run("start")
    pid = mon.record()["pid"]
    assert os.getsid(pid) == pid and os.getsid(pid) != os.getsid(0)


def test_start_twice_says_already_running_and_keeps_the_first(mon):
    mon.run("start")
    pid = mon.record()["pid"]
    again = mon.run("start")
    assert again.returncode == 0 and "already running" in again.stdout and mon.record()["pid"] == pid
    assert not mon.opened.exists()


def test_start_with_open_opens_the_page_and_records_neither_flag(mon):
    mon.run("start", "--open")
    argv = mon.record()["argv"]
    assert "--no-open" not in argv and "--open" not in argv
    _wait_for(mon.opened.exists)
    assert mon.opened.read_text() == f"http://127.0.0.1:{mon.port}/\n"


def test_start_with_open_on_a_running_monitor_opens_its_page(mon):
    mon.run("start")
    out = mon.run("start", "--open")
    assert out.returncode == 0 and "already running" in out.stdout
    assert mon.opened.read_text() == f"http://127.0.0.1:{mon.port}/\n"


def test_start_does_not_import_from_the_directory_it_is_run_in(mon):
    (mon.cwd / "localagents.py").write_text("raise SystemExit('the wrong package')\n")
    out = mon.run("start")
    assert out.returncode == 0, out.stderr


def test_start_on_a_port_something_else_holds_reports_the_log_line(mon):
    with socket.socket() as s:
        s.bind(("127.0.0.1", mon.port))
        s.listen()
        out = mon.run("start")
    assert out.returncode == 2 and "exited at once (status 2)" in out.stderr
    assert f"port {mon.port} is already in use" in out.stderr and mon.record() is None


def test_start_reports_the_database_it_cannot_open(mon):
    out = mon.run("start", "--db", str(mon.state))  # a directory
    assert out.returncode == 2 and f"cannot open {mon.state}" in out.stderr and str(mon.log) in out.stderr


def test_start_does_not_explain_a_silent_death_by_an_older_runs_log(mon):
    mon.log.parent.mkdir(parents=True)
    mon.log.write_text("an older run's last line\n")
    out = mon.patched_start("sys.executable = '/bin/false'")
    assert out.returncode == 1 and "exited at once (status 1): it said nothing" in out.stderr
    assert mon.log.read_text() == "an older run's last line\n"


def test_start_does_not_claim_a_monitor_that_took_the_port_meanwhile(mon):
    """Two starts at once: the page answers and it is the other one's, while this child is on its
    way to "port in use". The answer alone would report a start, with a pid about to end."""
    mon.write_record(pid=GONE)
    with socket.socket() as s:
        s.bind(("127.0.0.1", mon.port))
        s.listen()
        out = mon.patched_start("answers = iter([False]); serve.already_serving = lambda *a: next(answers, True)")
    assert out.returncode == 2 and "already in use" in out.stderr and out.stdout == ""


def test_start_that_reaches_the_ceiling_leaves_the_monitor_running(mon):
    out = mon.patched_start("daemon.START_WAIT_S = 0.0")
    assert out.returncode == 1 and "still starting" in out.stderr and str(mon.log) in out.stderr
    pid = int(re.search(r"pid (\d+)", out.stderr)[1])
    _wait_for(mon.record)
    assert mon.record()["pid"] == pid and record.is_monitor(pid)


def test_start_with_an_unwritable_log_is_one_sentence_and_exit_2(mon):
    mon.log.mkdir(parents=True)  # open() fails on a directory, whoever runs the test
    out = mon.run("start")
    assert out.returncode == 2 and _one_sentence(out) and str(mon.log) in out.stderr
    assert mon.pids() == set()


def test_start_with_no_state_directory_to_write_is_one_sentence_and_exit_2(mon):
    mon.state.write_text("a file, where the directory should go")
    out = mon.run("start")
    assert out.returncode == 2 and _one_sentence(out) and mon.pids() == set()


# --- stop ---------------------------------------------------------------------------------------


def test_stop_with_nothing_recorded_exits_0(mon):
    out = mon.run("stop")
    assert out.returncode == 0 and "nothing recorded" in out.stdout


def test_stop_stops_a_foreground_monitor(mon):
    """The server writes the record, so it does not matter who started it."""
    proc = subprocess.Popen([sys.executable, "-P", "-m", "localagents", "monitor", "--port", str(mon.port),
                             "--no-collect", "--no-open"], cwd=mon.cwd, env=mon.env, stdout=subprocess.DEVNULL)
    try:
        _wait_for(mon.record)
        out = mon.run("stop")
        assert out.returncode == 0 and f"stopped (pid {proc.pid})" in out.stdout
        assert proc.wait(timeout=5) == 0 and mon.record() is None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_stop_removes_a_record_whose_pid_is_gone(mon):
    mon.write_record(pid=GONE)
    out = mon.run("stop")
    assert out.returncode == 0 and "was not running" in out.stdout and mon.record() is None


def test_stop_never_signals_a_pid_that_is_not_a_monitor(mon):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        mon.write_record(pid=sleeper.pid)
        out = mon.run("stop")
        assert out.returncode == 0 and mon.record() is None
        with pytest.raises(subprocess.TimeoutExpired):
            sleeper.wait(timeout=0.5)
    finally:
        sleeper.kill()
        sleeper.wait()


def test_stop_never_signals_a_process_that_took_the_pid_after_the_record(mon):
    """Review probe 1(c): a process whose command line carries the two words, on a pid a dead
    monitor's record still names. It is not the process that wrote the record (another start
    mark), so it is not that monitor: stop drops the record and leaves the process alone."""
    lookalike = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "localagents", "monitor"])
    try:
        mon.write_record(pid=lookalike.pid, born="tick 1")
        for verb in ("status", "stop"):
            out = mon.run(verb)
            assert "running" not in out.stdout.split(" ")[0], (verb, out.stdout)
        assert out.returncode == 0 and "was not running" in out.stdout and mon.record() is None
        with pytest.raises(subprocess.TimeoutExpired):
            lookalike.wait(timeout=0.5)
    finally:
        lookalike.kill()
        lookalike.wait()


def _has_ipv6_loopback():
    try:
        with socket.socket(socket.AF_INET6) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _has_ipv6_loopback(), reason="this box has no ::1")
def test_a_monitor_on_the_ipv6_wildcard_without_a_record_is_not_reported_stopped(mon):
    """Review of the build: stop and status take no --host, so with no record they asked
    127.0.0.1 alone, and a monitor bound to ``::`` (IPv6-only) read as stopped while it ran."""
    mon.run("start", "--host", "::")
    pid = mon.record()["pid"]
    mon.drop_record()
    st = mon.run("status")
    assert st.returncode == 0 and st.stdout.startswith("running") and "no record" in st.stdout
    sp = mon.run("stop")
    assert sp.returncode == 1 and "no record" in sp.stderr and sp.stdout == ""
    assert record.is_monitor(pid)


def test_restart_onto_a_database_that_cannot_open_stops_nothing(mon, tmp_path):
    """Review probe 2(e4): restart stopped the running monitor and only then found that the new
    flags name a database that cannot be opened, leaving none. What a start can know is wrong is
    asked before the stop."""
    mon.run("start")
    pid = mon.record()["pid"]
    out = mon.run("restart", "--db", str(tmp_path))  # a directory
    assert out.returncode == 2 and "cannot open" in out.stderr and "stopped" not in out.stdout
    assert mon.record()["pid"] == pid and record.is_monitor(pid)
    assert mon.run("status").returncode == 0


def test_a_record_that_names_another_process_is_kept_while_a_monitor_answers(mon):
    """Third review, probe 1(e): with a record whose mark is not the live monitor's, stop did not
    signal it (right) but deleted the record and said there was none. The record goes only when
    nothing answers on the port, and the sentence says what is the case."""
    mon.run("start")
    rec = mon.record()
    mon.write_record(pid=rec["pid"], argv=rec["argv"], born="tick 1")
    sp = mon.run("stop")
    assert sp.returncode == 1 and f"names pid {rec['pid']}" in sp.stderr and "has no record" not in sp.stderr
    assert mon.record()["pid"] == rec["pid"] and record.is_monitor(rec["pid"])
    st = mon.run("status")
    assert st.returncode == 0 and st.stdout.startswith("running") and f"names pid {rec['pid']}" in st.stdout
    assert mon.run("restart").returncode == 1 and record.is_monitor(rec["pid"])


def test_a_clock_step_does_not_cost_a_live_monitor_its_record(mon):
    """Second review, probe 1(c): with the record's time an hour off (what a stepped clock looks
    like), stop dropped a live monitor's record and left it running. No clock is read now."""
    mon.run("start")
    rec = mon.record()
    mon.write_record(pid=rec["pid"], argv=rec["argv"], started=rec["started"] - 3600)
    st = mon.run("status")
    assert st.returncode == 0 and st.stdout.startswith(f"running · pid {rec['pid']}")
    sp = mon.run("stop")
    assert sp.returncode == 0 and f"stopped (pid {rec['pid']})" in sp.stdout and not record.is_monitor(rec["pid"])


@pytest.mark.parametrize("flags,said", [(("--host", "nosuchhost.invalid"), "cannot bind"),
                                        (("--host", "203.0.113.1"), "cannot bind"),  # TEST-NET-3: resolves, not ours
                                        ((), "monitor-")],
                         ids=["a-host-that-is-no-address", "an-address-that-is-not-this-machines",
                              "a-log-that-cannot-be-opened"])
def test_restart_onto_what_cannot_start_stops_nothing(mon, flags, said):
    """Second review, probe 2(d): restart stopped the monitor and only then met a host that does
    not resolve, or a log file it could not open."""
    mon.run("start")
    pid = mon.record()["pid"]
    if not flags:
        mon.log.unlink()
        mon.log.mkdir()
    out = mon.run("restart", *flags)
    assert out.returncode == 2 and said in out.stderr and "stopped" not in out.stdout, (out.stdout, out.stderr)
    assert mon.record()["pid"] == pid and record.is_monitor(pid)


def test_a_monitor_without_a_record_is_not_reported_stopped(mon):
    """One started by a version before the record, or under another state directory: stop cannot
    find its pid and must not claim it is down, and a restart must not pass for one."""
    mon.run("start")
    pid = mon.record()["pid"]
    mon.drop_record()
    for verb in ("stop", "restart"):
        out = mon.run(verb)
        assert out.returncode == 1 and "no record" in out.stderr and out.stdout == "", verb
    st = mon.run("status")
    assert st.returncode == 0 and st.stdout.startswith("running") and "no record" in st.stdout
    assert record.is_monitor(pid)


def test_without_ps_nothing_is_reported_stopped(mon, tmp_path):
    mon.run("start")
    pid = mon.record()["pid"]
    (tmp_path / "bin").mkdir()
    for verb in ("stop", "restart", "status"):
        out = mon.run(verb, env={"PATH": str(tmp_path / "bin")})
        assert out.returncode == 2 and _one_sentence(out) and "'ps'" in out.stderr, verb
    assert mon.record()["pid"] == pid and record.is_monitor(pid)


def test_stop_and_status_refuse_other_flags(mon):
    for verb, *flags in (("stop", "--no-collect"), ("status", "--host", "0.0.0.0"), ("stop", "--host", "127.0.0.1")):
        out = mon.run(verb, *flags, default_flags=False)
        assert out.returncode == 2 and _one_sentence(out) and "--port and --config" in out.stderr


def test_status_leaves_a_stale_record_alone(mon):
    mon.write_record(pid=GONE)
    out = mon.run("status")
    assert out.returncode == 1 and out.stdout == "stopped\n" and mon.record()["pid"] == GONE


# --- restart ------------------------------------------------------------------------------------


@pytest.mark.parametrize("by_port", [True, False])
def test_restart_reuses_the_recorded_flags(mon, by_port):
    mon.run("start")
    first = mon.record()
    out = mon.run("restart", *(["--port", str(mon.port)] if by_port else []), default_flags=False)
    assert out.returncode == 0, out.stderr
    second = mon.record()
    assert second["pid"] != first["pid"] and second["argv"] == first["argv"]
    assert not record.is_monitor(first["pid"])


def test_restart_with_flags_replaces_the_recorded_ones(mon):
    mon.run("start", "--host", "localhost")
    assert mon.run("restart").returncode == 0
    assert "localhost" not in mon.record()["argv"] and mon.record()["host"] == "127.0.0.1"


def test_restart_with_a_flag_at_its_default_value_still_replaces(mon):
    """``--host 127.0.0.1`` takes a monitor back off the network: it is given, whatever its value."""
    mon.run("start", "--host", "0.0.0.0")
    out = mon.run("restart", "--host", "127.0.0.1", "--no-collect", default_flags=False)
    assert out.returncode == 0 and mon.record()["host"] == "127.0.0.1"


def test_restart_with_another_config_uses_it(mon, tmp_path):
    """Only ``--port`` alone counts as "no flags": a --config that was given is not dropped."""
    mon.run("start")
    other = tmp_path / "other.yaml"
    other.write_text(f"monitor:\n  port: {mon.port}\n")
    out = mon.run("restart", "--config", str(other), default_flags=False)
    assert out.returncode == 0 and mon.record()["argv"] == ["--config", str(other), "--no-open"]


def test_restart_from_another_directory_reads_the_same_files(mon, tmp_path):
    """The recorded flags mean what they meant where the monitor was started."""
    (mon.cwd / "mine.yaml").write_text(f"monitor:\n  port: {mon.port}\n")
    mon.run("start", "--config", "mine.yaml", "--db", "mine.db")
    first = mon.record()
    out = mon.run("restart", default_flags=False, cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    second = mon.record()
    assert (second["argv"], second["cwd"]) == (first["argv"], first["cwd"]) and second["pid"] != first["pid"]
    assert not (tmp_path / "mine.db").exists()


def test_restart_by_port_comes_back_on_that_port(mon):
    """The port was the config's, and the config has changed since."""
    mon.run("start", "--no-collect", default_flags=False)
    pid = mon.record()["pid"]
    mon.cfg.write_text(f"monitor:\n  port: {_free_port()}\n")
    out = mon.run("restart", "--port", str(mon.port), default_flags=False)
    assert out.returncode == 0 and f":{mon.port}/" in out.stdout
    assert mon.record()["pid"] != pid and "--no-collect" in mon.record()["argv"]


def test_restart_whose_directory_is_gone_stops_nothing(mon):
    mon.run("start")
    pid = mon.record()["pid"]
    mon.cwd.rmdir()
    out = mon.run("restart", "--port", str(mon.port), default_flags=False, cwd=mon.state)
    assert out.returncode == 2 and _one_sentence(out) and str(mon.cwd) in out.stderr
    assert mon.record()["pid"] == pid and record.is_monitor(pid)


def test_restart_with_nothing_running_starts(mon):
    out = mon.run("restart")
    assert out.returncode == 0 and mon.record() is not None


def test_restart_after_a_crash_reuses_the_flags_it_left(mon):
    mon.write_record(pid=GONE, argv=["--port", str(mon.port), "--no-collect"])
    out = mon.run("restart", default_flags=False)
    assert out.returncode == 0 and mon.record()["argv"] == ["--port", str(mon.port), "--no-collect", "--no-open"]


def test_restart_does_not_start_when_stop_fails(mon):
    # a process that looks like a monitor and ignores SIGTERM; it says when it does
    stubborn = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                                 "print('ready', flush=True); time.sleep(60)", "localagents", "monitor"],
                                stdout=subprocess.PIPE, text=True)
    try:
        assert stubborn.stdout.readline() == "ready\n"
        mon.write_record(pid=stubborn.pid)
        out = mon.run("restart")
        assert out.returncode == 1 and f"pid {stubborn.pid} still running" in out.stderr
        assert mon.record()["pid"] == stubborn.pid  # record kept, nothing new started
        # no child was started: the log restart opened before the stop (to know it can) is empty
        assert mon.log.read_bytes() == b"" and stubborn.poll() is None
    finally:
        stubborn.kill()
        stubborn.wait()
        stubborn.stdout.close()


# --- the command line ---------------------------------------------------------------------------


@pytest.mark.parametrize("text, said", [('monitor:\n  port: "8765"\n', "monitor: port must be an int"),
                                        ("monitor: [\n", "expected the node content")])
def test_a_broken_config_is_one_sentence_and_exit_2(mon, text, said):
    mon.cfg.write_text(text)
    for verb in daemon.VERBS:
        out = mon.run(verb, default_flags=False)
        assert out.returncode == 2 and _one_sentence(out) and said in out.stderr, verb


def test_the_bare_command_still_parses_its_flags_itself(mon):
    out = mon.cli("--help")
    assert out.returncode == 0 and "--no-collect" in out.stdout
    for verb in daemon.VERBS:
        assert verb in out.stdout
    assert mon.cli("begin").returncode == 2  # not a verb: an argument the monitor does not have


def test_the_verbs_do_not_load_the_web_server():
    code = "import sys, localagents.monitor.daemon; print(sorted({'uvicorn', 'starlette'} & set(sys.modules)))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout == "[]\n", out.stderr
