# Using localagents

The tools, the relay subagent, the status line, and where a job's record lives. The
[README](../README.md) covers setup; this page is the rest of the day-to-day. It is written
for a Claude Code session running Claude Code jobs; what differs with OpenCode, as the
coordinator or as the harness a job runs in, is in [opencode.md](opencode.md).

Claude picks it up like any tool. Ask for it by name and it'll do the right thing:

> Use the local agent to add a `--json` flag to the CLI and cover it in the tests.

What Claude does behind that: `list_models` to see what's up and pick a model, then
`run_agent` with the brief and `wait_s` set to the job's timeout. The call blocks
until the job ends; in Claude Code, after the auto-background delay it is moved to a
background task (shown in `/tasks`), Claude keeps working, and the final job record
arrives as a task notification. Claude reads `diff_files` (a worktree job's changed
files, shell writes included; null for a job with no worktree) or the worktree diff, and
checks the work. `files_touched` lists only the paths the edit tools were given. The server sends a progress notification every minute while it
waits — e.g. `running: 312s, 9 turns, 23 tool calls, 2 errors; Bash: uv run pytest -q`
— so Claude Code's idle timeout does not fire, and the tool timeout itself defaults
to about 28 hours. To run several jobs, Claude makes one blocking call per job; each
one notifies on its own when it finishes.

A Claude Code job's commands may run in the background by default, as in any Claude Code session. That
has one cost worth knowing. A session that starts a background task outlives its result,
because the harness waits for the task and then takes another turn, and the job holds its
slot all that time. A task that never exits holds it until the job's timeout. While a job is
in that state its record says so (see Job records below).

`run_agent(background_tasks=false)` runs one job in the foreground only, and
`defaults.background_tasks: false` does it for every job. The Bash tool in such a session
has no `run_in_background` parameter and no Monitor tool, a command's default timeout is
`defaults.bash_timeout_s` (600 s) with a ceiling of `defaults.bash_max_timeout_s` (1800 s),
one sentence in the system prompt tells the model so, and the job ends at its result. A
resumed job keeps the value its first run had unless the call passes one, and the
transcript's `[start]` line names it (`background_tasks=on`). An endpoint's own `env:` still
wins over the variables this sets.

`run_agent(effort=...)` sets a job's reasoning effort: `low`, `medium` or `high`; another value
is `bad_argument`. Left out, the model runs at its own default, as before. The shim writes it
into every request the session sends as `reasoning_effort` (and, on `/v1/messages`, as
Anthropic's `output_config.effort`, which is the key Basalt and Maya read there), and a Claude Code job
also gets it as the session's `--effort`. Whether a
model does anything with it is the model's business: one that has no notion of effort ignores
it, and a calibrated row's `facts.effort` in the router's `scorecard` says `honoured` or `inert`.
A resumed job keeps its first run's effort unless the call passes one, and the `[start]` line
names it (`effort=low`). `local_complete(effort=...)` takes the same values for a one-shot.

### Sampling

Neither harness sends sampler settings of its own (beyond a token cap), so a job samples with
whatever the backend defaults to. llama.cpp takes those from its launch flags; Strata,
Basalt and Maya have defaults of their own. `list_models` shows them as `backend_sampling`. An older
Strata listed defaults and still decoded greedily (three default calls, one identical answer),
so on an old build check before trusting the listing. Two ways to
set them, both with the keys `temperature`, `top_p`, `top_k`, `min_p`, `presence_penalty`,
`frequency_penalty`, `repetition_penalty` and `seed`:

- **Per call**: `run_agent(sampling={"temperature": 0.6, "top_k": 20})`, and the same on
  `local_complete` (whose `temperature` argument is sampling's). A key set to `null` drops that
  default for the call, so the backend's own applies.
- **Defaults per endpoint and model**: `set_sampling(endpoint, model, sampling)` writes them to
  `models.local.yaml`; a `sampling:` block in `models.yaml` works the same by hand. `endpoint`
  is a configured name or `*` (every endpoint); `model` a served id, a glob (`qwen3.8-*`) or
  `*`. Leaving `sampling` out removes the entry (a hand-written one for the same pair applies
  again); `{}` sets an empty one over it.

```yaml
sampling:
  ai1:
    "qwen3.8-*": {temperature: 0.6, top_p: 0.95, top_k: 20, min_p: 0.0}
  "*":
    "*": {temperature: 0.7}
```

When a job starts, every entry that matches its endpoint and served model applies, from the
least specific to the most: `*`, then globs in file order, then the exact id, with the named
endpoint over `*` at each of those; the call's own values go last. A job that a router places
gets the defaults of the row it lands on, and so does a calibration probe job. `list_models`
shows each served model's defaults under `sampling`, and the `[start]` line names what the job
sends (`sampling=temperature=0.6,...`); `defaults.dump_requests` shows it in each request body.
A value out of its range, or a key not on the list, is `bad_argument`: every backend accepts an
unknown key without a word, so a misspelt one would otherwise do nothing. `repetition_penalty`
goes out under llama.cpp's name `repeat_penalty` too. A resumed job keeps its first run's
`sampling` argument and reads the defaults again.

`wait_jobs` is the fallback for calls that cannot background: start each job with
`wait_s: 0` and wait on all the ids in one call. Each job's `timeout_s` counts from its
own admission, as `wait_job`'s does, so time a job spends in the queue does not spend it,
and the progress line shows such a job as `queued #n, ~m min`. Be careful with it: a `mode: "any"` wait
returns on the first finish and must be re-armed at once, or the remaining jobs finish
with nobody watching (one coordinator lost six hours to that). Its `running` list holds
every job whose record is not yet settled. At the timeout the call waits up to two minutes
more for a job whose session has ended and is being closed, so a job listed there is
normally still working; under `mode: "any"` it can also be one whose `status` is already
final while its worktree is still being finished.

If nothing suitable is running you'll be asked to start one:

> No live endpoint is serving a model matching `qwen`. Ask the user to start one.
> Currently serving: {'gpu-server': ['GLM-5.3-Flash-EXL3']}

Start whatever you like, however you normally do, say "it's up", and Claude retries.
Which model that is, is your call; the config names at most a standing preference
(`defaults.model`). It also means anything
you leave running may get used. Claude is told to name the model it's about to use and
to check with you if the id looks unfamiliar, and `list_models` flags windows under
128k.

## Looking before a job

`list_models` shows a `record` for every model that is being served. It counts the jobs that
model finished on that endpoint in the last 30 days, how each one ended, how many returned an
empty result or had their context compacted, the median run time of the ones that succeeded,
and how long ago the model was last used. A model nobody has used reads `jobs: 0`, and a build
that is no longer served is not listed. Accepted and rejected verdicts are counted when any
have been recorded.

A verdict is your own judgement of a job after you have reviewed its work, recorded with
`verdict(job_id, accepted)`. It is the one part of the record that says whether the work was
good, so it is worth recording for every job you review. If a router entry is configured and
its scoring service answers, the verdict also becomes evidence for the router's scorecard
([router.md](router.md)), and the reply's `scored` says whether it did.

`run_agent` starts a job on a named model only if this server listed that model on that
endpoint within the last 15 minutes. Otherwise it answers `look_first` and starts nothing. This
is there for the coordinating model, which tends to send every job to the model it used last.
`list_models(brief=true)` is a short listing meant for repeating that look. It has one entry per
served model with its context window, free slots, queue length, record and calibration. A job
routed through a router entry is not held to this, and neither is a resume that continues on the
endpoint and model its session ran on. Set `defaults.require_look: false` to turn the check off.

`calibration` in both forms of the listing says where a served model stands on that endpoint.
Its `state` is `calibrated` once the core probe set has been completed there and `none` before
that. It turns to `needs_recalibration` when a newer probe set has been installed or the model's
jobs disagree with its probes, and it reads `calibrating` while a run is working. `at` is the
time the last complete core run finished. Jobs you start on a named model run the same either
way; the router needs the calibration ([router.md](router.md#calibration)).

`localagents list` prints the same listing in a terminal, without an MCP client or the monitor.
It is for you to read, and does not count as the look `run_agent` asks for. The mark after `up`
is the model's calibration: `●` for none, `◉` for calibrated, `◎` when it needs recalibration and
`◌` while a run is working. A router's row and a down endpoint's have no mark. SLOTS, QUEUE and
JOBS belong to the endpoint, so they repeat on each row of an endpoint that serves several
models. CONTEXT is the model's window in tokens, in thousands (`131k`) and from a million up
in millions (`1.0M`); the monitor's context tile shows a large window the same way. JOBS counts the sessions localagents has there as `running` and other clients' requests
as `foreign`. If the job database cannot be read those three columns show `-`, the mark is left
out and the reason goes to stderr. `--json` prints what `list_models(brief=true)` returns, without
its `valid_s`. The exit status is 0 when at least one model server is up, 1 when none is, and 2 when the
config cannot be read or `--config` names no file. A router entry that answers while every
server behind it is down still shows as up in the table, and the status is 1.

## Tools

| tool | what it does |
|---|---|
| `list_models` | endpoints with live health (`host` up/down separately from the endpoint), served ids, context window, slot occupancy, and each served model's `record` of the last 30 days and `calibration`; `brief=true` returns a short form with one entry per served model |
| `run_agent` | start a job: `task`, `model`, `endpoint`, `harness` (`claude-code`/`opencode`), `cwd`, `isolation` (`none`/`worktree`), `wait_s`, `timeout_s`, `max_turns`, `permission_mode`, `allowed_tools`, `system_prompt_append`, `resume_job`, `background_tasks`, `effort` (`low`/`medium`/`high`), `sampling`, `priority`, and the router's `admit`, `tolerance` and `avoid_job` ([router.md](router.md)) |
| `verdict` | record whether you accepted a finished job's work: `job_id`, `accepted`. One per job, and a second replaces the first |
| `wait_job` / `wait_jobs` / `cancel_job` | the waits block on any server's job — another server's is polled from its row in the shared database — reporting progress while they block; `wait_jobs` takes several ids (`mode` all/any); `cancel_job` stops a job this server started and returns its final record once the session's teardown has settled it (up to two minutes, with progress; a `note` says when it has not) |
| `job_status` / `job_log` / `list_jobs` | read any server's jobs, from the database; `job_log(tools=N)` adds the last N tool calls and carries a `note` when neither the finished job's `transcripts` row nor its directory exists — a finished job's transcript is read from the database, so it outlives the file's retention — `job_log(tail_lines=0)` returns the whole transcript, `list_jobs(all=True)` spans every server's, and the listing answers with the 50 newest by default (`limit=0` lists everything) |
| `foreign_job` | the answer only `cancel_job` and `run_agent(resume_job=…)` give for a job another server started (they need its process); the waits and the three reads above work on any job |
| `register_endpoint` | add a server from inside a session (written to `models.local.yaml`) |
| `set_sampling` | set the sampler defaults for a model on an endpoint (written to `models.local.yaml`; [Sampling](#sampling)) |
| `local_complete` | one-shot generation with no tools — summaries, drafts, classification; `effort` and `sampling` as for `run_agent` |

## The `local-agent` subagent

Auto-backgrounding needs Claude Code 2.1.212 or later and is off inside subagents and
in non-interactive runs unless `CLAUDE_AUTO_BACKGROUND_TASKS=1`. Without it a
`run_agent` job is an MCP tool call plus a job id Claude has to remember to poll.
Claude Code doesn't treat it as an agent, so nothing announces when it finishes, and
a job can be forgotten if Claude ends its turn first.

[`agents/claude-code/local-agent.md`](../agents/claude-code/local-agent.md) covers those cases by making each job
a real background subagent. It's only a relay. It runs on Haiku, can use only the job
tools (`run_agent`, `wait_job`, `job_status`, `job_log`, `cancel_job`). It passes the
brief through unchanged, waits, and hands back the job record. Picking the model stays
with the main session, which has `list_models` and the rest of the server's tools.
Claude passes its choice to the relay in a short header:

```
model: unsloth/Qwen3.8-27B-GGUF:UD-Q4_K_XL
isolation: worktree
---
Add a --json flag to the CLI and cover it in the tests. ...
```

`model:` is required and should be the exact served id from `list_models`. Which
model runs matters, and the main session is the one with the live context windows
and slot occupancy, the conversation, and your instructions. The relay has none of
that, so it never picks a model for you. With
no `model:` it refuses to start, and if the model isn't up it returns the
`model_unavailable` error so Claude asks you as usual. Other header keys: `endpoint`,
`cwd`, `isolation`, `max_turns`, `timeout_s`, `permission_mode`, `resume_job`,
`background_tasks`, `effort`, `sampling` (a JSON object). A resume header is
the one case where `model:` can be left out: a resumed job continues on the model that
ran the original session.

While it runs, Claude can still check on it directly with `list_jobs` / `job_status` / `job_log`.
Messages sent to the relay let Claude cancel the job or, after it finishes, continue
the same local session (`resume_job`). A follow-up runs on the same model, in the same
directory and isolation: a worktree job continues in its tree, and if the tree was
removed because the job changed nothing, it is recreated at the same path from the
same base commit. A tree is removed only when nothing in it would be lost, which means
no change against the base and no file git ignores other than tool caches (`.venv`,
`node_modules`, `__pycache__`, test-runner caches). A tree kept for an ignored file, such
as a report in a gitignored `t/`, says so in `worktree.note` and names the files. Jobs live in the server's memory, so a follow-up is only possible
while that server process is up. Stopping the relay from `/tasks` does **not**
stop the local job; use `cancel_job`. The overhead is a few small Haiku turns per job,
one per 25 minutes of job time (each `wait_job` blocks for 1500 s with progress
notifications in between).

OpenCode has its own relay,
[`agents/opencode/local-agent.md`](../agents/opencode/local-agent.md). It takes the same
header and reports the same way, but it's written for OpenCode: a subagent there always
runs in the background and wakes the main session when it finishes, and OpenCode waits
on a tool call for up to 12 hours, so the relay makes one blocking `run_agent` call and
calls `wait_job` only if the record comes back still running. It has no model of its own, so it runs on the main
session's model; add a `model:` line to its frontmatter to pin a cheaper one. Its
permissions deny everything except the server's tools (`local_*`) and `execute`, which
is how code mode reaches them.

## Status line

Jobs started this way are MCP tasks, not subagents, so they don't appear in the agent
panel. `/tasks` shows the latest progress line the server reported (status, elapsed,
turns, tool calls, last activity). For an always-visible view, every server keeps its
state in the shared database — a heartbeat every ten seconds, plus its jobs, requests
and tool calls — and `localagents statusline` reads it and prints one header per
endpoint plus one row per job (the old one-line form is `localagents statusline
--one-line`):

```
local llamacpp · 1/1 sessions q1
  ⟳ Qwen3.8-27B 4m00s · 12 calls · 3 files · ctx 41% · 33 t/s · 2 compactions · Bash: uv run pytest -q
  ✓ Qwen3.8-27B 2m00s · 2 files · 3 compactions
local gpu-server · 1/2 sessions +1 foreign
  ⟳ DeepSeek-V4-Flash 2m00s · 3 calls · ctx 12% · 40 t/s
+2 jobs in other sessions
```

Per running job: elapsed time, tool calls, files its edit tools touched, how full the local model's
context window is (`ctx`, from the token usage recorded on every backend request, so it
tells you how close the agent is to compaction), its recent generation speed, the
compaction count (compactions mean the window is too small for the job; the harness
reports each one with a `compact_boundary` message) and its last tool call, folded to
one line with paths relative to the job's worktree. Each header counts sessions, the
same number the queue admits on. `1/2 sessions` means one job of yours holds one of the
two sessions the endpoint can carry, whether or not it is generating at that moment (a
job running its tests holds its session while the server's slot sits idle). `+1 foreign`
appears when the server reports a request that is not one of yours, `2 wait` when the
server has requests queued of its own, and `q1` when one job waits in the localagents
queue for that endpoint. The capacity is probed every ten seconds while jobs run, and
an endpoint that could not be read shows the session count alone. Queued jobs are
listed under the running ones in the order they will be admitted. Finished jobs
stay on the line for two minutes with a check mark (or a cross, clock, null sign or
dagger — `✗`, `⏱`, `∅`, `†` — for failed, timed out, cancelled and lost), compaction
count included. A job that did not run in Claude Code carries its harness's name after
its mark (`⟳ opencode Qwen3.8-27B ...`).

"Live" means the heartbeat: a server is shown while its last beat is under a minute
old (and its pid still exists). A server that exited or was killed drops off the line
as its jobs age out; the next server to start marks that one's unfinished jobs `lost`.
The line is scoped to the Claude Code session asking (OpenCode's counterpart, a block above
the prompt, scopes by the OpenCode session in each job's `owner_session` instead; see
[opencode.md](opencode.md#the-status-block)): each server records as its owner
the nearest Claude Code process it runs under (native `claude`, or an npm install running
as `node` with a `claude` entry in its command line; its parent pid when there is none),
so a session's own jobs match their session whichever way the server was started
(`uv run localagents` included). Jobs of other sessions on the same machine fold into a
trailing `+N jobs in other sessions` line, because the boxes are shared and knowing one
is busy matters even when the job isn't yours.

The renderer imports nothing heavy and runs in well under 100 ms, and it never prints a
traceback: the database is another process's file, so a too-new schema or a lock
renders as the empty line, and with no database yet it prints one empty line and
creates nothing. Append it to your status line script and set `refreshInterval` in
the `statusLine` settings block so the elapsed times tick while the session is idle.
Say your script is `~/.claude/statusline-command.sh`; it prints your own first line and
the local lines after it (shape only — the script is yours, not in the repo):

```bash
local_lines=$(timeout 2 localagents statusline 2>/dev/null)
if [ -n "$local_lines" ]; then
  printf '%s\n%s\n' "$line" "$local_lines"
else
  printf '%s\n' "$line"
fi
```

## Job records

A job's record is split between the database and its directory. The brief and the
numbers are rows in SQLite (see [The database](#the-database) below): the brief is the
`jobs.task` column and every backend request is a row in the `requests` table with
timing, size and usage, written directly by the shim. `job_status` answers from those
rows: `usage` as the sums over the job's requests, `tool_calls` with `tool_counts` per
tool, `errors`, `last_tool`, `files_touched`, `ctx_tokens` and `gen_tps`. `tool_mix` sorts the job's tool calls by what they did, reading each
tool by its harness's names. Its `reads` are the reading tools (Read, Grep, Glob in Claude
Code; read, grep, glob in OpenCode) and shell commands that only read, searched, listed or
inspected git; `edits` are the edit tools; `other` is programs, test runs, shell writes
and every other tool; `unclassified` is a command the classifier could not place, mostly
one that may have been cut in storage (a Bash command is stored up to 2000 characters,
and before 2026-11-15 up to 120). `read_share` is reads over all calls, a floor while any
are unclassified, and `output_tokens_per_call` is the job's output tokens over its calls.
Comparing the read share of two jobs on the same lane shows what a brief's quoted code
saved. `files_touched` holds the paths
the edit tools were given, without the calls that failed, so a file written through the
shell is not in it. `diff_files` comes from the worktree instead: the file list of a
worktree job's diff against its base, recorded when the job finishes (at most 100 names,
with `worktree.files_n` counting them all, and without the files git ignores). A file git ignores that the job left is named in
`worktree.note` instead, and it keeps the tree. It is null
for a job with no worktree, one that has not finished, or one whose diff could not be read. `compactions`
is a column of its own: for a Claude Code job the runner counts its `compact_boundary`
messages, for an OpenCode job the shim counts each new conversation checkpoint the
session sends. `harness` names the harness the job ran in and `owner_session` the
OpenCode session that called `run_agent` (null from Claude Code). When a session reports a result while background tasks it started are still
alive, `last_activity` reads `result reported; waiting on 1 background task:
<description>` until they end, and the progress and status lines show the same. If the
timeout or a cancel ends such a session, the record keeps the result and `error` says when
it was reported and what held the session open. The status is still `timeout` or
`cancelled`, and a job that times out before any result still reads `exceeded timeout of
<n>s`. The record's `result` and `error` follow the session's latest result. The transcript is written to the `transcripts` table once when the job
finishes, so it outlives the directory below.

The directory — `~/.local/state/localagents/jobs/<id>/`, where `<id>` is the job's uuid
(the same `job_id` the tools take; it also names the worktree branch `local-agent/<id>`)
— holds `transcript.txt` (what the agent said and did; an OpenCode job also keeps the
OpenCode configuration it ran with in `opencode-config/`) and nothing else unless
debugging is on: `events.jsonl` (every SDK message, tool results included; it was 98%
of a 6 GB state directory before it became opt-in) with `defaults.log_events: true` or
`LOCALAGENTS_LOG_EVENTS=1`, and `requests_full.jsonl` (every request body) with
`defaults.dump_requests: true` or `LOCALAGENTS_DUMP_REQUESTS=1`.

Job directories with nothing written for more than
`defaults.job_retention_days` (default 7, `0` disables) are deleted when a server starts
and after every job finishes. The age is mtime — the newest of the directory itself and
its files — and nothing that is not named like a job directory is touched; database
rows are never deleted. Keep retention above the longest `timeout_s` you configure:
prune deletes by age, so a job still running past its directory's expiry would have
its transcript deleted out from under it. The same pass is available by hand:

```bash
localagents prune --dry-run   # list what would go
localagents prune             # delete it; --days N overrides the default
```

## The database

Every server writes to one SQLite file: `~/.local/state/localagents/localagents.db`
(`XDG_STATE_HOME` honoured; `LOCALAGENTS_DB=/path` overrides). It is in WAL mode and
holds every server process's jobs, the requests their shims saw, their tool calls,
their transcripts, the monitor's probes, and the endpoints and models seen so far. The
full schema is
[`docs/superpowers/specs/2026-10-29-mcp-sqlite-schema.md`](superpowers/specs/2026-10-29-mcp-sqlite-schema.md).
The record lives in the database, so it outlives the server process that ran the job: any server's `job_status`, `job_log` and `list_jobs(all=True)` can
read it after the original process is gone, and the waits can wait on it too; only
`cancel_job` and `run_agent(resume_job=…)` cannot — see `foreign_job` above. Retention
removes job directories and the monitor's old probes; job rows stay for good.

It lives on one machine — SQLite's WAL files do not work on a network filesystem, so
don't point `LOCALAGENTS_DB` at one. Back it up with SQLite's own command; a plain `cp`
of a WAL database can miss the last writes:

```bash
sqlite3 ~/.local/state/localagents/localagents.db ".backup /path/to/backup.db"
```

