# The hub boundary: design (2026-12-26)

Operator, 2026-12-26: "API rationalization and formalization should be the first done - no
casual cross-cutting calls allowed anymore and real boundaries exist." "SPOC/Single Owner is
probably the rule for testability and maintenance, and the API becomes a 'business layer'
REST-like system, not low level data access which would be too 'chatty'." "I say go on Step 1,
with proper scoping ... After that we can step back and consider step 2 again."

The inventory this design rests on is `t/AUDIT-api-2026-12-26.md` (DeepSeek, job 78df0f36; ten
of its claims were checked against the code by the coordinator, the rest were read and not
checked line by line). A story that relies on one of its rows checks the row first.

## Intent

Today every part of the package opens the store and reads or writes what it needs: 21 modules
run SQL, the `jobs` table is named from 61 places outside `db.py`, and `server.py` makes 43
calls into the router across 32 functions. Several facts are derived in more than one place and
held equal by tests.

Step 1 draws one line through the package. On one side is the **hub**: the store, the config,
the queue, the router, the scorecard, the monitor and the relay to the model endpoints. On the
other is the **job side**: the MCP tools a coordinator calls, the session loop, the harnesses,
the worktree and everything that needs the job's own files. The job side reaches the hub only
through one interface of whole acts. Everything still runs in one process, as today.

Step 2 (a hub on another machine, reached over the network) is not part of this work and is
decided after it. Step 1 is written so that step 2 would be a transport behind the interface
and nothing more.

## Goals

- One interface, `localagents.hub.Hub`, of about twenty acts in six groups. Each act is a whole
  piece of business (submit a job, wait for a turn, report a finish), with data in and data out.
- A job-side module imports nothing of the store: no `db`, no `sqlite3`, no `router`, no
  `derive`, no connection, no `Job` that carries one.
- Each fact the audit found derived twice has one owner, and the other derivations call it.
- A mechanical test holds the line: it fails when a job-side module gains a store import, and it
  can run the whole suite with every hub call's arguments and return passed through JSON.
- Tests get narrower: a hub act is tested against a store, a job-side module against a fake hub.

## Non-goals

- No network, no daemon, no authentication. One process per coordinator session, as today.
- No schema change. The store stays at version 14 (a bump on main migrates the store under
  every running session at once).
- No change to what a coordinator sees from the eleven MCP tools, except the three listed under
  "Deliberate changes".
- Several MCP server processes still share one store file, so a job owned by another process
  still exists. Step 1 hides that behind the hub's reads and waits; only step 2 can delete it.
- The diff gates still need a job that ran with `isolation: worktree`. Reading the diff of
  whatever git tree a job ran in is a separate decision.

## Anti-goals

- An interface of table access (`get_row`, `update_job_field`). An act that a caller needs two
  calls to complete is cut wrong.
- A second way in. A job-side module that "only reads" through `derive` or a connection is the
  thing this work removes.
- A second derivation that agrees today. Where a story finds one it moves the callers to the
  owner; it does not add a test that pins two copies equal.
- A rewrite. Functions move behind the interface and keep their behaviour and their tests'
  intent; a story that finds itself redesigning the queue or the router has left its scope.

## The two sides

**Hub side** (may open the store, load the config, probe and call the endpoints):
`db.py`, `derive.py`, `registry.py`, `shim*.py` (the relay holds the endpoint
key and writes the `requests` rows), all of `router/`, all of `monitor/`, and the new `hub/`
package. `jobs.py` splits: the store half (rows, the live record a wait reads) is the hub's.

**Job side** (may touch the job's working directory, git, child processes, its own pid):
`runner.py`, `harnesses/`, `clients/`, `server.py` (the MCP tools become a thin front: argument
checks that need the job machine's filesystem, one or two hub calls, the reply), `status.py`
(rendering), the reading of a pointer brief's file, and the git reads that feed the gates.

**Shared, importable by both** (no store, no filesystem of either side): the data shapes of the
interface, constants such as the terminal statuses, pure text helpers, `sampling.py` (the
sampler keys and their merge: standard library only) and `harnesses/tools.py` (the shared rule
for what a tool call's row keeps; `derive.py:18` imports it today).

(True since 7.10e, 2026-12-28: the runner is `localagents/calibrate.py`, the set's loader
`localagents/probeset.py`, and both with `router/mcp.py` are job side and reach the hub
through its acts. The sentence below is the state the design started from.)
Calibration (`router/calibrate.py`) and the router's own MCP server (`router/mcp.py`) sit on
the hub side but contain job-side acts today (calibration runs sessions; the router's tools
read brief files at `mcp.py:144-166` and `:235-237`). Story 7.10 turns each into a
front over the same interface. `monitor/smoke.py` is a front too: it runs a session through
`runner.run_job` (`smoke.py:179`), so it is classed job side and goes through the acts in 7.10.

## The interface

Rules for every act:

1. Arguments and returns are plain data: `dict`, `list`, `str`, numbers, `bool`, `None`, and
   dataclasses of those. No connection, no `Job`, no `Endpoint`, no callable, with the one
   exception named in `wait`.
2. An act is one unit for its caller. Where it writes, it writes in one transaction unless the
   act's text below says otherwise and why.
3. A path in an argument is a label the hub stores and shows. The hub never opens it.
4. A store failure in an act that answers is the `database_error` reply of today. A store
   failure in `report` or `finish` never fails the job (today's rule, `jobs.py:331`: "the
   database observes the job; a locked or broken db must never fail the job itself").
5. Request-and-answer acts are `async`. `report` and the three session acts are plain calls:
   a session opens at process start, learns its client from a handshake callback and closes
   from `atexit`, where there may be no running loop.

### Session (the coordinator's MCP server process, as the hub sees it)

| act | replaces | notes |
| --- | --- | --- |
| `open_session(facts) -> session_id` | `JobStore._open` (`jobs.py:552`), `set_client` (`:631`), `describe_server` (`:641`) | `facts`: pid, owner pid, cwd, build stamp, client, transport, config path. The job side supplies them; the hub writes the row. |
| `beat(session_id)` | `heartbeat` (`jobs.py:654`) | The rest of today's 10-second tick (`server.py:423-513`: endpoint load, stall scan, repair of settled drops, the lost-job sweep) is the hub's own timer, started by `open_session`. |
| `close_session(session_id)` | `JobStore.close` (`jobs.py:661`) | |

### Fleet and config

| act | replaces | notes |
| --- | --- | --- |
| `fleet_view() -> dict` | the body of `list_models` (`server.py:145`) | Everything in today's reply except `server_cwd`, which the front adds. |
| `register_endpoint(...) -> dict` | `server.py:219` | The read-modify-write of `models.local.yaml` takes a file lock (today a plain `write_text`, `registry.py:408`). |
| `set_sampling(...) -> dict` | `server.py:245` | Same lock, same function. |
| `complete(request) -> dict` | `local_complete` (`server.py:1543`) | The hub posts to the endpoint; the job side never holds an endpoint URL or key. |

### Job lifecycle

| act | replaces | notes |
| --- | --- | --- |
| `submit(request) -> dict` | `start_job`'s decision, record and first admission (`server.py:735-1009`, the audit's Acts 1 to 3 of `run_agent`) | `request` carries the brief text as the front resolved it (routing reads a pointer brief's file from the job's directory today, `dispatch.py:516`; the front reads it now), the cwd as a label, model/endpoint/priority/admit/tolerance, the harness and the caller's session settings (listed under "Settled by the design review", 1), resume and avoid ids. The reply is the job record plus `admitted`, `queued` (with position and estimate) or a refusal (`would_queue`, `not_routable`, `model_unavailable`, with today's fields). The check and the claim are one act: the lost-race drop at `server.py:958-963` goes. |
| `wait_turn(job_id) -> dict` | `dispatch.admit_or_wait` as the job's task sees it (`server.py:719-732`) | Blocks until the job is admitted or has ended without a session, and returns `{"grant": ...}` or `{"ended": <job record>}`. The grant is everything the session needs (design review, 1 and 3). The queue's wake loop is the hub's. |
| `report(job_id, events)` | `Job.changed` (`jobs.py:283`), `record_tool_call` (`:334`), `record_tool_result` (`:355`), `log_text` (`:505`), and the session-clock fields a wait reads (`jobs.py:237-244`) | A list of typed events, applied in order: `state` (the fields a session moves: status, started_at, session_id, num_turns, compactions, last_activity, result, error, worktree), `tool_call`, `tool_result`, `log` (transcript lines), `clock` (session armed with its timeout; session over; held open by background tasks). In process each call is applied before it returns, so rows move exactly when they do today. |
| `finish(job_id, report)` | `run_job`'s finally (`runner.py:410-429`) and `feedback.on_finish` (`feedback.py:564`) | `report`: final status, error, result, finished_at, the worktree outcome, and the raw facts of the diff (file names and the diff text, or the reason it could not be read). The hub takes the metrics delta, judges the gates from the diff facts and the brief text it kept from `submit`, writes the speed sample, turns the row terminal through the hub's one settle (which writes the transcript row; design review, 4), wakes waiters and the queue. A diff over a size limit is recorded as "could not judge". |
| `cancel(job_id) -> dict` | `cancel_job`'s store half (`server.py:1493`, `dispatch.end_queued` at `dispatch.py:866`) | A queued job is dropped in one transaction (three today). For a running job the hub marks the cancel as requested, which the wait rule reads; the front cancels its own task. A job that was admitted and has sent no `running` event is dropped like a queued one (today `server.py:1514-1519`). Only the owning session may cancel, as today. |

The metrics probes before and after a session (`runner.py:359`, `:470`) are calls to the
endpoint, so they are the hub's: before at the first `state` event that says `running`, after
inside `finish`.

### Job reads

| act | replaces | notes |
| --- | --- | --- |
| `job_record(job_id, include_result) -> dict` | `Job.summary` (`jobs.py:446`), `derive.summary_from_row` (`derive.py:742`), `_job_summary`, `_row_summary`, `_routing_extras` (`server.py:1330-1364`) | One builder (story 7.3). Own job or another process's: the caller cannot tell and does not ask. |
| `list_jobs(session_id or all, include_finished, limit) -> list` | `server.py:1401` | |
| `job_log(job_id, tail_lines, tools) -> dict` | `server.py:1437`, `Job.transcript_tail` (`jobs.py:509`) | The transcript is the hub's from the first line (it arrives as `log` events), so there is no fallback to a file on the reader's machine. |
| `wait(job_ids, timeout_s, mode, progress) -> list` | `JobStore.wait`, `wait_many` (`jobs.py:773-863`), `_wait_foreign` (`server.py:547`), `_report_many` (`:361`) | Owns the cap rule, the queue phase and the settle hold for every job, whoever owns it. `progress` is the one non-data argument: a sink that receives `(done, total, text)` about once a minute, which the front turns into the MCP progress notification. A transport would carry it as a stream. The return's shape is under design review, 6. |

### Views

| act | replaces | notes |
| --- | --- | --- |
| `status_view() -> dict` | `status.collect` (`status.py:250`) | The status line runs every few seconds in its own short process and must stay under 100 ms (`status.py:10-12`). The module that implements this act imports the standard library, `db`, `derive` and `hub.live` only, and the status line imports it by its own module path, so that process never loads the router. Shape under design review, 7. |
| `queue_view(...)`, `drop(job_id)`, `verdict(job_id, accepted, dimensions, brief_text)` | the router MCP tools' store halves (`router/mcp.py`, `feedback.apply_verdict` at `feedback.py:630`) | `verdict` takes the brief text from its caller for a pointer brief (today it re-reads the file at the path the job's row names, `feedback.py:687`, `:727`). |

That is twenty acts, before the router's own (design review, 8). A story may find that one is
cut wrong; it then stops and reports, and the table changes here before the code does.

### Settled by the design review (2026-12-26)

DeepSeek read this design against the code before any act was built (record:
`t/REVIEW-hub-design.md` in the review worktree). Each point below was checked
against the lines it cites and changes or sharpens the tables above.

1. **The hub resolves the session's settings; the grant carries them.** The job side may not
   load the config, and a session reads it in a dozen places (`harnesses/policy.py:38-46`,
   `harnesses/claude_code.py:93-95`, `runner.py:340-344`, `:387`). So `submit` takes the
   caller's values as given (permission mode, allowed tools, max turns, timeout, system prompt
   append, setting sources, background tasks, thinking, effort, sampling, isolation, MCP
   servers and the strict flag, the calibration flag), resolves them against the config's
   defaults, and keeps the result in its live record. The relay applies thinking, effort and
   sampling from there (`shim.py:146`). The grant carries the resolved policy as data, the
   bash timeouts, the relay URL, served model, context and its source, the endpoint's name and
   its `env` map, the sampling label and the job's log directory. It never carries the
   endpoint's key. `harnesses/policy.py` imports nothing but the spec shape, so the resolution
   runs in `submit` through that one function. The OpenCode refusal (`server.py:803-821`) must
   stay a refusal before any row is written; `opencode_policy.py:129` runs git, so whether its
   refusing part is pure is unverified: story 7.7 checks first and reports if it is not.
2. **Resume is part of `submit`.** The hub's live record holds each job's resolved request, so
   the three inherited values that no column holds (`server.py:1079-1084`: background tasks,
   effort, the caller's sampling) are the hub's to copy. The front reads the earlier job's
   record, checks that its run directory still exists (a job-side check, `server.py:1100`),
   then submits with the resume id. The `foreign_job` refusal (`server.py:1064-1066`) and the
   router-name rule (`:1105`) are `submit`'s.
3. **A queued job is tied to its turn, not to a task.** Today a wait's queue phase ends when
   the job's asyncio task dies (`jobs.py:118-119`), and the hub cannot see a task. The live
   record holds the turn instead: `pending` from `submit`, `waiting` while a `wait_turn` call
   is in progress, then `granted` or `ended`. A wait's queue phase lasts while the turn is
   pending or waiting. `wait_turn` never leaves a job queued and unadmitted behind it: a
   cancelled call drops the job as `dispatch.py:1143-1150` does today, and an error inside it
   settles the job with that error. The front owes every pending job a `wait_turn` or a
   `cancel`; the case to pin is a front task cancelled before its first step.
4. **One settle.** Every path that turns a row terminal goes through one hub function that also
   writes the transcript row and wakes the waiters: `finish`, `cancel` and `drop` of a queued
   job, `wait_turn`'s ended and cancelled paths. Today `end_queued` and `_settle_from_row`
   each do it by hand (`dispatch.py:858-863`, `:889-893`).
5. **The job's log directory is the hub's.** The hub made it, so the relay's dump file
   (`shim.py:184`) and the transcript stay where they are. The job side uses it as scratch in
   two places (OpenCode's config home, `harnesses/opencode.py:253`; the git index for the diff,
   `feedback.py:353-354`); in step 1 that is the same directory, named in the grant, and step 2
   gives the job side its own. `feedback.read_diff`, `tree_diff` and their git helper move to
   the job side in 7.9; the hub keeps the judging. `feedback.note_start` (`runner.py:351`) has
   no reader left and goes with `on_finish`. Retention pruning (`runner.py:429`) moves to the
   hub's tick.
6. **`wait` returns `{"jobs": [...]}`**, one entry per id in the order asked:
   `{"id", "settled", "record"}`, where the record is the full job record once settled and the
   running snapshot of today otherwise (id, status, elapsed, turns; `server.py:1264-1288`). An
   unknown id refuses the whole call before any waiting, as today (`server.py:1214-1220`).
   Cancelling the call cancels everything it started. As built (7.4b and its review): a
   `form` argument picks the caller's view. `"jobs"` is the paragraph above with one progress
   line over every id. `"job"` is the one-job answer `wait_job` and `run_agent` give: each wait
   reports its own progress line, and the entry's record is the full record whether settled
   or not, built once.
7. **`status_view()` takes no caller.** It returns `{"entries", "loads"}` for every live
   session, each entry tagged with its owner pid and owner session, as `collect` does today.
   The status line works out who it is (`status.py:170-176`, a walk of its own process
   ancestry) and splits the entries itself; it needs the others for its "+n other" count.
8. **The router's tools and calibration need acts this table does not have.** `definitions`,
   `preflight`, `scorecard` and `explain` (`router/mcp.py:88`, `:208`, `:435`, `:527`) have no
   act above, and `preflight` and the definitions dry run read the caller's files from the hub
   side. Calibration both runs sessions (job side: `calibrate.py:287-309`, `:339-362`,
   `:458-493`) and writes the scorecard (hub side). The acts for these are not cut here. Story
   7.10 opens with a short design note that cuts them (brief text passed in as for `verdict`;
   calibration's runner as a front using `submit` to `finish` plus a small set of scorecard
   acts), and that note is reviewed before 7.10 is built.
9. **Smaller points.** The relay picks its request observer from the job's harness name; the
   counting rule moves from `harnesses/opencode.py:205` to the hub side in 7.8. A `clock` event
   carries a duration, and the hub computes the deadline on its own clock when the event
   arrives. `_route` (`server.py:945`) stays inside the hub between `submit` and the wake loop.
   The relay's port (`server.py:983`) is the hub's own fact, not one of `open_session`'s. The
   size limit of a diff is set in 7.9 and reported. Calibration's run lock has a third pid
   reading (`calibrate.py:714`); it guards a lock file, not a session, and stays.
10. **Until 7.8 the hub's live record is the `Job` object.** The review's strongest argument
    against the design: the live job is one mutable object that the session writes
    (`harnesses/claude_code.py:154`, `runner.py:346-348`) and every wait, cancel and admission
    rule reads (`jobs.py:117-118`, `:161-166`), so an act that returns only data has nothing to
    hand `run_job` (`runner.py:322` takes a `Job`) before `report` exists. That is true, and it
    is why the stories run as a strangler and not a cut. From 7.4 to 7.7 each act's arguments
    and returns are data, the hub keeps the `Job` as its own live record, and the job side
    reaches that object through ONE named transitional accessor on the hub. The boundary test
    lists every use of the accessor beside the imports; 7.8 and 7.9 remove the uses and 7.9
    deletes the accessor. The data-only wrapper (boundary test, part 3) wraps the acts from the
    story that adds each one; the accessor is the one thing it does not wrap.
11. **The record builder reads the live record for a live job.** Story 7.3 found that a row
    cannot stand in for memory: a failed row write is swallowed (`jobs.py`, `_row_update`), and
    in `run_job`'s finally the status is terminal in memory before the row says so
    (`runner.py:395-427`). So there is one builder, `derive.summary_from_row`, fed either by a
    stored row or by the live job's own mapping of the same columns (`Job.row_mapping`), and
    the same mapping writes the row.
12. **Session acts, as built in 7.5.** `open_session(facts)` takes config, transport and
    client, and may be called again to add a fact (the client is known only at the
    handshake). The row's birth facts (pid, owner pid, cwd, build stamp) are still read from
    the process by the store, because in step 1 the hub and the session are one process;
    they move into `facts` in step 2. `beat` writes the heartbeat and makes sure the hub's
    own tick is running: the load sample, the stall scan and the repair of settled drops.
    The lost-job sweep is not part of the tick today (it runs at startup and inside a wait
    on another process's job), and that does not change. One deliberate change came with the
    split (review of 7.5): the tick is no longer inside the heartbeat's loop, so a heartbeat
    that starts failing no longer stops the load sample and the stall scan, and cancelling
    the server's beat task does not stop the hub's tick. Before any `open_session` the hub's
    session id is None and None is accepted as that session: calibration and the router's
    tools start the beat loop without opening a session.
13. **Fleet and config acts, as 7.6 builds them.** `fleet_view` leaves out `server_cwd` and
    also `guidance`: the guidance text is the MCP front's own prose, like a tool description.
    A tool's argument checks stay in the front when they need no config (`local_complete`'s
    effort, sampler shape and temperature checks) and move into the act when they do
    (`set_sampling`'s endpoint checks, kept together with its other two so one tool's checks
    have one place). The config write is one function in `registry.py` that both acts call:
    an exclusive lock on a file beside the sidecar, a fresh load inside it, the edit, and a
    save through a temporary file and a rename, so a reader never sees half a file. This is
    the story's one behaviour change. Its review settled three things about that save. An
    existing sidecar keeps its permission bits and a new one gets the umask's, as before. A
    sidecar that is a symlink is written through, with the temporary file made beside the
    link's target. A config directory that cannot be written refuses a config write even
    when the sidecar itself is writable, because the lock file and the rename both need the
    directory; the old tree wrote in that case. `set_sampling` still checks its endpoint
    before taking the lock, so an endpoint removed by another session in between leaves a
    sampling entry for a name the config no longer has (the entry applies if the name comes
    back).
14. **`submit`, as 7.7a builds it.** Story 7.7 is three stories (the table below). `submit`
    is `start_job`'s whole body, its argument checks included: an act a remote caller can
    reach checks what it is given. The request carries the brief as the front resolved it
    (the text, or the reason a pointer brief's file could not be read; the hub refuses on that
    reason only when it routes, as today). For a resume the front supplies one fact, whether
    the earlier job's run directory is gone, and the hub makes every refusal in today's
    order. The reply is `{"id", "admitted", "run"}` or a refusal (a reply with no `id`):
    `run` is the session's settings as the front must hand them to `run_job` until 7.7c puts
    them in the grant. The tool's reply is still `job_record`, so no caller sees the
    difference. The lost-race drop of `admit="now"` stays as it is inside the act: from
    outside, the check and the claim are already one call, and making them one transaction is
    a change to the queue that this epic does not need. The relay is started by the act
    through a third transitional callable; recording its port stays where it is until 7.7c.
    The guidance text moves to a module both sides import, because refusals carry it.
    Settled by its review: the front resolves the pointer of every job, where before only a
    routed job's was read, so a pointer naming a file that is not text counts as unresolved
    like a missing one (a named job starts, a routed one is refused); a routed request
    without its brief is refused, so the act never reads a pointer itself; the resume flag is
    the directory fact alone and the act judges it against the record's worktree. Named
    consequences, not changed: a named job's pointer file is now opened at submit (a pipe
    or a very large file is read where it was not before); a stored relative `cwd` is carried
    into a resume as stored (every door has always stored it resolved); a reply that fails
    the plain-data check does so after the row exists, which today only a test can cause and
    which step 2 must close with the reply's encoding; the resume's router-name rule loads
    the config a second time, as before (7.7c).
15. **`wait_turn` and `cancel`, as 7.7b builds them.** Design, written before the build and
    corrected by its design review (DeepSeek, job ed9dd8ed, which constructed today's cancel
    and queue cases against the real code).
    - *The turn describes the queue handover and nothing else.* The live record gains
      `_turn`: `pending` from `submit` (whether or not `submit` admitted the job), `waiting`
      while a `wait_turn` call is inside its loop, `granted` when that call hands the session
      over, `ended` when the job left without one. `wait_turn` is the only writer of
      `waiting` and `granted`, and the one settle the only writer of `ended`. `jobs.in_queue`
      reads the turn where it read the front's task (`queued`, not admitted, turn `pending`
      or `waiting`), and `wait_through_queue` waits on the admission and the settle alone.
      `Job._task` goes: the front keeps its tasks in a table of its own, keyed by job id.
    - *Whether a job has a session is read from its status, as today.* `run_job` sets
      `running` before its first suspension (`runner.py:345-348`), so `queued` means no line
      of `run_job` has run and `running` means a session the front can stop. The first draft
      read this from the turn, and the review reproduced two states where that is wrong: a
      job admitted by `submit` whose task has not taken its first step, and a job that is
      done while its `finally` still finishes the worktree.
    - *`wait_turn(job_id)`*, async, answers `{"turn": "granted"}` or `{"turn": "ended"}`. For
      a job `submit` admitted it answers `granted` without a suspension. Otherwise the call
      is today's `admit_or_wait` loop, moved whole. A call for a job whose turn is not
      `pending` is refused. The resolution a wake diverted to is kept on the live record,
      where the front reads it until 7.7c makes it the grant. A cancelled call ends the turn
      as today: `cancelled while queued` in the row when a cancel was asked, and otherwise
      the in-memory `server exited while queued` with the row left for the stale-owner rule.
      The front goes from the answer into `run_job` with no suspension between.
    - *`cancel(job_id)`*, async with no suspension anywhere in it, answers `{"session":
      <bool>}` or today's unknown and foreign replies. It marks the cancel as asked. A job
      still `queued` and not settled is dropped there and then, through the one settle (this
      is both of `cancel_job`'s drops today). `session` is true only for a job whose status
      is `running`: a done job in its teardown answers false, and its task is left alone.
      A drop there wakes the queue, and the waiting loop leaves at its next wake when it
      finds its job settled (written with the build brief: the front no longer cancels the
      task of a job without a session, which is what ended that loop and woke the others
      before).
      The tool stays one coroutine: `cancel`, then with no suspension between the front
      cancels its own task when `session` is true, then `wait` in its one-job form with a
      cap of 0 and the settle hold, as `cancel_job` waits today; the `note` about a job that
      had not settled is the front's, from that entry. Two acts because in step 2 they are
      two things, asking the hub and stopping the session. Step 2 opens a window between
      them that step 1 does not have (a tool call lost after the first leaves the cancel
      marked and the session running); that is step 2's to close, by the hub telling the
      runner.
    - *`turn_over(job_id)`*, a plain call that never raises, made by the front from its
      task's done callback for every job. It wakes the queue (today's `dispatch.notify()` in
      the task's `finally`; it stays here, see point 18). And it is the net for a task
      that is gone while its job is still `queued` and not settled, whatever the turn says:
      the job ends as a cancelled `wait_turn` would. A callback and not a `finally`, because
      a task cancelled before its first step runs no line of its coroutine. Deliberate
      changes: such a task, cancelled by anything but `cancel_job` (the loop closing),
      settles its job in memory as `server exited while queued` where today the job stayed
      `queued` with a dead task; and the queue wakes for it, where today nothing did. Step 2
      replaces the callback with the hub noticing that the runner's session is gone.
    - *One settle.* A function in `hub/settle.py` is the one place a queue-side path marks
      the live record over: it ends a turn that was not granted and sets the event the waits
      hold on, and it writes the transcript row when its caller says so (today
      `end_queued` and `_settle_from_row` write one; the cancelled wait and `submit`'s
      lost-race drop do not, and that does not change). Every queue-side path reaches it:
      `end_queued` (so also `cancel`'s drop and `turn_over`'s), `_settle_from_row`, the
      cancelled `wait_turn`, the lost-race drop. The session's own settle in `run_job` joins
      in 7.9.
    - *Left for 7.10.* Calibration still waits through `server._wait_admitted` and
      `store.wait`. It reaches the task only through `in_queue`, and one of its tests builds
      a job with a task by hand; that pin moves to the turn.
    - *An error inside `wait_turn`'s loop* outside the wake it already retries drops the job
      with the error's words, where today it would have ended the task and left the job
      `queued`.
    - *Settled by the build and its reviews (2026-12-27).* `cancel` also stops the waiting
      `wait_turn` call where it stands, through a handle the hub keeps on the live record:
      without it a wake suspended in a probe went on to admit the job just dropped. In one
      process that call is the front's task; in step 2 it is the hub's own. A wake checks
      for a settled job after each of its own suspensions and stops there, and `wait_turn`
      answers `ended` for a settled job whatever its wake returned, so a stop that is
      swallowed (a probe deadline expiring in the same loop turn as the cancel) still ends
      without a session. The admitted event is set after the ticket's write commits, never
      before: `wait_turn` grants on the event with no wake, and the loop's wake is what
      repeats a mark that failed. That repair wake asks the admission again under its lock,
      because the entry it read is older than its probes.
      Named consequences, the same before this story unless said: a mark that fails at
      `submit` costs the job up to one queue poll (30 s) before it runs; with `admit="now"`
      it drops a job that had won its session, in the words of a race that did not happen;
      a job dropped during its repair wake is told so one poll later; a job settled by
      `turn_over`'s net keeps its `queued` row and entry until the tick repairs them
      (10 s); a queued job with no task holds a wait that counts from admission open (only
      hand-built test jobs have that shape, and this one is new). Writing the ticket's
      `admitted` inside the admission's own transaction would remove the first three, and
      is 7.7c's to weigh. `queue.py` reads "the job is live" from the row's status in two
      statements beside the terminal tuple in `jobs.py`; they agree, and 7.11 gives the
      fact one owner or says why not.
16. **The grant, as 7.7c built it (2026-12-27).** `submit` resolves the session's settings once
    (`hub/grant.py`, `session_settings`) and keeps them on the live record; `wait_turn`
    answers a granted turn with the whole grant (`build`): the policy, the timeouts, the
    relay URL, the endpoint's name, URL and `env`, the served model and its context. The
    endpoint's key is in no grant. `run_job` and both harnesses read the grant and nothing of
    the config; `run_job` keeps the resolution for metrics and the finish-time feedback until
    7.9. The review captured what a session is started with on both trees and found them
    identical; a config replaced between submit and admission changes neither.
    What moved with it, and what each move costs:
    - The relay port's record is `submit`'s, behind a module flag in `hub/submit.py`.
    - The retention prune is the tick's (review point 5), on the first tick and then hourly.
      It ran after every job, so a directory past its age can now stay up to an hour longer.
    - `submit` loads the config once; a resume that named a model loaded it twice.
    - A `mcp_servers` value that is not a mapping is refused at `submit` with no row. Before,
      the job was recorded and failed in its session.
    - The background-tasks choice is on the record from `submit`. Before, it was set when the
      session started, so a resume of a job that never ran inherited nothing; such a job has
      no session id, and its resume is refused anyway.
    - `wait_turn` raises if the hub was built without the relay's URL callable.
    Writing the ticket's `admitted` inside the admission's transaction (point 15) was not
    taken up here; it stays open for 7.11.
17. **`report`, as 7.8b is to build it.** Written before the build, reviewed as a design
    (DeepSeek, 2026-12-27), and revised here on what that review found. Story 7.8 is two
    stories (the table below); 7.8a's moves are landed.
    - *Scope: the harnesses, not the runner.* The first draft also moved the runner's start
      and ending onto the new record. The review showed what that costs while `finish` does
      not exist: the last write arrives after the done event, the metrics, gates and the
      worktree's record change after the point the draft synchronised at, and status and
      error get two writers on the job side. So 7.8b moves only what a harness writes during
      its session. The runner keeps the `Job` for the start, the clock, the worktree and the
      whole ending until 7.9, which takes the runner off it in one step.
    - *Two records.* A harness gets a `Session` (`harnesses/session.py`), built by `run_job`
      after the worktree step from the grant and the run directory. The grant gains a `job`
      entry with the id, the task and `log_events`. The harnesses no longer see a `Job`.
    - *One act.* `report(job_id, events)` takes a list of events, checks the whole list
      before applying any, and applies them in order through the `Job` methods that own those
      writes today. It is a plain call, not a coroutine. The kinds: `log` (a transcript
      line), `event` (a raw SDK message, sent only when the grant says `log_events`),
      `tool_call` and `tool_result` (the two store rows, with the job side's wall-clock
      time) and `state`. An unknown job, kind or field raises; it is a caller's bug. `report`
      does not look at the job's status: today's writes have no such check, and whether a
      finished job may still be written to is 7.9's question.
    - *State is what was assigned.* A `state` event carries the fields the session assigned
      since its last send, whether or not the value changed, as copies. That is what an
      assignment to the `Job` does today, and it matters where the hub also writes a field:
      the stall scan writes `last_activity`, and a session that assigns the same text again
      must replace the stall notice, as it does now. The fields: session_id, result, error,
      num_turns, compactions, last_activity, the background tasks and the three after-result
      facts. `Session.changed()` always sends a `state` event with `write` true, empty or
      not, and the hub rewrites the whole row as `Job.changed()` does. The assigned set is
      cleared only when `report` returns.
    - *One flush without a write.* When the harness returns or raises, the runner sends what
      is still assigned with `write` false, so the runner's ending reads the session's result
      and error from the live record as it does today (OpenCode sets both after its last
      row write). This is the only use of `write` false and 7.9 removes it.
    - *Failures as today.* A store failure on a row or a tool call is swallowed with its
      `[db-error]` line, since `report` calls the methods that already do that. A transcript
      or event write that fails raises to the harness, which fails the job, as it does now.
    - *No batching.* Each call on the session is one `report` with one event, so the
      transcript, the rows and every in-process reader see what they see today, in order.
      The review argued for one report per message; a line written outside a message (the
      SDK's stderr, OpenCode's own lines) would then wait for the next one. Step 2's client
      can join calls. The list path is exercised by tests only.
    - *The relay's observer is the hub's* (7.8a, landed). The hub installs OpenCode's
      compaction counter when it builds the grant and the relay stops calling it once the job
      is done. An OpenCode session never assigns `compactions`. Named consequence, from the
      review of 7.8a: a request that lands in the scheduling step between the process's end
      and the status write is counted, where the harness had already removed the counter.
    - *Consequences to check in review.* In-process readers see a session's fields move at
      `changed()`, not at the assignment. Neither harness suspends between an assignment and
      its `changed()`, and the flush covers what OpenCode assigns after its loop. Wall-clock
      times cross as they are. The grant's `log_dir` is used on the job side as a scratch
      directory (OpenCode's config, the diff's scratch); Step 2 must give the runner one of
      its own. The hub's list of state fields sits beside the row's column list in `jobs.py`;
      7.11 gives them one owner or a test that they agree.
18. **`begin`, `finish` and `close`, as 7.9 is to build them.** Written before the build,
    reviewed as a design (Qwen4-35B, 2026-12-27) and revised here on what that review found.
    After 7.9 `run_job` takes the grant and the hub's acts and no `Job`. `Hub.live` stays one
    story longer: the front's `start_job` still hands the `Job` to its callers (`run_agent`,
    calibration, the tests), and that is 7.10's to change with the rest of the fronts. The rule for every choice below is
    that the transcript, the rows and their order stay what they are today.
    - *The grant's `job` entry* gains what the runner reads: cwd, isolation, harness, and a
      resume's earlier worktree. The grant's `probe_timeout_s` goes.
    - *`begin(job_id)`*, a coroutine, is the runner's first statement inside its `try`. The
      hub does what `run_job`'s first lines do today, in their order: status `running`,
      `started_at`, the row write, then the endpoint's metrics as they stand, kept on the
      live record. It answers `started_at`, which the runner's timeout and cancel wording
      reads. `wait_turn` is not changed: nothing suspends between its answer and `begin`'s
      first line, as nothing does today before the status is set. A cancel during the
      metrics read lands in the runner's `try`, as now. The interface table's older sentence
      that put this read on the first `state` event is retired by this point.
    - *`report` grows three things.* The `state` fields gain `worktree` and `run_cwd`, which
      the runner sends once the tree is made, with a row write, where it calls `changed()`
      today. A `clock` event carries the session's timeout; the hub sets the deadline on its
      own clock when it arrives (point 9). An `ended` event carries the status, the error
      and `finished_at` the runner decided, for memory only: it never writes the row and
      accepts only a terminal status. The runner sends it in one call with a `state` event,
      `write` false, of whatever the session still has assigned (OpenCode's result and error
      come after its last row write). That call replaces 7.8b's flush, is the first use of a
      list of two, and happens where the runner sets the status today, before anything in
      the ending suspends. The `[worktree]` and `[start]` lines stay the runner's.
    - *The ending is one shielded stretch, as now.* Everything from the `ended` call to
      `close` runs inside the runner's existing absorb-and-continue wrapper (`_to_the_end`),
      so a cancel that lands anywhere in it is counted and the job still settles. The
      runner's own lines there go through a guarded log on the `Session` that never raises,
      the job side's copy of `Job._log_safe`'s rule.
    - *`finish(job_id, diff)`*, a coroutine. The runner first reads the diff facts from its
      own tree and sends one of four shapes: nothing (the job had no tree), unread (the tree
      could not be read), the changed names with the diff text, or the names with the size
      alone. The hub does the finish step's first half: the metrics delta, the gates, the
      speed sample, the curve, and the transcript lines those write today, the "could not be
      read" line among them. It never raises.
    - *The diff's size* (built in 7.9a). Over 4 MiB of diff text the runner sends the names
      and the size but no text. The hub records the gates that read the text as null and
      says so in the transcript; the gates that read only the names are still judged. The
      limit decides what is sent, not what git reads. A job that is not evidence (a cancelled
      one) now pays one diff read at its ending. In one process nothing is compressed; that is the transport's, in Step 2.
    - *The tree is the job side's.* Reading the diff and finishing the worktree are git
      calls in the builder's repository. `git`, `tree_diff` and `read_diff` move from
      `router/feedback.py` to `tree.py`, a job-side module of standard library only, with the
      file-list limit from `derive.py`, which imports it from there. The runner finishes the
      tree after `finish`, so the worktree's lines follow the gates' lines as they do now.
    - *`close(job_id, ending)`*, a plain call, is the runner's last: the worktree's final
      record. The hub writes the transcript row, sets the done event and writes the row,
      in that order, through the one settle (`hub/settle.py`). It never raises. The runner's
      late lines (a cancel absorbed during the ending) are sent before it, so they are in
      the transcript row as they are now.
    - *The queue's wake stays where it is*, in `turn_over` at the task's end. Point 15's
      aside that `finish` would take it over is retired: moving it would wake queued jobs
      before the tree is finished.
    - *What `report` does for a finished job* stays as 7.8b left it: no check.
    - *Named consequences.* The endpoint's metrics are read after the diff, where today
      they are read before it; the counters are the server's and shared, and the diff is a
      few git calls. A reader in the same process sees the worktree's finish-time record at
      `close`, where today it can see the thread's changes as they happen. A harness name
      the install lacks costs one metrics read before the job fails. The count of sessions
      at the start (`note_start`) is read by nothing, which the review confirmed; 7.9
      deletes the call. The gates still read a pointer brief's file from the job's directory
      on the hub side; 7.10's design note moves the brief's text (point 8). 7.9 touches
      `monitor/smoke.py`'s call of `run_job` to keep it working; 7.10 routes it through the
      interface.
    - *As built (7.9b, 2026-12-27), three corrections from its reviews.* `close`'s ending
      carries the runner's decision as well as the worktree: `status`, `error` and
      `finished_at`. The `ended` event was the decision's only carrier, and when that one
      call failed `close` wrote a `running` row and the job held its slot for good (race
      review, reproduced by making the call fail; in one process it cannot fail, across a
      network it can). `close` alone now ends a job: an ending that names none of the
      runner's four statuses, or is not a mapping, ends a live record as `failed`. What a
      lost `ended` call still costs is the state that rode beside it, such as a result
      OpenCode assigned after its last row write. Second, the sentence above about a
      harness the install lacks was short: it costs two metrics reads, and on an endpoint
      that answers them the failed job gains a `[metrics]` line and filled metric columns.
      Third, a failed diff read's `[feedback-error] diff:` line now comes before the
      `[metrics]` line, which follows from reading the diff first.
    - *Found in both trees by the same review, not caused by this story.* A lone surrogate
      character in a Bash command or a result makes every later row write raise
      `UnicodeEncodeError`, which `Job._row_update` does not catch, and the row stays
      `running`. A stall scan suspended in its probe while the session ends writes a
      terminal row before the finish step. The done event is not set when the transcript
      row, the transcript file and stderr all fail together. A database locked past the
      busy timeout during the last write leaves the row `running`, with no retry. The first
      three were closed by 7.9c (a0ae617), the fourth by 7.9d (f870e57): the hub's tick
      retries a settled job's failed row write six times, then one line says to restart.
      The transcript row is not retried; the file is still there and readers say so. Left
      by 7.9c's review: a transcript line holding a lone surrogate still fails its job (the
      file is written strictly), and two statements still raise on such text without
      stranding a row (a tool call's id, a request row's overflow text).

19. **The remaining fronts (the design note point 8 promised; 7.10, 2026-12-27).** Written
    from an inventory of every remaining use across the boundary (`t/INVENTORY-7.10.md`,
    fifteen gaps) and revised on its review (`t/REVIEW-7.10-design.md`: the first draft's
    five calibration acts could not carry the runner's loop, its order left calibration
    broken between two stories, and two of its sentences about today's code were false).
    7.10 is six stories and ends with `KNOWN` and `KNOWN_LIVE` empty.
    - *Who builds the hub (7.10a).* `server.py` creates the store, the relay and the config
      loader at import and hands them to `Hub` as three callables. A hub-side module,
      `hub/boot.py`, takes that over: `boot.local()` answers the process's one `Hub`, built
      on first call with its store, relay and loader. The front imports `localagents.hub`
      and nothing else of the hub side; `server.store`, `server.shim` and `server._reg` go.
      The three callables stay inside `Hub` as they are: in step 2 `boot` is what the hub
      process runs, and a front gets a client instead. Hub-side code that needs the store or
      the relay itself asks `boot` for it. `tests/conftest.py` resets `boot` per test where
      it replaces `server.store` today, and tests reach the store through one helper.
    - *Launching a job is one job-side module (7.10a).* `start_job`, `_queue_then_run`, the
      table of tasks, the acts object and `JobRefused` move from `server.py` to `launch.py`,
      because three fronts launch jobs: the server, calibration and the smoke. `start_job`
      answers the submit reply's id and `_queue_then_run` takes the id. `Hub.live` is
      deleted. The beat loop moves there too as `launch.keep_alive()`: every process that
      opens a session has to beat it, and today the calibration command borrows the
      server's private starter.
    - *Calibration and the router's tools keep working through 7.10a.* They are hub side
      until 7.10e, so 7.10a rewires their uses of the server by the shortest road:
      `launch.start_job`, `launch.JobRefused`, `launch.keep_alive`, `boot`'s store and relay,
      and `wait_admitted`.
    - *Waiting for admission (7.10a).* `Hub.wait_admitted(job_id)` answers
      `{"admitted": bool}` when the job is admitted or settled. Its body is
      `jobs.wait_through_queue` with no reporter, in `hub/waits.py`. Calibration is its
      caller; the server's blocking waits already go through `wait`, which reports progress.
    - *Small moves (7.10a).* `resolve_brief` and `BriefUnresolved` move from
      `router/decision.py` to `brief.py`, standard library only and shared, as `tree.py` is;
      the router imports them from there. `server._TERMINAL_STATUSES` is deleted and the two
      tests that pin it (`tests/test_3_11a.py:674`, `tests/test_query_plans.py:127`) pin
      `jobs.TERMINAL_STATUSES`. `open_session` fills the config path itself when the caller
      gives none. The front's startup prune is deleted: the tick's first sweep is the same
      act.
    - *The brief's text rides with the job (7.10b).* The front sends `brief` with every
      submit, as it does today: `{"text"}` when the pointer was read, `{"error"}` when it
      could not be. What changes is the hub: it keeps the text on the live record for every
      job. A routed job with `{"error"}` is refused as today. A named job with `{"error"}`
      keeps its task as the text, which is what the gates fall back to today. The gates read
      the record; `feedback._brief_text` and its read of the job's directory go, and so does
      `dispatch.route`'s unused fallback read. No column: the gates run while the record is
      live. Named consequence: the gates judge the brief as it was at submit, where today
      they read the file again at the finish, so a pointer file edited, created or deleted
      while the job runs is judged differently.
    - *`status_view()` (7.10c).* `collect` moves to `hub/status_view.py` with everything
      only it and its helpers use, keeps its `(now, conn)` arguments and its pair of
      results, and `Hub.status_view()` answers the same read as `{"entries", "loads"}`,
      taking no caller (point 7). The status line runs every few seconds in its own short
      process and has 100 ms: importing `hub/core.py` costs 105 to 120 ms against 25 to
      28 ms for `status.py` (measured three times by the review), so the status line imports
      the module's function directly. A test holds the module's import cost. The module
      imports what `status.py` imports today and nothing of the job side. The helpers both
      sides use (`_job_root`, `_n`, `with_queued`, the sample's reader and its text) move
      with it, and `status.py` imports them from there by name, so the tick and the monitor
      still find them on `status` and there is no cycle at load. The renderer catches every
      exception of the read where it lists five types today (two of them for a corrupt row's
      values, one for the directory): its rule is that it never prints a traceback, and one
      type it did not list, a `TypeError` over a corrupt value, prints one today. Two pure
      functions leave forbidden modules for shared ones: the process-ancestry walk
      (`db.session_pid`) and the elapsed-span rule (`derive.elapsed_span`); `db` and
      `derive` import them back.
    - *The router's tools call acts (7.10d).* Six of the seven tools keep their argument
      checks, their file reads and their replies' wording, and call acts whose bodies are
      the rest of today's tool, moved to `hub/routing.py`: `definitions_get()`,
      `definitions_save(document)`, `dry_run(briefs)` with the briefs as `{name: text}` (as built: `dry_run(document, briefs)`,
      the briefs a list of `[name, text]` pairs, because a path the caller lists twice is
      scored twice, which a map lost; found by the story's review),
      `preflight(request)` with the brief's text in it (the act answers the `avoid_job`
      refusal, which needs the store), `scorecard_view(request)` with `recompute` and the
      installed set's version in the request, `explain(job_id)`, `queue_view(request)` with
      the endpoint filter in it, `drop(job_id)` and `verdict(request)`. The tools' own
      database connection goes; the process's hub is `boot.local()`. For `verdict` the tool
      first asks `job_brief(job_id)` for `{"task", "cwd", "ticketed"}`, reads the pointer
      when the job has no ticket or the verdict carries a correction (both branches read it
      today, `feedback.py:613` and `:653`), and sends `brief` as `{"text"}` or `{"error"}`.
      The hub decides as today: without a ticket an unreadable brief is the refusal, and for
      a correction it falls back to the task. `feedback.apply_verdict` stops reading files.
      The `calibrate` tool waits for 7.10e, so `router/mcp.py` joins `JOB_SIDE` there.
    - *Calibration is a front that asks the hub for its state (7.10e).* The runner's loop
      (`calibrate.run`) stays where the fixtures, the trees, the sessions and the checker
      are. It reads the store in a dozen places, before and inside the loop, so the acts are
      cut around what it asks, with bodies in `hub/calibration.py`:
      `calibration_plan(request)` does everything up to the estimate and answers the facts
      the estimate is computed from (the endpoint checks and their refusals, the opening
      probe, the scorecard row unless a reset is asked, the capacity curve and the
      throughput probe that fills it, the row's speed factor, a resumed run and its finished
      probes, an open run on the endpoint for the tool's "already running" answer, and the
      two config values the probes need, `allowed_tools` and `max_turns`). It writes what an
      estimate writes today and no run. `calibration_open(request)` does the reset when
      asked and writes the run row. `calibration_state(run_id)` answers the run's results:
      the loop's four reads (earlier results, the seconds for the revised estimate, the
      unreliable set, completeness) become pure functions over that answer.
      `calibration_result(run_id, result)` and `calibration_facts(run_id, facts)` write.
      `calibration_close(run_id, outcome)` does the terminal writes and the pass and answers
      the row's fresh speed factor. The foreign-load sample during a probe's wait reads the
      endpoint through `fleet_view`. The runner waits with `wait` in its `job` form, which
      holds a job at its cap until it settles where the store's own wait returned at the
      cap; `job_log`'s error answers read as an empty transcript, as today's helper does.
      The run's lock file stays with the runner (point 9). The command and the tool open a
      session with `open_session` and keep it alive with `launch.keep_alive`; named
      consequences: opening a session sweeps lost jobs, which the calibration process did
      not do, and an estimate-only run no longer starts the relay it never used.
      `calibrate.py` and `router/mcp.py` join `JOB_SIDE`.
    - *7.10e as cut for its builds, after a check of the bullet above against the code
      (`t/REVIEW-7.10e-design.md`, which gives each act's request, reply, refusals and
      body by line).* Three builds, the suite green between them. First, the five acts
      that read no config (`calibration_open`, `calibration_state`, `calibration_result`,
      `calibration_facts`, `calibration_close`) with four pure functions over the state's
      one reply shape, and the runner's loop rewired to them; the calibration tests' own
      connection is re-pointed at the database the hub writes. Second, `calibration_plan`,
      the fronts and the config seam of about 25 tests. Third, the module's move out of
      `router/` and the boundary lists. Decisions the check asked for: a config failure is
      a `config_error` reply from `calibration_plan`; the request carries the tier's planned
      probes so `no_probes` is refused where it is today, before any write;
      `calibration_close` answers the run's final status beside the speed factor; the
      tool's "already running" check keeps writing nothing, through a seventh, read-only
      act, `calibration_running(endpoint)`; the foreign-load sample reads one endpoint
      through a new act, `endpoint_load(name)`, because `fleet_view` probes every endpoint
      and re-reads the config and the scorecard for two numbers; the `--recompute` command
      goes through `scorecard_view`. The runner moves to `localagents/calibrate.py`; the
      set's loader (`load_set`, `Probe`) becomes a shared module of standard library and
      `yaml` only, so `hub/fleet.py` reads the installed set without importing the runner;
      the `sets/` directory stays where it is. Named consequence: a refused calibration
      command now opens a session first, so it sweeps lost jobs and leaves a server row.
    - *The smoke goes through the real path (7.10f).* `monitor/smoke.py` takes its hub from
      `boot.local()`, opens a session, keeps it alive and launches its job through
      `launch.start_job` like any front, so the job gets a queue entry and an admission,
      where today it is a bare record with a grant built by hand. Its own store, relay,
      acts object and beat loop go. It submits with `admit="now"`: on a busy endpoint the
      smoke says the endpoint is busy and that the job check did not run, where a queued
      smoke would wait without a deadline. Its checks read through `job_record`, `job_log`
      and one new view, `job_requests(job_id)`, the count of the job's request rows by
      status. Its direct requests to the endpoint are the monitor's own and stay.
    - *As built (7.10f), and one thing for step 2.* A job still running when the smoke's
      wait reaches its cap is cancelled before the smoke leaves (`launch.cancel`). Found by
      its review and left: `open_session` does not clear a row already marked stopped, so a
      second session opened in one process has its jobs marked lost at admission. No
      command does that today; a long-lived hub will.
    - *Order.* 7.10a first. 7.10b and 7.10c on two lanes after it (they share no source
      file; both edit the boundary test's lists). 7.10d after 7.10b (both edit
      `router/feedback.py`). 7.10e after 7.10d (both edit `router/mcp.py`). 7.10f needs only
      7.10a and can run beside 7.10d.
    - *Not in 7.10.* The hub keeps `Job` as its live record. `Hub`'s three callables stay.
      The lists of state fields and the "job is live" rule get their one owner in 7.11.

## Single owners

| fact | today | owner after |
| --- | --- | --- |
| a session's liveness, and the 60-second window | three rules (`status.py:269-274`, `jobs.py:695-698`, `queue.py:49`) and four copies of the number (`jobs.py:103`, `status.py:29` and literals at `:272`, `:327`, `monitor/read.py:26`) | one small module the status line can import; the two pid readings (lenient and strict) stay as named functions there until step 2 removes pids |
| an endpoint's occupancy and its waiting entries | `queue.py:65-70`, `:172-198`; restated at `status.py:211-233` and `dispatch.py:241-262` | the same module's SQL fragments, imported by all three |
| a job's elapsed time | seven copies (`server.py:304`, `:412`, `:593`, `:1283`; `jobs.py:459`; `derive.py:815`; `status.py:403`) | one function |
| the job record | `Job.summary` and `derive.summary_from_row`, held equal by `tests/test_summary_db.py:196` | one builder, fed by the row or by the live record's mapping of the same columns (design review, 11) |
| a job's log directory | made at `jobs.py:589`, re-derived at `derive.py:791` and `server.py:1460` | the hub's path helper; the record still shows it |

## Deliberate changes

Everything else behaves as before. These do not, and each is pinned by a test that names
this section:

1. A queued job's cancel is one transaction (the audit's `cancel_job` Act B).
2. A progress line for a job that has finished and not yet settled stops counting at its
   finish (`server.py:304-308` ignores `finished_at`).
3. Two concurrent `register_endpoint` or `set_sampling` calls no longer lose an update.
4. A session re-invoked after its result, whose held-open line the stall scan had overwritten
   with its notice, shows "re-invoked after its result". Before 7.8b the notice stayed until
   the next message that wrote an activity. The harness now reads its own record, not the
   hub's, and the session is no longer stalled at that point (review of 7.8b, 2026-12-27).
   The stall scan skips a held-open job today, so the overwritten state is reached only by
   another writer of the activity line; the test writes it by hand and says so.
5. `definitions` (dry run) and `preflight`, asked with both an unreadable brief and no router
   entry in the config, answer `brief_unresolved`, where today they answer
   `no_router_entry` or `config_error`: the tool reads the caller's files before it calls
   the act that reads the config (7.10d).
6. `verdict`, asked about a job the store does not hold while the config cannot be loaded,
   answers `unknown_job`, where it answered `config_error`: the tool asks `job_brief` about
   the job before the act that loads the config (7.10d, as built).
7. Calibration through the hub (7.10e build 2): a refused calibration command or tool call
   has opened a session first, so it has swept lost jobs and left a server row; an
   estimate-only run starts no relay; a probe's job at its cap is held until it settles (the
   hub's `wait` in its `job` form); a run refused for `no_probes` leaves no lookup rows; the
   command's refusal of an unknown or router endpoint prints the runner's line
   (`unknown_endpoint: ...`) and its config failure line carries the exception's type name;
   the tool, asked with a broken config while a run is open, answers `run_in_progress`; the
   manifest is loaded before the endpoint is checked, so a broken manifest beside an unknown
   endpoint raises where it was refused.

## The boundary test

`tests/test_hub_boundary.py`, written first (story 7.0) and tightened by every story after:

1. **Imports.** For each job-side module, the test parses the file and lists every import of a
   forbidden module (`sqlite3`, `localagents.db`, `localagents.derive`, `localagents.jobs`'s
   store half, `localagents.router.*`, `localagents.registry`). The violations of today are
   written into the test as a list. The test fails on a violation that is not on the list and
   on a list entry that no longer occurs, so the list can only shrink and a story that clears a
   module must delete its entries. Story 7.11 lands with the list empty.
2. **A fresh interpreter.** As `tests/test_monitor_boundary.py` does for the monitor: importing
   the job-side modules loads no hub-side module except through `localagents.hub`. Enabled by
   story 7.11.
3. **Data only.** A wrapper around `Hub` that passes every argument and every return through
   `json.dumps` and `json.loads`. A conftest switch runs the whole suite through it. An act
   that hands back a row, a `Job` or a dataclass with a connection fails here.

## Approaches considered

**A facade over the store only.** Keep `Job` as the shared object and move its SQL behind a
gateway class. Smallest diff. Rejected: the job side would still hold the object the hub
mutates, nothing would be data-only, and the queue, the router and the config would still be
called directly from the tools. It formalises one of the five crossings.

**The network hub first, boundary as a by-product.** Rejected by the verdict of 2026-12-26:
the boundary pays on one machine and carries no new failure modes; the daemon does not.

**The interface of acts, in process (chosen).** Each story moves one group of acts behind
`Hub`, deletes the direct calls it replaces and shrinks the test's list. The package works and
the suite is green after every story.

## Stories (Epic 7)

Each story is one worktree cut from main, one builder, one reviewer of a different model, and
lands through `tools/land.sh` with the suite green. Every brief carries the one-owner sentence
and "the test's list may only shrink".

| # | story | size and lane |
| --- | --- | --- |
| 7.0 | This spec; `tests/test_hub_boundary.py` part 1 with today's violations listed; the empty `hub/` package | coordinator |
| 7.1 | Liveness: one module, one window, the three rules as named functions; `status.py`, `queue.py`, `jobs.py`, `monitor/read.py` call it | small, one area |
| 7.2 | Occupancy and waiting entries: one set of SQL fragments in the same module; `queue.py`, `dispatch.py`, `status.py` use it | small, one area |
| 7.3 | Elapsed time: one function. The job record: one builder from the row; `Job.summary` goes | medium; the builder first proves which in-memory fields can be ahead of the row |
| 7.4a | `Hub` with the job reads: `job_record`, `list_jobs`, `job_log`; the three read tools become fronts, own-or-foreign moves inside; the data-only check (boundary test, part 3) wraps every act from here on | medium |
| 7.4b | `wait`: the two wait tools, `run_agent`'s wait and `cancel_job`'s settle hold become fronts | large; waits are race-shaped, so the review constructs them |
| 7.5 | Session acts and the hub's own tick: `open_session`, `beat`, `close_session`; the sampler, stall scan, repair and lost sweep move behind them | medium |
| 7.6 | Fleet and config acts: `fleet_view`, `register_endpoint`, `set_sampling` with the file lock, `complete` | medium |
| 7.7a | `submit`: `start_job`'s decision, record and first admission behind one act, resume included; the front resolves the brief text; the transitional accessor arrives, counted by the boundary test | large |
| 7.7b | `wait_turn` and `cancel`: the queue's wake loop behind an act, the turn in the live record (design review, 3), the one settle (4) | large; admission and cancel are race-shaped, so the review constructs them |
| 7.7c | The grant: `submit` resolves the session's settings against the config and `wait_turn` hands them over as data (design review, 1); `run_job` and the harnesses stop reading the config and the resolution | medium |
| 7.8a | Moves that clear the harnesses' way to `report`: the relay's request observer (OpenCode's compaction counter, `harnesses/opencode.py:205`) to the hub side; the pure line helpers the session and the readers share (`activity_line`, the held-open lines) and `state_dir` to a home both sides may import | small |
| 7.8b | `report` (design review, 17): a harness's `Session` apart from the hub's live record; state, tool and log events; the harnesses stop importing `jobs` | medium |
| 7.9a | The tree is the job side's (design review, 18): `git`, `tree_diff`, `read_diff` and the file-list limit to `tree.py`; the runner reads the diff facts and hands them to the gates, with the 4 MiB limit; the worktree helpers take plain data, not a `Job` | medium |
| 7.9b | `begin`, `finish`, `close` and the `ended` and `clock` events (design review, 18): the runner off the `Job` | large; the ending is cancel-shaped, so the review constructs it |
| 7.9c | Three ways a row could stay `running` that the 7.9b race review reproduced in the old code too: text sqlite cannot encode, the done event behind a failing transcript row, the stall scan writing after its probe | small |
| 7.10a | The hub is built by `hub/boot.py`; launching a job is `launch.py` and answers an id; `Hub.live` deleted; `brief.py`; `wait_admitted`; calibration and the router's tools rewired to keep working (design review, 19) | large: about 210 test lines move by script |
| 7.10b | The brief's text rides with the job; the hub stops reading the job's directory for the gates (design review, 19) | small; it changes what the gates judge, so it has its own review |
| 7.10c | `status_view` and the status line off the store (design review, 19) | medium |
| 7.10d | Six of the router's tools over nine acts and `job_brief` (design review, 19) | medium |
| 7.10e | Calibration as a front over acts that answer its state; `router/mcp.py` and `calibrate.py` join the job side (design review, 19) | large: three builds (the config-free acts and the loop; the plan, the fronts and the config seam; the move) |
| 7.10f | The smoke through the real path (design review, 19) | medium |
| 7.11 | Close: the list empty, parts 2 and 3 of the boundary test on for the whole suite, docs, handoff, retrospective | coordinator |

7.1 to 7.3 do not depend on the interface and can start at once. 7.4 onward run in order.

## As built, and what Step 2 inherits (2026-12-28)

Step 1 is done: stories 7.0 to 7.11 are landed (`2ebf25c` to `1a8e60b`). `Hub` has 40 acts.
The job side is `server.py`, `router/mcp.py`, `calibrate.py`, `status.py`, `launch.py`,
`runner.py`, `harnesses/`, `clients/` and the shared modules (`brief.py`, `tree.py`,
`shared.py`, `probeset.py`); the boundary test's list of exceptions is empty and its three
parts run in the suite. The monitor (its smoke included), the d3 server and `localagents
check` are hub side and read the store directly.

What one process still hides, for whoever designs Step 2:

- The grant's `log_dir` is a path on the hub's disk that the runner writes into (the diff's
  scratch, OpenCode's config, the transcript the harness appends through `report`). A runner on
  another machine needs a directory of its own.
- The relay's address in the grant is a loopback port of the hub's process.
- `launch.py` holds the job's task and calls `wait_turn`, `begin`, `finish` and `close` as
  local awaits. Over a network a lost `close` leaves the record to the hub's own timeouts;
  point 18 says what each lost call costs today.
- `open_session` on a process whose earlier session was closed does not clear the row's
  `stopped`, so the second session's jobs are swept as lost. No command opens two sessions; a
  long-lived hub serving many will.
- The calibrate command and the smoke never close their session; the liveness window ends it.
- A settled job's last row write is retried by the tick (7.9d); its transcript row is not.
- A transcript line holding a lone surrogate still fails its job at the row write.
- `calibration_plan` can run for as long as three completions take (minutes on a slow box),
  and `wait` holds its caller for a job's whole life: both need a transport that keeps a call
  open that long, or a poll.
- Writing the ticket's `admitted` inside the admission's transaction (point 15) was left: it
  changes the admission path and no defect stands against today's order.
- `db.py`'s v9 migration spells the live statuses itself; it cannot import their owner.
- The look that `run_agent` requires (story R2) is remembered per hub, which is per client
  while each client has its own process. A hub serving many sessions must remember it per
  session, or one caller's listing covers every caller's jobs.
- The boundary test's import scan reads import statements; an `importlib` call is seen only by
  the fresh-interpreter part, and only if it runs at import.

## Open, for the operator

- The two pid readings differ on a pid owned by another user (lenient says alive, strict says
  dead; audit Part 5). This design keeps both. One rule would be simpler; which one is a
  behaviour decision.
- `verdict` cannot read a pointer brief from another machine. Passing the text in the call
  fixes it for a caller that has the file; storing the resolved brief with the job would fix it
  for every caller and needs a schema change, so it is left for step 2.

## Operator decisions for Step 2 (2026-12-28)

Step 2 is not approved: "Thinking about it still - so no build yet - the tradeoff is simplicity
vs complete knowledge." These answers bind a design if one is asked for.

- Transport: HTTP.
- Hub down: a runner refuses to start a job. "It's only a slight difference from the MCP not
  running anyway."
- Security: "a single token that can be generated/regenerated by the hub machine, and then just
  copied into the yaml file on the remotes."
- Existing stores: left to the coordinator ("Your call"). The call: the hub starts from the
  store of the machine that becomes the hub; every other machine's store is kept as a file and
  not merged. Row ids are per store and the scorecard rows of two stores measure the same
  endpoints, so a merge is one-off code that produces duplicates.
- A remote machine's config: the operator, same day: "the remote machines don't need to hold
  the full fleet information - they should pull it from the hub and only have the pointer to the
  hub." So a remote's yaml holds the hub's URL and the token and no endpoint entries. Step 1
  already makes this possible: the job side cannot import the registry (the boundary test's
  forbidden list), an endpoint's URL and key never reach it (`complete`, and the grant of point
  18), and `fleet_view` is the fleet as data.
- Who it is for, the operator, same day: a workgroup sharing one hub, with the single monitor
  view as the main value, and the router later. Open for a design: whether any member may
  change the fleet through `register_endpoint` and `set_sampling`, or only the hub machine.
