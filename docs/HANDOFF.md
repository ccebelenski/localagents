# Handoff

Resume note for the next session. Rewritten at every session close; history is in git.

**2026-12-30: three terminal commands, a registry fix and the calibration indicator are landed,
NOT pushed.** Main at the commit this note rides on, suite 2361 passed, 1 skipped,
schema 14 unchanged. The remote's tip is still 17a64df. Table, job ids and what is left open:
`docs/EPICS.md`, "Terminal commands for the monitor and the fleet".

- `localagents monitor start | stop | restart | status` runs the monitor detached; `start`
  opens no browser unless `--open`. `tools/monitor.sh` is gone. The operator tested the four
  on the real install: no anomalies.
- A page left open across a restart reloads once when the server's build changed.
- `localagents list` prints the fleet in a terminal from the same function as `list_models`.
- An endpoint with a null or non-string `base_url` is a bad entry and no longer a crash.
- The monitor's state dot wears a ring for the model's calibration (slate none, green
  calibrated, yellow needs recalibration, pulsing yellow calibrating); `localagents list`
  prints a glyph after `up`; `list_models` carries `calibration` per model. The operator has
  not yet seen it on the real page: their monitor (started before the landing) needs
  `localagents monitor restart`, and an open page then reloads itself.
- Running MCP servers carry the old package until reconnected (the registry fix and
  `list_models`' new `OSError` guard reach them only then).
- One worktree is open, `.claude/worktrees/cal-indicator` (landed; kept until the operator has
  looked at the page). The four earlier branches are deleted (operator: "we're done with those
  branches now"). The reviewers' reports and probes are kept in `t/review-2026-12-30/`.
- Step 2 (the network hub) is still on hold, as below.

**2026-12-29, session close: the operator put a pin in the work ("this is a good state for
now").** Main at 17a64df is the remote's tip, CI green on Python 3.12 and 3.13, suite
2157 passed, 1 skipped, schema 14. Nothing is running and no worktree is open. Step 2 (the
network hub) is on hold and needs the operator's decision and go. The entry below is the
session's record; what changed after it was written:

- R5 is pushed (the entry below says it is not).
- The project environment moved to Python 3.12.13 (SQLite 3.50.4, was 3.47.1): CI's newer
  SQLite words a query plan differently, and `tests/test_query_plans.py` failed there twice
  while passing here. The one pin that broke reads both spellings now (17a64df).
- A scorecard pass was run for all 16 live rows on the operator's word: about 0.6 s per
  endpoint, no model call. Only `completeness` moved (14 of 144 cells; it is the one dimension
  jobs feed), and none of the 13 verdicts counted, because a pass reads verdicts for routed
  jobs only. So a pass costs nothing; what limits it is what it reads. An idea, not approved:
  let verdicts on jobs dispatched by name reach the scorecard.
- Open, the operator's to choose from: the benchmark-set pile (harder tier, peer-graded
  advanced calibration, graded scoring, the review-clean fixture), the verdict idea above,
  Step 2.

**2026-12-28, later the same day: two stories after Epic 7 are landed (R1, R2), and the
operator answered Step 2's design questions without approving a build.** Main at the commit
this note rides on, suite 2140 passed, 1 skipped, schema 14. PUSHED 2026-12-29 on the operator's word ("we should
push to github after your check"): Epic 7 and R1 to R4, 87 commits beyond the remote's last tip. (The heading says two
stories; R3 landed after it was written, see below.)

- R1 (4d808b4): `list_models` carries a `record` per served model, the last 30 days from the
  store (`hub/record.py`). R2 (69bfb36): `run_agent` refuses a named model this server has not
  listed in the last 15 minutes (`look_first`); `list_models(brief=true)` is the short form;
  `defaults.require_look` turns it off (`hub/look.py`). Table and job ids: `docs/EPICS.md`,
  "After Epic 7". Reviews and probes: `t/reviewR1/`, `t/reviewR2/`. Running MCP servers need a
  reconnect to get both.
- Full live calibrations through the hub ran on the real store: ai1 and a first calibration of
  a new model, 14 of 14 each, runs complete, scorecard passes written.
- Step 2 is still undecided ("the tradeoff is simplicity vs complete knowledge"). The
  operator's answers (HTTP; hub down means refusal; one token generated on the hub and copied
  into the remotes' yaml; a remote holds only the pointer to the hub; a workgroup is who it is
  for) are in the hub spec, "Operator decisions for Step 2". No Step 2 work without a go.
- R3 (78e1fbd): a plain verdict is always recordable. `verdict(job_id, accepted)` is on the
  main server; where the brief cannot be scored it is stored unscored and counted in the
  record, and the scorecard does not read it. The coordinator records a verdict for every job
  it reviews (the server's instructions say so). Reviews: `t/reviewR3/`.
- R4 (507bfd2): the relay no longer forwards `defer_loading` on a tool. Found when the probe
  `tool-mcp-stats` timed out on two new builds; every earlier pass of that probe had called
  the tools blind. Open: the operator's calibrations run with Claude Code's tool search on and
  the coordinator's runs from inside a session do not, and why is not known. Calibrations of
  the two new builds should be rerun for that probe.
- R5 (f2336ad), landed after the push and NOT pushed: the calibrate command and the router
  server stop their session rows at exit, a reopened session is live again, and the relay's
  token count describes the request as sent. Local main is ahead of the remote by this story
  and its docs. Reviews: `t/reviewR5/`.
- Not built, and the reason: a periodic scorecard pass. The router design says "A pass is
  initiated, never implicit" and "The router never spends resources on its own" (§8), in the
  operator's words; a timer would reverse that, so it is the operator's to change.
- Unexplained: the operator's calibrations run the MCP probe with Claude Code's tool search on;
  runs started from inside a coordinator's session do not. Ruled out: the inherited Claude Code
  variables, the agent marker variable, the scratch state directory. R4 makes the probe's
  outcome the same either way.
- For the benchmark-set work (the operator: "just add it to the pile"): the `review-clean`
  fixture's `average()` has an unstated input contract and breaks its docstring on an empty
  generator, so a strict reviewer is marked down for a defensible finding. State the contract
  in the fixture when the set is next versioned.
- Discussed, nothing built: a peer-graded "advanced" calibration tier (different models grade
  each other's probes; the process is code; a model only breaks ties) and verdicts as routine
  evidence with a periodic scorecard pass. The requirements are in the memory note for the
  benchmark epic. The calibration set does not separate models today: 208 of 210 core results
  pass and 13 of 14 rows hold identical cells.

**2026-12-28: Epic 7, the hub boundary, is closed (Step 1 of the hub split).** Main at the
commit this note rides on, suite 2083 passed, 1 skipped, nothing pushed; schema 14, unchanged.
The operator's go was for Step 1 only ("After that we can step back and consider step 2
again"): **the next thing is that conversation, and no Step 2 work starts without a go.**

What exists now: `localagents.hub.core.Hub`, 40 acts that take and return plain data, is the
one way the job side reaches the store, the config, the queue and router and the endpoints.
The job side is `server.py`, `router/mcp.py`, `calibrate.py` (moved out of `router/`),
`status.py`, `launch.py` (starting a job from any front), `runner.py`, `harnesses/`,
`clients/`, and the shared modules `brief.py`, `tree.py`, `shared.py`, `probeset.py`.
`hub/boot.py` builds the hub for the process. `tests/test_hub_boundary.py` enforces the
boundary three ways (import scan with an empty exception list, a fresh interpreter per
job-side file, every act's data through JSON for the whole suite). The monitor, the d3 server
and `localagents check` are hub side and read the store directly. CONTRIBUTING.md has the
short version; the design is `docs/superpowers/specs/2026-12-26-hub-boundary-design.md`, whose
section "As built, and what Step 2 inherits" lists what one process still hides (the grant's
log directory and relay port are the hub's own; a second `open_session` in one process does
not clear a stopped row; two commands never close their session; the transcript row is not
retried; long-held calls). Its "Deliberate changes" lists the seven reply and behaviour
changes made on purpose. The story table with every build and review job is in
`docs/EPICS.md` under Epic 7; the retrospective is
`docs/retros/2026-12-28-hub-boundary.md`. Review records and probes are in the main tree's
untracked `t/` (`REVIEW-7.*.md`, `review7*/`).

Live checks on the last day, each against a scratch database: `localagents smoke` on one
endpoint (every line ok, after 7.10f and again after 7.11) and `localagents calibrate
<endpoint> --estimate` (exit 0; a session row, the lookup rows and the scorecard row, no run).
A full calibration run through the new path has not been run live. The running MCP servers
and the monitor carry the package they started with until reconnected.

Open and small, none blocking: explicit pytest file arguments that put a `tests/` root file
between two `tests/router/` files lose the router conftest's fixtures (the bare suite never
hits it); `run_agent`'s description advertises effort `medium`; `Registry.save` does not
fsync; the lenient and strict pid readings differ on another user's pid.

**2026-12-21: `backend: detect`.** Coordinator-built on the operator's go ("I switch ai2 around
between a few different backends and editing the models.yaml file just seems unnecessary busy
work"); it replaces the 2026-10-16 position that the kind is never detected, as an opt-in: an
entry that names its kind is read as before. Measured first: `check --url`'s reading matched the
declared kind on all four live endpoints (vLLM, Strata, Basalt, llama.cpp) and named Maya 1.2.35
on ai2 while the file still said llama.cpp (that entry was losing slot occupancy and queue depth
with no hint). The design: `registry.detect_backend` is the one reading of a server's own name
(`/health` service, `/v1/models` owned_by, `/metrics` engine.maya_version; never a shape), called
by `Registry.probe` for a detect entry and by `install_check.identify`. The probe writes the kind
into `Endpoint.backend` (`Endpoint.detect` keeps the declaration), so every reader after a probe
sees what the hand-edited entry would say: the job record, the store's endpoints row (one row per
engine, which keeps a box's llama.cpp calibration and history apart from its Maya ones and
reuses the rows the hand-edited entry made) and the monitor, whose tick now takes its row after
the probe for such an entry. A server that names nothing is `other` with a hint; a down entry
stays `detect`, or the last kind named in a process that saw it up. tests/test_detect.py pins
each engine's captured answers against the declared entry's probe. Reviews: DeepSeek-V4.1-Flash over b7c05b7 (job 500f4362, 81 constructed servers; two defects,
both for an entry no probe of the object had named: a monitor restarted while the box was down
filed its probes on a row keyed `detect`, and a reader that never probes, `monitor --no-collect`,
looked for that row and showed the box as never seen); folded by the same model (job 6d4e54ee) in
the commit this note rides on: `db.last_named_backend` is the one reading of the kind the store
last saw at an address (the engine row holding the newest probe; a row with no probe names
nothing, which the coordinator found at acceptance and pinned), `Endpoint.unresolved` the one
test of "not named yet"; the collector's tick files an unresolved entry's probe there and the
monitor's readers take a detect entry's kind from it on every read (`read.entry_backend`),
never writing the entry. Qwen4-35B-A3B over the fold (job 7d991a2d, probes under the review
worktree's t/review2/): no defect, the chain is closed. Left as they are, by ruling or as noted:
a box the store has never seen up under any engine keeps a `detect` row for its down probes;
between a swap's probe and its row a reader shows the previous engine for one tick; a detect
entry's history shows the current engine's era only, as a hand-edited entry's does; two
collectors on one store can disagree about a down box's row until the next up probe; a server
behind a proxy that rewrites `owned_by` or hides `/health` is read as `other`; a non-string
`backend:` in the file raises out of `Registry.load` (older than this work). ai2's entry in the
operator's models.yaml is `detect` since this date. The running MCP servers and monitor carry the
old package until restarted, and read a `detect` entry as `other` meanwhile.

**2026-12-14/15: `backend: basalt` and `backend: maya`; `backend_sampling` in list_models; the
monitor's PCIe and disk tiles read MB/s.** Eight commits, coordinator-built, 4cb0b81..e4ed0d7
(spec and plan under docs/superpowers/, with a same-day addendum in the spec). Main at the commit
this note rides on, suite 1721 passed, 1 skipped, nothing pushed. Both kinds are declared, like
the others: Basalt answers llama.cpp's `/props` and `/slots` and a JSON `/metrics` with its own
counter names and one hardware entry per GPU, which is folded into the existing GPU columns
(sums for memory, power and PCIe; the highest of utilisation and temperature; no schema change);
Maya answers in Strata's shapes and is read by Strata's parsers. registry.JSON_METRICS owns which
kind reads which parser. A declared strata, basalt or maya is no longer read as vLLM when
`/v1/models` carries `max_model_len` (ai1 was: one slot assumed where it has four).
`backend_sampling` is the server's own sampler defaults from `/props`, beside `sampling`
(set_sampling's). Measured live and recorded in the spec: Strata 0.1.70, Basalt 0.7.3 and Maya
1.2.9 all sample at those defaults when a request sends none, so the 2026-11-23 line below
("Strata greedy-decodes") describes an older Strata; on `/v1/messages` Basalt and Maya read only
`output_config.effort`, which the shim now writes there. The `_mb` unit is read from the values
(whole KiB for PCIe, fractional bytes for disk) and replaces ruling F of 3.2a on the operator's
word. Reviews: DeepSeek-V4.1-Flash over the basalt build (job ab4d03e8, six defects, folded in
2a35c17); Qwen3.8-Flash-Next over 489d61f..2a35c17 (job 2fadbe41, one defect, one possible and two
noticed, folded in d69b022);
Hy4-Flash over d69b022..e4ed0d7 (job 08313c5c; its probes are kept in the job's log directory
under review-t/): the non-finite guard covered two of vLLM's five gauges and not the
collector's own reading, a window or slot count could be `True` or 10**400, the reordered
overflow patterns let a maya-worded sentence take another server's numbers, and a captured
0.007 MB/s read "0.0 MB/s"; folded in the commit this note rides on (`parse_metrics` drops a
non-finite sample where the text is read, `registry._count` is the one rule for a count, the
earliest wording in a refusal is the one read, the tiles show "<0.1"). Qwen4-35B-A3B over that fold (job fcd570b5,
probes kept the same way): no difference on any real capture (3,190 comparisons, old module
against new), one defect in code the fold had not touched (the row builder's own integer rule
stored a gauge the probe refused), folded in the commit after it by making `rows._int` the
probe's `_count`; that last change is small and was read whole by the coordinator, with no
review of its own. Listed by that review and left alone, all older than this work: the
overflow reader takes a boolean `n_prompt_tokens`/`n_ctx` for a number (shim_wire.py),
shim_openai.py's usage fields the same, and a backend's oversized usage integer can raise out
of jobs.py's record_request; the earliest-wording rule reads a quoted refusal's numbers when
the quote comes before the server's own sentence (no captured message does this). The 2026-11-23 fold d20e869 was read whole by the coordinator and has no review
of its own on record. Not done: the monitor page has not been opened in a browser since the
tile change; Maya has no router prior of its own (it falls back as Strata does); whether
OpenCode retries on a Basalt or Maya overflow refusal is unmeasured. The operator's models.yaml
declares ai9 `basalt` and ai2 `maya`: the monitor starts fresh history rows for both at the next
MCP reconnect, and ai1 reports four slots from then.

**2026-11-23: reasoning effort and sampling parameters exposed; run_agent's argument text moved
into its input schema.** Two commits, coordinator-built (no local lanes): the change and its
review fold. `run_agent`/`local_complete` take `effort` (low | medium | high; the router 9d lever,
until now reachable only by calibration) and `sampling` (an allow-list of eight keys, laid over
per-endpoint/model defaults that the new `set_sampling` tool writes to models.local.yaml;
src/localagents/sampling.py owns the keys, the table and the merge). Live: Strata greedy-decodes
when no sampler is sent; ai1/ai2 now carry the model cards' presets (Qwen3.8-Flash-Next thinking,
Inkling 2 Mini). Each run_agent argument's text is its own schema description
(clients.RUN_AGENT_ARGS), which Claude Code never cuts (checked on 2.1.330); the description
budget is clients.DESCRIPTION_CAP = 4,096 (Claude Code's default since 2.1.296), so the
"run_agent description sits at the 2048 cap" item in the 2026-11-04 entry below is closed. Open:
the shim's per-request `levers_applied` note is computed but never stored (no column; it predates
this work). Reviewed by DeepSeek-V4.1-Flash (job 6aaf5835; t/REVIEW-4dd1df5.md, untracked): one
defect (an integer too large for a float raised instead of refusing) and one possible, both folded
in the review fold with the key and effort lists moved to one owner (sampling.py).

**2026-11-18 (evening): Epic 6 complete but for 6.9 (ON HOLD) and PUSHED to GitHub at the
operator's word ("Then I think the last step is to push to github, and let the world use it").**
Main at the commit this note rides on, suite 1613 passed, 1 skipped. Since the overnight entry
below: 6.8 policy translation, 6.10 docs (with a docs-vs-code audit), 6.11 the install
(INSTALL.md, a brief for the coding agent, and `localagents check`), 6.12 OpenCode's status
block (plugins/opencode, in the operator's own cli.json); each reviewed on a local lane and
folded (docs/EPICS.md Epic 6). The pre-push check: no secrets in the 130 commits; the only
home-directory paths are in captured test fixtures, as before. The operator's `local` server
was reconnected on 03d26a3.

**2026-11-18 (overnight, the operator away: "tackle 6.5, 6.6, and 6.7 without me ... Stop before
6.8"): Epic 6 through 6.7 is on main; a job can run in OpenCode.** Main at the commit this note
rides on, nothing pushed. This session was itself an OpenCode coordinator using the server (6.1),
and every review ran from it through the OpenCode relay on local lanes. Landed since 2026-11-17:
3.15 (fixed card width) and its fold; 6.1 (per-client text, OpenCode's relay); 6.2 (capture
fixtures); 6.3 (the harness seam); 6.4 (schema 14: `jobs.harness`, `jobs.owner_session`,
`mcp_servers.client` — the operator's store migrated, 436 jobs read `claude-code`); the shim's
`tool_reference` fix; 6.5 (tool kinds per harness); 6.6 (the shim's OpenAI version over a factored
relay core); 6.7 (the OpenCode harness: `run_agent(harness="opencode")`, verified live on ai2 and
ai9 with a resume). Every review found no defect in the rule as written (3.15, 6.1, 6.3+6.4, 6.5,
6.6+6.7) and each one's verified finds were folded; the 6.6+6.7 fold mattered most: OpenCode offered
its own worktree/session management tools to every job and a permission deny did not stop them
(one ran live) — the job's config now switches their plugins off, so an OpenCode job gets exactly
Claude Code's default seven tools; and the Anthropic shim code had been copied rather than moved
(the duplicate is gone). The record of every story is EPICS Epic 6. Epic 6 is complete but for 6.9 (ON HOLD): 6.12, OpenCode's status block, landed 2026-11-18, reviewed, and is in the operator's own cli.json (6.11, the install — INSTALL.md, a brief for the coding agent, with `localagents check` — landed 2026-11-18, rehearsed live and reviewed; 6.10, the docs, landed 2026-11-18 with a docs-vs-code audit folded; 6.8, the
policy translation, landed 2026-11-18 at the operator's go and was reviewed clean; 6.9 ON HOLD: the
operator is re-evaluating the whole router layer); the operator's open items:
OpenCode sometimes replaces a session's MCP process (cancel/resume from a parent may reach a server
that does not own the job), and the monitor at :8765 still runs the code it was started with.

**2026-11-16: the admission, queueing and display work is landed and live; the benchmark epic is still next.**
Main at 49b2383 (suite 1523 passed, 1 skipped), nothing pushed, no worktrees or branches left. It began on
2026-11-15 as a check of jobs queueing beside a free slot and grew to 12 code commits; the record, the finds by
finder, the operator's verdicts and what it cost are in docs/retros/2026-11-15-admission-queue-display.md. What is
true now: the bottleneck rule holds a slot only on a MEASURED curve point (per-point provenance in the curve's
JSON), and curves are refined from job speed samples under a fail-closed rule and belong to their served model;
the status line reports sessions over the capacity admission gates on; the blocking waits hold for the settled
record at their cap and count from admission (`wait_job` and `wait_jobs` too), and `cancel_job` uses the same
settle hold; a worktree is removed only when nothing in it would be lost and every finish-path git call is
bounded; the expected wait reads job history and lives on the queue entry (SCHEMA v13, the operator's real store
migrated); job records carry `diff_files` and `tool_mix` (read share, output tokens per call), and a Bash command
is stored up to 2000 characters, shown at 120; `run_agent(background_tasks=)` sets foreground-only per job
(`defaults.background_tasks`, default ON, the operator's call on the store's record), and a result held open by
background tasks is recorded as such. Operating notes: a schema bump on main migrates the shared store at once
(editable install, migrate on open, the status line opens it), so such a branch is parked until other sessions'
jobs drain, and every session reconnects after; new `defaults` keys must not go into a models.yaml while any
server runs older code. The other session (ANAS) had not reconnected when this was written. Open items and four
proposals for the operator (a review batch for the nine commits no second model has read, a hint about smoke
briefs, the curve thresholds, the name of `sessions.ours`) are listed in the retrospective.

**2026-11-04 evening: the router LIVE-TESTED on the operator's real store and ACCEPTED by the consumer; Epic 5
DONE.** Main at the commit this note rides on; suite 1301 passed, 1 skipped; nothing pushed ("No push because we
are not complete, but this epic is done"). The operator ruled the arc could not close on tests alone ("we really
can't close the arc until we've had a successful test, and then some working truth"), reconnected the server (the
real store migrated to v12), calibrated the four live endpoints with the shipped core set (56/56 probes pass), and
the coordinator added the `auto` entry to models.yaml at the operator's word, built `tools/d3.sh` (start, stop,
status, log) and ran the routed, queued, refused and dropped cases end to end; the consumer coordinator session
ran seven read-only probes and approved for use with two steering findings, both folded the same evening (a
router `model` with a forced real `endpoint` is now bad_argument; `avoid_job`'s text says routed or named). Two
live findings changed the design: the authored probe set gives every row IDENTICAL capability cells (the fleet's
floor, not the models; the benchmark arc's concrete case), and the §6 tie-break read 1.0 for every idle row so
config order chose; the predicted speed now divides the curve by the row's measured speed factor and the reason
names the level that decided. Also: `localagents --help` lists every subcommand; the weights' download is
documented; the health-wait guard. Open (the retrospective's list): N5, N7, the lost-reason strings, the expected
wait as a static prior, the unreliable rule blind to harness-host load, UNPROVEN without a store, the row-identity
gap behind model aliases (proposal recorded), the benchmark tiers and build tool, a read-only calibration readout,
d3 latency/depth on the monitor, a systemd unit; no `pools:` block. Next: a NEW epic, shaped by the operator, and the operator named why the push is held: "nobody can use the
product without real calibration - otherwise it's just a dumb router" (a clean install's calibration must
separate models: the benchmark set). Retrospective: docs/retros/2026-11-04-router-live-test.md (the operator's line: "real-ground
truth beats canned tests").

**2026-11-04: router phase 3 BUILT, reviewed and landed; the router is feature complete.** Main at the
commit this note rides on; suite 1298 passed, 1 skipped; nothing pushed (the operator gates the push: "nothing
gets pushed until we're feature complete on the whole", now met pending the operator's own read).
The day: the operator relayed four consumer requirements from the other coordinator session and
accepted two queue proposals (all in design §4/§7 as dated blocks); said "go" for wave 1 and went
AFK ("till the work and reviews are done"); Tasks 10-14 were built by Opus lanes in worktrees cut
BY HAND from main (the Agent tool's isolation=worktree cuts from the pushed tip, 51 commits stale:
three lanes killed within minutes; rule in the hints and memory), each reviewed construct-it by a
local model (DeepSeek, the 27B, Qwen Flash), fix rounds by the reviewer's model, two folds on
local lanes, the docs by Qwen with a blind read by the 27B, then the Opus whole-branch review
(dbb45b3..30c2dc8: 5 defects, 1 possible, 8 noticed; three of the defects lived BETWEEN modules
where no per-story review had an oracle) and fix wave 3 on Opus with a DeepSeek re-review. What
exists now: select.py (the §6 decision), queue.py (the database queue, atomic admission, pools,
the dropped status, schema v12), dispatch.py (route, the one-transaction job, the admission loop,
tickets, queue_view, the stall scan), feedback.py (gates, speed samples, verdicts), the exposed
facts on list_models and the status line, docs/router.md complete. Open (the ledger): N5 (the
wait_s clock one poll early after a failed admitted-write), N7 (admit=now can return a queued job
if mark_dropped raises), UNPROVEN has no store, the run_agent description sits at the 2048 cap,
the operator's real store has no calibration and no pools: block. Next: the operator's read of
phase 3 (the review's and the ledger's words are the map), the retrospective
(docs/retros/2026-11-04-router-phase-3.md, drafted), then the push of the whole router arc. Retrospective: docs/retros/2026-11-04-router-phase-3.md.

**2026-11-03, early: router phase 2 BUILT and landed; the live deliverable met.** Main at the commit this
note rides on; suite 1178 passed 1 skipped; nothing pushed (the feature-complete rule: phases 1-3 together).
Tasks 6-9 of docs/superpowers/plans/2026-11-02-router.md were built by local lanes in worktrees (Task 9 split
into 9a runner, 9b/9c/9d probes), each reviewed construct-it by another model, with an Opus whole-branch review
and a two-lane fix wave; every ruling, deviation and deferred minor is in the SDD ledger
(`.superpowers/sdd/2026-11-02-router/progress.md`, git-ignored; keep it). What exists: the scorecard
(src/localagents/router/scorecard.py: rows by endpoint name x served id, the evidence readers over calibration
results, verdicts and gates, the pass by interval censoring, notices), capacity in sessions and the throughput
curve (capacity.py), calibration-flagged jobs and `server.start_job` (the cal mark on the status line and the
monitor), the shim's thinking/effort levers, the calibration runner (calibrate.py: manifest loader, plan,
estimate, throughput probe, probe jobs in fresh materialised repositories, resume, locks, the facts probe five
ways, the pass at the end), `localagents calibrate`, the `calibrate` (background) and `scorecard` tools, the
stub MCP server (stubmcp.py) and fourteen authored probes under src/localagents/router/sets/ with their
checkers proven on stub and reference by the suite. LIVE: the reference row (the dense 27B on llama.cpp) was
calibrated end to end under a scratch store (t/live, not the real state dir): 14/14 pass after the fix wave,
571 s for the first thirteen, cells complexity 3, tool_use 3, computer_use 1, judgement 3, software_dev 2
(python 2); facts thinking on by default, the switch honoured, effort inert; the manifest now carries that
row's measured nominals and reference_tps 113.2. The operator's REAL store has no calibration yet: run
`localagents calibrate <endpoint>` on a quiet box when wanted. Not built: the gates and verdicts of spec §9
(so completeness, adherence and ceiling cells stay empty), routing itself (`run_agent(model="auto")` is still
`not_routable`), the benchmark tiers and the build tool. Deferred minors (ledger): `Job.summary()` hides the
calibration flag; endpoint_requests totals include calibration jobs; the levers note is dropped at the requests
INSERT; the calibrate tool's run_in_progress names no run id for an incomplete row's lock; a skipped lever's own
reason is lost; two simultaneous FRESH launches can each open a run; P3 (one high-band accept lifts a cell) and
whether a reject on an axis labelled 0 should count are the operator's calls. Next: phase 3 (Tasks 10-14:
selection, the queue, dispatch, feedback, surfaces) on the operator's go, then the retrospective and the push.

**2026-11-02, late: router phase 1 BUILT and landed.** Main at the commit this note rides on; suite
977 passed, 1 skipped (the live d3 test, run with `LOCALAGENTS_D3_URL`); nothing pushed (the
operator: "Nothing gets pushed until we're feature complete on the whole"). Phase 1 of
docs/superpowers/plans/2026-11-02-router.md (Tasks 1-5) was built by local lanes in worktrees
(Qwen3.8-Flash-Next on ai1/ai2, the 27B on llama.cpp), each reviewed construct-it by a different
model (DeepSeek on dgx1-a, the 27B, Qwen) before `tools/land.sh`; then a final whole-branch
review by Opus (4 Important, several minors), ONE fix wave (12 items, Qwen/ai1), one scoped
re-review (DeepSeek, all addressed), two coordinator folds. Landed: schema v10 + v11 (the
router's tables; the operator's real file is at v11 now), the definitions document (d3 takes a
score's criteria as an ORDERED LIST), `backend: router` entries (invalid entries marked, never
raised from load), the d3 client, `localagents d3 serve` (the `router` extra: torch, transformers,
accelerate; default port 8766, the monitor keeps 8765), `localagents router` (definitions get/set/
dry-run, score-only preflight), docs/router.md, README `### router`. Live: the d3 server runs on
the Ada GPU in ~22 s; all 135 stored briefs scored through the real client; undetermined rates at
the shipped bars (specification 100%, context_load 97%, computer_use 73%, complexity 67%,
software_dev 40%, tool_use 18%, language 16%) are input to the calibration set spec's thresholds.
The SDD ledger with every ruling and deferred minor: `.superpowers/sdd/2026-11-02-router/progress.md`
(git-ignored; keep it). Next: phase 2 (Tasks 6-9: scorecard + pass, capacity, calibration-flagged
jobs, the runner) on the operator's go; the calibration set's content (its spec is approved) feeds
Task 9. Open from the reviews (deferred, in the ledger): `_SUMMARY_HIDDEN` hides priority/
calibration/gates until Task 12; the monitor's collector treats a router entry as real until
Task 14; d3 without the extra reports "SystemExit: 2" on /health; `name:` key in an entry is a
TypeError; a real served id equal to the router's name listed first captures it.

**2026-11-02, the router design day.** Main at the commit this note rides on; nothing pushed since
cbb026c (the operator gates the push); no worktree, no lane running. In order: the d3 categorizer
spike (docs/spikes/2026-11-01-d3-categorizer.md, with its True-now on the complexity baseline); the
router design brainstormed and written (docs/superpowers/specs/2026-11-02-router-design.md), reviewed
the same day by Opus (design), Qwen/ai1 (plan) and DeepSeek/dgx1-a (schema) and FOLDED, with the
operator's calls (sessions not requests; fail-and-resubmit, no re-route; unknown cell = zero; admit
queue|now|force; stalled session = probe + notice); the plan in three phases
(docs/superpowers/plans/2026-11-02-router.md: infrastructure 1-5, calibration 6-9, routing 10-14);
the probe-as-job spike (docs/spikes/2026-11-02-probe-as-job.md); the calibration set spec
(docs/superpowers/specs/2026-11-02-calibration-set-design.md), approved as written "until we have
ground-truth". Execution method: subagent-driven, the lane process. **No build "go" has been given.**
Resume: read the two specs and the plan; phase 1 starts on the operator's go; Epic 5 in EPICS is
written by plan Task 14.

## 2026-10-30, afternoon (the 3.9 codebase review pass; the operator watching the page)

**State.** Main at the commit this note rides on; suite at 690; nothing pushed (the push is the
operator's call). Schema is at version 8 (v7: the `jobs_finished_at` index; v8: the
`transcripts` table). Every finding of the day is in `docs/EPICS.md` under "3.9 Codebase review
pass" (doors A–E) and "3.7 Presentation pass" (3.7t–3.7w), each verbatim, each with its
disposition and the fold's job record. Memory: `~/.claude/.../memory/monitor-mvp-state.md`.

**What happened today, in order.**
- The operator: "push a full codebase review pass to ai1" → doors A (MCP request path), B (jobs,
  storage), E (every statement's query plan) by Qwen/ai1; C (monitor server) by DeepSeek/dgx1-a;
  D (page) by Qwen/ai2 — read-only, probes under `t/`, every finding verified by the coordinator
  at its line, the reviewer then fixing its own findings (ruling (a)), landed with
  `tools/land.sh`, each fold reviewed by a model that did not build it.
- Landed folds: A1 (`wait_jobs` dedup); B1–B3 (runner's finish over a missing tree, the kept note,
  `run_cwd` on an absorbed cancel); E1–E3 (schema v7, the live-jobs predicate, plans pinned in
  `tests/test_query_plans.py`); C1/R1/R2/C2/T1/T2 (typed history-cache keys bounded to the five
  page ranges, seed refusing a live collector's database, the 7 d history read as three bounded
  statements, byte-identical body, reviewed clean by Qwen); D1–D5 (the endpoint page's liveness
  through an explicit `onSnapshot` hook — it had watched a dead span since 3.7r and never
  refreshed; the vanishing-card throw; `tools/smoke/drive.mjs`, `range.js`).
- Stories from the operator's words: 1.12 transcripts in the database (schema v8, written once at
  completion, readers row-first, no purge rule: purge and an analytics path are open items, "TBD");
  3.7u no ellipsis on the cards (Opus: a measured column floor that only rises; capped lines
  scroll barless; `ep-line` on every one-line card text) and its fold 3.7u-fix; 3.7w the tab's
  memory (`tools/smoke/mem.mjs`: the page owns no leak).
- Incident: a 3.9B probe forgot the state-dir redirect and `prune(1)` deleted 66 real job
  directories (19 database jobs' transcripts; the operator: development data, nothing valuable).
  Fix: `t/conftest.py` committed (the `.gitignore` re-includes it), so every probe lane carries
  the redirect. The transcripts table (1.12) is the durable copy from now on.

**2026-11-01, the day (the operator present): README for the push; the width bug.** Main at the
commit this note rides on, suite 912, clean, nothing pushed, no worktree, no lane. In order: 3.13
(the seed states) DEFERRED, not built — the operator: "I think the page work is done - The saying
that comes to mind is 'perfect is the enemy of good enough'"; ruling (r) stands, the next page story
that needs a seeded state grows the seed by that state (EPICS 3.13 True-now). Then 3.14, the README
made solid before the push (EPICS 3.14, the operator's words verbatim there): rewritten by the
coordinator from a docs-versus-code audit (quick start 1-7, a Backends section with the flag
defaults quoted from `llama-server --help` — `--jinja` and `--slots` are on by default, `--metrics`
and vLLM's `--enable-prompt-tokens-details` are the ones to add — the monitor described as it is
today), a Qwen/ai1 audit of it (WRONG 2 / MISSING 2 / CLEAN 125, folded), and three voice passes on
the operator's rulings: "if it sounds like an LLM wrote it, people don't read it"; "I notice your
giving examples based on my specific set-up - that's not allowed" (every host, IP, build and slot
value of the fleet replaced by neutral examples; the seeded-database section moved to CONTRIBUTING);
"'declared, never guessed' is exactly the language of the LLM" and "existing text ... was LLM
written also" (the whole file swept: no slogan antitheses, bold-labelled paragraphs or
colon-plus-inventory sentences; two blind reads by other models as the check). Then the bug the
operator found on the live page ("very wide cards for no obvious reason"): 3.10g(1), the job's
activity line out of the card floor, landed 825d80c with the floor oracle as the evidence
(820 → 645 at 1538 px, two columns), the seeded floor sequence and wide.js green, reviewed clean by
DeepSeek (EPICS 3.10g); the operator: "Confirmed fixed on the width". Open items, none blocking:
`ollama` is an accepted `backend:` value the README does not name; `localagents --help` lists only
serve/statusline; the `.ep-line` set (a long `.ep-error`) can still widen the floor for the page's
life; Epic 4 purge and analytics; the operator's own readings (the Firefox scrollbar after-reading,
the picker's "00 to 23" notice). The operator's `vllm` shim on this box is broken (ModuleNotFoundError),
their machine. The operator found the 672-line README unreviewable ("TLDR"); it is split, the front page is 299 lines and the rest is docs/using.md, docs/monitor.md, docs/shim.md (EPICS 3.14 True-now). PUSHED 2026-11-01 evening at cbb026c (389 commits, 0100fb6..cbb026c), on the operator's "put it up - let the world have it". NEXT (superseded by the push): the operator reads the README and the diff since f676d0e, then pushes (the push
is theirs). The night note follows.

**Paused for the night 2026-11-01 (the operator: "I'll refresh you in the morning").** Main
246dbd1, suite 911, clean, nothing pushed, no worktree, no lane. The arc is closed and the retro
filed (docs/retros/2026-10-31-presentation-review-usability.md); its proposals are decided.
Rulings now (a)(d)(e)(f)(g)(h)(j)(m)(n)(o)(p)(q)(r): (i)(k) merged into (f), (l) retired, (q)
the coordinator owns its habits (the operator flags the ones to think harder about), (r) the seed
holds the states seen live. The coordinator's rule set was reviewed 2026-11-01 (the delegation
hints cut from 351 to 196 lines, a dated backup beside the file; memory merged to 14 files).
NEXT (superseded the next morning: 3.13 deferred, see above), on the operator's "go": story 3.13 the seed states (design under EPICS 3.13; Qwen/ai1 for
the seed and its pins, then a DeepSeek review with the smokes run live). Waiting for real work on
the page: the 3.12b scrollbar after-reading, 3.10g(1), the picker's doubled end-time (deferred).
The evening note follows.

**Lanes at the last note (2026-10-31 evening, the operator present).** The operator's hands on
the live picker found 3.12f: "when the date is not selected ("any") none of the other parts
function" — the spec's own §5 sentence ("disabled until a date is chosen"), built faithfully by
3.12c; the operator: "there's no point in limiting it. Go for it." Landed 9866bb1 (Qwen/ai1, 72
turns): a third state shape "HH-HH" (every day, hours inclusive), the hour selects never disabled,
the all-days hour list under "any", the summary "09 to 11" alone, two 3.12c pins moved, smoke (c4),
suite 907; the spec's §3/§5 carry True-now lines. The DeepSeek review of 3.12f (EPICS 3.12f)
found one defect, inherited from 3.12c: no sequence of the hour selects could empty the state
once both hours were set (the read-back put the day's edge into a cleared select and the next
"any" re-composed "00-23"). The reviewer's own fold landed ebc9706 (the read-back only: a held
from of "00" and a held to of "23" show as "any"; grammar, writes and summary unchanged; suite
911). The Qwen/ai1 review of that fold found no defect (every escape order, the focus rule,
the live page; EPICS 3.12f): the 3.12f chain is closed, no lane is running, suite 911 at
ebc9706, nothing pushed, `git worktree list` is one line. The operator closed the arc ("Yes, let's close the
arc"): the retro is filed at docs/retros/2026-10-31-presentation-review-usability.md (the DRAFT
is gone) its two proposals decided 2026-11-01: the seed inked as ruling (r) and cut as story 3.13 (design in EPICS, awaiting go), the lifted probe declined as a habit (three habit-shaped ones withdrawn to the hints under the new ruling (q): the coordinator owns its working habits), the open items
read out, and the EPICS-history closing step proposed. 3.12f is ticked. Open on the operator's side: their
hands on the picker again (the fold's notice: a "00 to 23" state reads back as two "any"
selects; only the summary tells it from an empty filter), the AFTER reading of the Firefox
scrollbars, 3.10g(1) on its own go. Then the retro on their word. The late-afternoon note follows.

**Lanes at the last note (2026-10-31 late afternoon, the operator present).** The operator ticked
3.12a, 3.10c and 3.10e on the live page and gave the go on "the open build work now that all lanes
are back" (EPICS 3.12, verbatim). Landed since, in order: 3.12d the number box reads the cell's own
unit (5d5479b, Qwen/ai1), 3.12e short failure sentences with a `hint` for list_models/ModelUnavailable
(746de21, Qwen/ai2), 3.12b the two-level table refresh (86204ad, Qwen/ai1; the spec's job.js item
was wrong and is not built), 3.12c the started picker (2646b28, Qwen/ai1; its smoke caught its own
captured-closure bug), the DeepSeek review of 3.12d+e and its coordinator fold (8051db5: the ms
cells' space, decimal durations, two pins), the DeepSeek review of 3.12b and its coordinator fold
(3aa52c4: the events section persists, the hash carries note/empty), the DeepSeek review of 3.12c
and ITS fold by the reviewer (a5b62dc: faceting by name, the clock's day in the hash, the events
cache). Suite 901 at a5b62dc. The Qwen/ai1 review of the 3.12c fold found no code defect (one false comment,
corrected at dc6dbc0): every chain of the round is closed and no lane is running. vLLM on dgx1-a
runs with `--enable-prompt-tokens-details` and the cache fields populate (EPICS 3.10i). Open on the
operator's side: the AFTER reading of the Firefox scrollbars (their before reading is under 3.12b),
their hands on the live picker, and 3.10g(1) narrowed to the activity line (a design under 3.10g,
builds on its own "go"). Then the retro (the DRAFT at docs/retros/ takes the 3.11a and 3.12 numbers;
one process observation to carry: three builds in a row edited a test pin the brief did not name,
each disclosed and right — "ONLY the pins named" is the wrong letter when the gate breaks a pin).
Morning note follows.

**Lanes at the morning note (2026-10-31 morning, the operator present).** Landed since 06:30: the 3.11a
review (clean; EPICS 3.11a), the 3.10c F3 fold (a3207a5, the "null" under tables), 3.12a the typed
filters (1938d98 + the coordinator fold 318c39c) and its DeepSeek review (EPICS 3.12, one latent
defect, six possibles, four noticed). The operator's dispositions are in EPICS 3.12 verbatim. Running:
the 3.12a-fold on DeepSeek/dgx1-a (four fixes; brief at the session scratchpad `brief-3.12a-fold.md`);
when it reports: `tools/accept.sh`, read the diff, land, a Qwen review of the fold. Designed and
APPROVED, each build waiting for its own explicit "go" (ruling (p)): 3.12b the two-level table
refresh (docs/superpowers/specs/2026-10-31-table-refresh-design.md) then 3.12c the started picker
(docs/superpowers/specs/2026-10-31-started-picker-design.md). 3.12a stays unticked until the operator
reads the live page. Earlier note follows.

**Lanes at the earlier note (2026-10-31 ~06:30, the operator asleep).** 3.11a LANDED (1f1bfe9: 17 folds,
834 tests; the audit at docs/audits/2026-10-31-codebase-audit.md; EPICS 3.11a holds the listed-not-folded
rows and row 37, which wants a ruling). Running: the cross-model review of 3.11a's folds, Qwen/ai1
(five construct-it probes: the shim's usage readers and head cap, finish_worktree's git failures,
_probe_context's odd shapes, the page's rowMemo/cellText cache, _log_safe and seed --force); when
it reports: verify each finding at its line, a fold job by the reviewer for the verified ones
(ruling (a)), land, record, tick. The operator's morning request — typed table filters (3.12) — is a
DESIGN awaiting approval at docs/superpowers/specs/2026-10-31-table-filters-design.md (its §14 lists
the five questions); no build until the operator answers. Earlier note follows.

**Lanes at the earlier note (2026-10-31 ~04:10).** Landed overnight: the page-batch
fold (81b199a; its review clean), 3.11b the test-suite audit (27faf06; the table at
docs/audits/2026-10-31-test-suite-audit.md). Running: 3.11a, the Opus codebase audit + folds
(the brief at the session scratchpad `brief-3.11a.md`); when it lands: accept, read every fold's
diff, land, a cross-model review of its folds (Qwen/ai1 or ai2), record. A retro DRAFT is at
docs/retros/2026-10-31-presentation-review-usability-DRAFT.md (counts at ~04:00; the operator
closes the arc). Suite 813. No push, no MCP reconnect, no touch of port 8765.

**Awaiting the operator.**
- 3.7t: the shim answers `/api/hello` itself (Claude Code's connection warm-up; today it is
  forwarded and recorded as a 501/404 "error"); the page labels the history rows "handshake".
- 3.7v: the job page labels "N tool errors" and "N request errors" side by side (the "2 vs 1").
- 3.7u's consequence, half answered by 3.7x (the down node's head says "down", the probe's
  sentence in its title): on the live page that sentence was the floor-setting line. The seeded
  world is still one column at 1400 px from its down endpoint's `.ep-error` line and the
  ~120-char activity line; leaving those out of the floor (they scroll) is the open follow-up.
- 3.7w closed: the normal tab's 661 MB is 278 MB of `dom/orphan-nodes` that survive a
  minimize; the same page in a Private Window (no extension realm in its process) minimizes to
  0.02 MB orphan / 46 MB resident, and the extension-free probe (`tools/smoke/ffmem.py` +
  `churn.js`, 960 rebuilds) holds 0.0 MB. A content script of the operator's profile holds the
  nodes; not a product defect. (Moved here from "awaiting" for the record; nothing to decide.)
- Open items named, not shaped: database purge and an analytics path — EPICS Epic 4 now carries
  the measured facts and three candidate shapes (P1 one job-retention rule through the v7 index
  with cascades; P2 transcripts first; P3 a hand-run `prune --rows`); fleet history serial per
  endpoint (~2 s cold for five dense 7 d endpoints).
- 3.8b: the operator reconnected the MCP server (`/mcp`, 2026-10-30 ~21:00), so today's package
  landings (A1, B1-B3, E2, 1.12 transcripts, 3.7t handshake) are live from the next job: expect a
  `transcripts` row per finished job and no `/api/hello` row.
- On the proposed pytest DOM smoke the operator: "The risk of the smoke test is that it runs
  against renders, not truth" — inputs must be real/captured snapshots, not hand edits (EPICS).
- The retrospective for the 3.7 + 3.9 arc (ANAS shape, `docs/retros/`) when the operator closes
  it: finds by finder, the operator's verdicts verbatim, lettered rulings only from repeated
  results (candidates: the reviewer fixes its own findings held all day; probes outside tests/
  need the committed net; a schema fold gets its own review; cdp.mjs's fixed wait cannot witness
  time, drive.mjs can).

**Process that held today.** Capture the operator's words verbatim first → the coordinator reads
the code behind them → brief with file:line and the two judgement sentences → `tools/accept.sh` →
read the diff → `tools/land.sh` (compose a both-sides-appended conflict, never pick a side) →
cross-model construct-it review → the reviewer folds its own findings → record in EPICS at every
step. Lanes: Qwen/ai1 (Strata) for ≤15-file stories and reviews of DeepSeek work, DeepSeek for
the deep SQL/cross-module work and reviews of Qwen work, Opus for page design with acceptance
numbers, Haiku for one bounded tool.
