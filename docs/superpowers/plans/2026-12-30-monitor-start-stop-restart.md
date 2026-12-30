# Monitor start / stop / restart / status Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `localagents monitor start | stop | restart | status` run and manage the monitor as a process detached from the terminal.

**Architecture:** The serving process writes a small JSON record of itself (pid, host, port, argv, start time) per port in the state dir and removes it on exit. A new stdlib-only module spawns the ordinary foreground command as a detached child, waits for the page to answer, and finds a running monitor through the record to stop it. Bare `localagents monitor` is unchanged.

**Tech Stack:** Python stdlib (`subprocess`, `signal`, `json`, `os`), the existing `monitor/serve.py`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-30-monitor-start-stop-restart-design.md`

## Global Constraints

- Bare `localagents monitor [flags]` stays a foreground process that opens a browser unless `--no-open`.
- A detached start opens no browser unless `--open`.
- Stop never sends SIGKILL and never signals a pid that is not a localagents monitor.
- No shutdown route on the page.
- One owner per fact: the record is read and written only through `monitor/record.py`; the port is resolved only through `serve.settings_and_port`; "is our monitor answering" is only `serve.already_serving`.
- The MCP server and `localagents statusline` must still never import the monitor package (existing static guard in `tests/test_server.py`).
- Every test uses a state dir of its own (`XDG_STATE_HOME` under `tmp_path`; the autouse fixture in `tests/conftest.py` sets it in-process, subprocess tests pass it in `env` as `tests/test_monitor_app.py::_env` does). Every test that starts a monitor stops it in a `finally` or finalizer, by the pid it started.
- Run tests with `uv run pytest -q <file>`; the whole suite with `uv run pytest -q` before the last commit.
- POSIX only (Linux, macOS).

## Review Focus

1. A record file that is empty, half-written or not JSON: every reader treats it as "no record", none raises. (Task 1)
2. An old monitor exiting late must not delete the record a new monitor on the same port just wrote: removal is conditional on the pid. (Task 1)
3. `stop` or `status` with a broken `models.yaml`: one sentence on stderr and exit 2, as the foreground command does, no traceback. (Task 3)
4. `start` when the log file cannot be opened (state dir not writable): one sentence on stderr, exit 2, nothing spawned. (Task 3)
5. `restart` when stop fails (the process ignores SIGTERM for 10 s): exits non-zero and does not start a second monitor. (Task 3)

---

### Task 1: The record module and `python -m localagents`

**Files:**
- Create: `src/localagents/monitor/record.py`
- Create: `src/localagents/__main__.py`
- Test: `tests/test_monitor_record.py`

**Interfaces:**
- Produces, in `localagents.monitor.record` (stdlib and `..paths.state_dir` only):
  - `record_path(port: int) -> Path` : `state_dir() / f"monitor-{port}.json"`
  - `log_path(port: int) -> Path` : `state_dir() / f"monitor-{port}.log"`
  - `write(port: int, host: str, argv: list[str]) -> Path` : writes `{"pid": os.getpid(), "host": host, "port": port, "argv": argv, "started": time.time()}` to a temp file in the same directory, then `os.replace`.
  - `read(port: int) -> dict | None` : the record, or `None` when the file is missing, unreadable, not a JSON object, or lacks an int `pid`.
  - `remove(port: int, pid: int) -> bool` : deletes the file only when `read(port)` has that pid; returns whether it deleted.
  - `is_monitor(pid: int) -> bool` : true when `ps -o args= -p <pid>` exits 0 and its output contains both `localagents` and `monitor`. Any failure to run `ps` is `False`.
- Produces: `python -m localagents ...` behaves as the `localagents` script (`__main__.py` calls `localagents.main()`).

- [ ] **Step 1: Write the failing tests** in `tests/test_monitor_record.py`:

```python
def test_write_then_read_round_trips(): 
    p = record.write(8765, "127.0.0.1", ["--no-collect"])
    assert p == record.record_path(8765) and p.name == "monitor-8765.json"
    r = record.read(8765)
    assert r["pid"] == os.getpid() and r["host"] == "127.0.0.1" and r["port"] == 8765
    assert r["argv"] == ["--no-collect"] and isinstance(r["started"], float)

def test_read_is_none_for_a_missing_file():
    assert record.read(1) is None

@pytest.mark.parametrize("text", ["", "{", "[]", '{"pid": "7"}', '{"host": "x"}'])
def test_read_is_none_for_a_damaged_file(text):
    record.record_path(8765).write_text(text)
    assert record.read(8765) is None

def test_remove_only_deletes_the_named_pid():
    record.write(8765, "127.0.0.1", [])
    assert record.remove(8765, os.getpid() + 1) is False and record.read(8765) is not None
    assert record.remove(8765, os.getpid()) is True and record.read(8765) is None
    assert record.remove(8765, os.getpid()) is False  # already gone: no error

def test_two_ports_do_not_collide():
    record.write(8765, "127.0.0.1", []); record.write(9000, "127.0.0.1", ["--port", "9000"])
    assert record.read(8765)["argv"] == [] and record.read(9000)["argv"] == ["--port", "9000"]

def test_is_monitor_is_false_for_this_test_process_and_for_no_process():
    assert record.is_monitor(os.getpid()) is False      # pytest is not a monitor
    assert record.is_monitor(2 ** 22 + 12345) is False  # above the default pid_max

def test_is_monitor_is_true_for_a_process_whose_command_line_says_so():
    # a sleeper whose argv carries the two words, the shape `python -m localagents monitor` has
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "localagents", "monitor"])
    try: assert record.is_monitor(proc.pid) is True
    finally: proc.kill(); proc.wait()

def test_python_dash_m_runs_the_cli(tmp_path):
    out = subprocess.run([sys.executable, "-m", "localagents", "monitor", "--help"], capture_output=True,
                         text=True, cwd=_SRC, timeout=60,
                         env={**os.environ, "XDG_STATE_HOME": str(tmp_path / "state")})
    assert out.returncode == 0 and "localagents monitor" in out.stdout
```

(`_SRC` is the repo's `src` directory, defined as in `tests/test_monitor_app.py`.)

- [ ] **Step 2: Run them, expect failure.** `uv run pytest -q tests/test_monitor_record.py` : FAIL, `No module named localagents.monitor.record`.
- [ ] **Step 3: Implement `record.py` and `__main__.py`** to the signatures above.
- [ ] **Step 4: Run them, expect pass.** Same command: all pass. Also `uv run pytest -q tests/test_server.py` (the import guard) passes.
- [ ] **Step 5: Commit** the three files: `monitor: a per-port record of the running process; python -m localagents`.

---

### Task 2: The server writes its record; `--open`; one port resolver

**Files:**
- Modify: `src/localagents/monitor/serve.py`
- Test: `tests/test_monitor_app.py` (beside the existing "item 4: the command" tests)

**Interfaces:**
- Consumes: `record.write`, `record.remove` (Task 1).
- Produces, in `localagents.monitor.serve`:
  - `parse_args` accepts `--open` (store_true, dest `open_`), mutually exclusive with `--no-open`. In the foreground command it changes nothing (the page opens unless `--no-open`); it exists so `start` can accept it.
  - `settings_and_port(a: argparse.Namespace) -> tuple[Path, MonitorSettings, int]` : the config path, the loaded settings, and the port (`a.port`, else `settings.port`). A bad `monitor:` section prints the existing sentence and `sys.exit(2)`. `main` calls it instead of resolving inline.
  - `serve(..., argv: list[str] | None = None)` : when `argv` is not `None`, calls `record.write(port, host, argv)` once `server.started` is true and `record.remove(port, os.getpid())` in its `finally`. `main` passes its own `argv`. With `None`, no record (existing callers unchanged).

- [ ] **Step 1: Write the failing tests:**

```python
def test_a_running_monitor_writes_its_record_and_removes_it_on_sigterm(tmp_path):
    port = _free_port()
    flags = ["--port", str(port), "--no-collect", "--no-open"]
    cfg = write_config(tmp_path / "models.yaml", "")
    env = _env(tmp_path, tmp_path / "x.db", cfg)
    rec = tmp_path / "state" / "localagents" / f"monitor-{port}.json"
    proc = subprocess.Popen([sys.executable, "-m", "localagents", "monitor", *flags], cwd=_SRC, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        _wait_for(lambda: rec.exists(), 30)          # poll helper: raises on timeout or if proc exited
        body = json.loads(rec.read_text())
        assert body["pid"] == proc.pid and body["port"] == port and body["host"] == "127.0.0.1"
        assert body["argv"] == flags
        assert serve_mod.already_serving("127.0.0.1", port)   # written only once it serves
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0
        assert not rec.exists()
    finally:
        if proc.poll() is None: proc.kill(); proc.wait()

def test_open_and_no_open_together_exit_2(tmp_path):
    out = subprocess.run([sys.executable, "-c", _cli(["--open", "--no-open"])], capture_output=True, text=True,
                         cwd=_SRC, env=_env(tmp_path, tmp_path / "x.db", tmp_path / "models.yaml"), timeout=60)
    assert out.returncode == 2

def test_settings_and_port_prefers_the_flag(tmp_path):
    cfg = write_config(tmp_path / "models.yaml", "monitor:\n  port: 9001\n")
    assert serve_mod.settings_and_port(serve_mod.parse_args(["--config", str(cfg)]))[2] == 9001
    assert serve_mod.settings_and_port(serve_mod.parse_args(["--config", str(cfg), "--port", "9002"]))[2] == 9002
```

- [ ] **Step 2: Run them, expect failure.** `uv run pytest -q tests/test_monitor_app.py -k "record or open_and_no_open or settings_and_port"` : FAIL.
- [ ] **Step 3: Implement** the three changes in `serve.py`. The record write is a small task alongside `opener()` that waits on `server.started` the same way.
- [ ] **Step 4: Run them, expect pass**, then `uv run pytest -q tests/test_monitor_app.py tests/test_monitor_es5.py` : all pass (the existing bare `serve()` callers write no record).
- [ ] **Step 5: Commit:** `monitor: the serving process records itself per port; --open; one port resolver`.

---

### Task 3: `start`, `stop`, `restart`, `status`

**Files:**
- Create: `src/localagents/monitor/daemon.py`
- Modify: `src/localagents/monitor/serve.py` (`main` hands off when `argv[:1]` is one of the four verbs, before `parse_args`)
- Test: `tests/test_monitor_daemon.py`

**Interfaces:**
- Consumes: `record.*` (Task 1); `serve.parse_args`, `serve.settings_and_port`, `serve.already_serving`, `serve.browse_url` (Task 2).
- Produces, in `localagents.monitor.daemon` (no uvicorn or starlette import):
  - `VERBS = ("start", "stop", "restart", "status")`
  - `START_WAIT_S = 30.0`, `STOP_WAIT_S = 10.0`, `POLL_S = 0.1`
  - `main(argv: list[str]) -> None` : `argv[0]` is the verb; exits with the verb function's return value.
  - `start(flags: list[str]) -> int`, `stop(flags: list[str]) -> int`, `restart(flags: list[str]) -> int`, `status(flags: list[str]) -> int`

**Behaviour (values from the spec):**

- All four parse `flags` with `serve.parse_args` and resolve the port with `serve.settings_and_port`. `stop` and `status` refuse any flag other than `--port` and `--config` (one sentence, exit 2).
- `start`: if `already_serving(host, port)`: print `localagents monitor: already running at <url>` and return 0. Otherwise open `record.log_path(port)` for append (an `OSError` is one sentence on stderr, return 2), and spawn `[sys.executable, "-m", "localagents", "monitor", *child_flags]` with `start_new_session=True`, stdin `/dev/null`, stdout and stderr to the log. `child_flags` is `flags` with `--open` removed, plus `--no-open` unless `--open` was given or `--no-open` is already there. Then poll every `POLL_S` up to `START_WAIT_S`:
  - child exited: stderr `localagents monitor: exited at once (status <rc>): <last log line>`; return `rc`, or 1 when `rc` is 0.
  - `already_serving` true: stdout `localagents monitor: started at <url> · pid <pid> · log <path>`; return 0.
  - ceiling reached: stderr says it is still starting and names the log; return 1; the child is left running.
- `stop`: `rec = record.read(port)`. `None`: print `localagents monitor: stopped (nothing recorded for port <port>)`, return 0. `not record.is_monitor(rec["pid"])`: `record.remove(port, rec["pid"])`, print `stopped (pid <pid> was not running; record removed)`, return 0. Otherwise `os.kill(pid, SIGTERM)` and poll `is_monitor(pid)` up to `STOP_WAIT_S`; gone: remove the record if still there, print `stopped (pid <pid>)`, return 0; still there: stderr `pid <pid> still running 10 s after SIGTERM; record kept`, return 1.
- `restart`: read the record first. Run `stop` for the port; a non-zero return is returned at once. Then `start(rec["argv"])` when a record existed and the given flags set nothing but `--port`/`--config`; else `start(flags)`.
- `status`: record present and `is_monitor(pid)`: print `running · pid <pid> · <url> · since <local ISO time, seconds> · flags <argv joined, or "(none)">`, return 0. Otherwise print `stopped`, return 1. It never modifies the record.

- [ ] **Step 1: Write the failing tests** in `tests/test_monitor_daemon.py`. All drive the CLI as a subprocess (`[sys.executable, "-m", "localagents", "monitor", verb, ...]`, `cwd=_SRC`, env as `_env`), through a helper `run(verb, *flags) -> CompletedProcess`, and a fixture that, on teardown, reads the record for the test's port and kills that pid if alive. Each test uses `--port <free port> --no-collect`.

```python
def test_start_then_status_then_stop(mon):                 # mon: port, run(), record()
    out = mon.run("start")
    assert out.returncode == 0 and f"started at http://127.0.0.1:{mon.port}/" in out.stdout
    pid = mon.record()["pid"]
    assert f"pid {pid}" in out.stdout and f"monitor-{mon.port}.log" in out.stdout
    assert "--no-open" in mon.record()["argv"]               # a detached start opens no browser
    st = mon.run("status")
    assert st.returncode == 0 and st.stdout.startswith(f"running · pid {pid}")
    sp = mon.run("stop")
    assert sp.returncode == 0 and f"stopped (pid {pid})" in sp.stdout
    assert mon.record() is None and not record.is_monitor(pid)
    assert mon.run("status").returncode == 1

def test_the_started_monitor_is_in_its_own_session(mon):
    mon.run("start"); pid = mon.record()["pid"]
    assert os.getsid(pid) == pid and os.getsid(pid) != os.getsid(0)

def test_start_twice_says_already_running_and_keeps_the_first(mon):
    mon.run("start"); pid = mon.record()["pid"]
    again = mon.run("start")
    assert again.returncode == 0 and "already running" in again.stdout and mon.record()["pid"] == pid

def test_start_with_open_does_not_pass_no_open(mon):       # BROWSER=true in env: opening is a no-op
    mon.run("start", "--open")
    assert "--no-open" not in mon.record()["argv"] and "--open" not in mon.record()["argv"]

def test_start_on_a_port_something_else_holds_reports_the_log_line(mon):
    with socket.socket() as s:
        s.bind(("127.0.0.1", mon.port)); s.listen()
        out = mon.run("start")
    assert out.returncode == 2 and "exited at once (status 2)" in out.stderr
    assert f"port {mon.port} is already in use" in out.stderr and mon.record() is None

def test_stop_with_nothing_recorded_exits_0(mon):
    out = mon.run("stop"); assert out.returncode == 0 and "nothing recorded" in out.stdout

def test_stop_removes_a_record_whose_pid_is_gone(mon):
    mon.write_record(pid=2 ** 22 + 12345)
    out = mon.run("stop"); assert out.returncode == 0 and "was not running" in out.stdout and mon.record() is None

def test_stop_never_signals_a_pid_that_is_not_a_monitor(mon):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        mon.write_record(pid=sleeper.pid)
        out = mon.run("stop")
        assert out.returncode == 0 and sleeper.poll() is None and mon.record() is None
    finally: sleeper.kill(); sleeper.wait()

def test_stop_and_status_refuse_other_flags(mon):
    assert mon.run("stop", "--no-collect", default_flags=False).returncode == 2
    assert mon.run("status", "--host", "0.0.0.0", default_flags=False).returncode == 2

def test_restart_reuses_the_recorded_flags(mon):
    mon.run("start"); first = mon.record()
    out = mon.run("restart", default_flags=False, port_only=True)   # only --port given
    assert out.returncode == 0
    second = mon.record()
    assert second["pid"] != first["pid"] and second["argv"] == first["argv"]
    assert not record.is_monitor(first["pid"])

def test_restart_with_flags_replaces_the_recorded_ones(mon):
    mon.run("start")
    mon.run("restart", "--host", "localhost")
    assert "localhost" in mon.record()["argv"]

def test_restart_with_nothing_running_starts(mon):
    out = mon.run("restart"); assert out.returncode == 0 and mon.record() is not None

def test_restart_does_not_start_when_stop_fails(mon):
    # a process that looks like a monitor and ignores SIGTERM
    stubborn = subprocess.Popen([sys.executable, "-c",
        "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)", "localagents", "monitor"])
    try:
        time.sleep(0.5); mon.write_record(pid=stubborn.pid)
        out = mon.run("restart")
        assert out.returncode == 1 and "still running" in out.stderr
        assert mon.record()["pid"] == stubborn.pid          # record kept, nothing new started
    finally: stubborn.kill(); stubborn.wait()

def test_a_broken_config_is_one_sentence_and_exit_2(mon):
    mon.cfg.write_text('monitor:\n  port: "8765"\n')
    for verb in ("status", "stop", "start"):
        out = mon.run(verb, default_flags=False)
        assert out.returncode == 2 and "monitor: port must be an int" in out.stderr
        assert "Traceback" not in out.stderr

def test_start_with_an_unwritable_log_is_one_sentence_and_exit_2(mon):
    record.log_path  # the path start opens; make it a directory so open() fails
    (mon.state / "localagents").mkdir(parents=True, exist_ok=True)
    (mon.state / "localagents" / f"monitor-{mon.port}.log").mkdir()
    out = mon.run("start")
    assert out.returncode == 2 and "Traceback" not in out.stderr and mon.record() is None

def test_the_bare_command_still_parses_its_flags_itself(tmp_path):
    # `localagents monitor --help` is the foreground command's help, untouched by the verbs
    out = subprocess.run([sys.executable, "-m", "localagents", "monitor", "--help"], capture_output=True,
                         text=True, cwd=_SRC, env={**os.environ, "XDG_STATE_HOME": str(tmp_path / "s")}, timeout=60)
    assert out.returncode == 0 and "--no-collect" in out.stdout
```

The 10 s wait in `test_restart_does_not_start_when_stop_fails` is real; give the subprocess call a 30 s timeout.

- [ ] **Step 2: Run them, expect failure.** `uv run pytest -q tests/test_monitor_daemon.py` : FAIL (the verbs are unrecognised arguments).
- [ ] **Step 3: Implement `daemon.py`** to the Interfaces and Behaviour blocks, and the hand-off at the top of `serve.main` (`if argv[:1] and argv[0] in daemon.VERBS: daemon.main(argv); return`, with `daemon` imported inside that branch).
- [ ] **Step 4: Run them, expect pass.** Same command. Then `pgrep -af "localagents monitor"` shows no process left from the tests.
- [ ] **Step 5: Commit:** `monitor: start, stop, restart, status as a detached process`.

---

### Task 4: Docs, and the script goes

**Files:**
- Delete: `tools/monitor.sh`
- Modify: `README.md` (the Monitor section, around line 319), `docs/monitor.md` (around line 34), `tools/README.md` (the table row at line 13)
- Leave alone: `docs/EPICS.md` line 1363 (history of the story that added the script; the record is not rewritten)

- [ ] **Step 1: README Monitor section.** Add the four commands to the code block and replace the sentence about `tools/monitor.sh` with prose covering: `start` detaches and returns once the page answers; it opens no browser unless `--open`; `restart` with no flags brings it back as it was started; the log and record live in the state dir, one per port; to reach the page from another machine bind with `--host` and remember the page has no authentication. Follow the README's voice rules (no operator hosts or IPs as examples; no slogan sentences; no bold-labelled inventory).
- [ ] **Step 2: `docs/monitor.md`.** Replace the `tools/monitor.sh` block with the subcommands, their exit codes (`status` 0 running / 1 stopped; `stop` 1 when the process outlives the 10 s wait), and the file names `monitor-<port>.json` and `monitor-<port>.log`.
- [ ] **Step 3: `tools/README.md`.** Remove the `monitor.sh` row.
- [ ] **Step 4: Delete `tools/monitor.sh`** and check nothing else names it: `grep -rn "monitor\.sh" --include=*.md --include=*.py --include=*.sh --include=*.toml . | grep -v docs/EPICS.md | grep -v docs/superpowers` prints nothing.
- [ ] **Step 5: Whole suite.** `uv run pytest -q` : read the summary line; no failures.
- [ ] **Step 6: Live check on the real install** (coordinator, after the merge): `localagents monitor restart` against the operator's running monitor only on their word, since it stops a process this session did not start.
- [ ] **Step 7: Commit:** `Docs: monitor start, stop, restart, status; tools/monitor.sh retired`.
