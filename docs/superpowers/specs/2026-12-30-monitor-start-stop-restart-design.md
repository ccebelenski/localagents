# `localagents monitor start | stop | restart | status`: design

Date: 2026-12-30. Size: a small change (one new module, a few lines in the server, docs).

## Intent

The monitor today needs a terminal held open for as long as it runs. The operator wants to
start it, walk away, and stop or restart it later from any shell, including on a headless VM.
A restart is routine: a running monitor keeps the package it started with, so every landing
needs one.

`tools/monitor.sh` already does most of this, but only from a checkout, without a restart, and
with a blind one-second wait to decide whether the start worked.

## Goals

- `localagents monitor start [monitor flags]` runs the monitor detached from the terminal.
- `localagents monitor stop` stops it; `restart` stops and starts it; `status` says whether it runs.
- Bare `localagents monitor [flags]` stays a foreground process, unchanged.
- Works on a machine with no browser and no display.

## Non-goals

- Start at boot, restart after a crash (a systemd user unit; could come later on top of this).
- Log rotation.
- Windows.

## Anti-goals

- A stop that signals a process that is not a localagents monitor (a recycled pid).
- A start that reports success while the server died on the way up.
- A shutdown route on the page: it has no authentication.

## Approaches

1. **A detached child process (chosen by the operator, 2026-12-30).** `start` launches the
   ordinary foreground command in its own session and waits for it to answer.
2. A systemd user unit wrapped by the subcommands. Adds boot and crash survival, but is
   Linux-only in a public tool and brings a unit file to manage.
3. A `--detach` flag that forks inside the server. Startup failures disappear into the log, and
   it is fiddlier than a child for no gain.

## Design

### The record (one owner: the serving process)

Every monitor, foreground or detached, writes `<state dir>/monitor-<port>.json` once uvicorn has
bound, and removes it on the way out. It holds `pid`, `host`, `port`, `argv` (the flags it was
started with), and `started` (a timestamp). The write is atomic (temp file, rename). A record
left by a dead process is overwritten.

Because the server writes it, `stop`, `restart` and `status` work on a monitor however it was
started, and monitors on two ports do not collide.

### start

1. Resolve the port the way the foreground command does (flag, else the `monitor:` section, else
   8765). If our monitor already answers there, say so and exit 0.
2. Spawn the foreground command as a child in a new session, stdin from `/dev/null`, stdout and
   stderr appended to `<state dir>/monitor-<port>.log`.
3. Wait until the page answers (`already_serving`) or the child exits, with a ceiling long enough
   for a migration and the backfill at start. On success print the URL, the pid and the log path.
   If the child exits first, print the last log line and exit with the child's status. If the
   ceiling passes with the child alive and silent, say so, name the log, exit 1, leave it running.

**The browser.** A detached start does not open a browser; `--open` asks for one. The foreground
command keeps today's behaviour (opens unless `--no-open`). Reason: a background service that
launches a browser is a surprise, and on a headless box Python's launcher can fall back to a
text browser with no terminal to draw on. This is the designer's call, flagged for the operator.

### stop

Read the record for the resolved port. No record: "stopped", exit 0. A record whose pid is not a
running localagents monitor (checked against the process's command line, as the script does):
remove the record, "stopped", exit 0. Otherwise SIGTERM, which the server already turns into a
clean shutdown, and wait up to 10 s. Still alive after that: say so, keep the record, exit 1.
No SIGKILL.

`stop` takes `--port` and `--config` only, to find the record.

### restart

Stop, then start. With no flags it reuses the `argv` from the record, so a monitor started with
`--port 9000 --no-collect` comes back the same way. With flags, those replace the recorded ones
whole. Nothing running: it just starts. A failed stop ends the restart there.

To restart a non-default port with its recorded flags, `--port N` alone selects the record and
counts as "no flags". (Designer's call.)

### status

"running" with pid, URL, start time and flags, exit 0; or "stopped", exit 1.

### Headless use

Nothing new is needed beyond the above: no browser is launched by `start`. To see the page from
another machine the monitor must bind something other than loopback (`--host 0.0.0.0`), and the
page has no authentication; the docs say both in one place.

### What goes away

`tools/monitor.sh` is deleted. README, `docs/monitor.md` and `tools/README.md` point at the
subcommands instead.

### A page open across a restart (added 2026-12-30, on the operator's word)

An open page already reconnects after a restart (its stream retries from 1 s, doubling to 30 s),
but it keeps running the scripts it loaded before. The operator: "a reload on reconnecting would
be a good step to pick up any changed code".

Every snapshot carries the server's `build` (package version plus the checkout's commit,
computed once at the server's start). The page keeps the first build it saw. A later snapshot
naming another build reloads the page before anything is drawn. The reloaded page takes the new
build as its own, so it reloads once. A snapshot with no build neither sets the page's build nor
counts as a change. A restart onto the same code, or a dropped connection, reloads nothing, so
a network blip does not cost the tab its sort, filter or range.

Known limits: any commit on the install's checkout changes the build, so a docs-only commit
also causes one reload at the next restart; uncommitted edits to the page's files do not change
it and still need a reload by hand.

### Amended at the review (2026-12-30)

- A pid counts as the recorded monitor only if its command line says so AND it is the very
  process that wrote the record: the record keeps that process's start mark (`born`: on Linux
  the kernel's start tick from `/proc`, elsewhere `ps`'s start stamp), and a later process on a
  reused pid has another. No clock is compared (a first version compared the record's time
  with the process's age; a stepped clock cost a live monitor its record, and an unreadable
  age failed open). A mark that cannot be read now is not a match.
- `restart` asks everything a start can know is wrong (config, endpoints, the database file, a
  host that resolves, a log it can open) before it stops the running monitor, and exits 2 with
  it still running. The check opens the database a start would open, so a database named for
  the first time is created even when the restart then refuses.
- With no record, `stop` and `status` ask both loopbacks whether a monitor answers on the port,
  so one bound to the IPv6 wildcard is not called stopped.
- Only a non-empty string is a build for the page's reload rule.
- A monitor that answers but has no record (an older version, another state directory): `stop`
  and `restart` exit 1 and say so; `status` says running. This replaces "no record: stopped,
  exit 0" for that case.
- The record also keeps the directory the monitor was started in, and a flagless `restart`
  returns to it. Only `--port` alone counts as "no flags".

Known and left: two monitors on one port at different addresses share a record; a monitor
bound to one LAN address and missing its record cannot be found by `stop` or `status`; a
hand-written record naming an older process whose command line carries the two words would
still be signalled.

## Left to the builder

- How the child is invoked (the same interpreter and package the parent runs).
- The exact wait ceiling and poll interval.
- How the command line of a pid is read portably (Linux and macOS).
- The module layout; the server side should be the few lines that write and remove the record.

## Tests

The record's write and removal around a real serve; start against a free port, a port our
monitor holds, and a port something else holds; a child that dies at once; stop with no record,
a stale record, a recycled pid, a live monitor; restart reusing recorded flags and replacing
them. All under a state dir of the test's own.
