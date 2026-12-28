# Retrospective: Epic 7, the hub boundary (2026-12-26 to 2026-12-28)

Step 1 of the hub split, on the operator's go. Counts are from the records: git `2ebf25c~1..fcca404`,
the Epic 7 table in `docs/EPICS.md`, the job records named there, and the review files kept in the
untracked `t/` of the main tree. Step 2 (the hub on another machine) is not decided; the operator's
word was to step back and consider it after this.

The operator's lines that set the work, verbatim:

- "API rationalization and formalization should be the first done - no casual cross-cutting calls
  allowed anymore and real boundaries exist."
- "SPOC/Single Owner is probably the rule for testability and maintenance, and the API becomes a
  'business layer' REST-like system, not low level data access which would be too 'chatty'."
- "I agree that we should not do 'the middle' - it doesn't have value. I say go on Step 1, with proper
  scoping for your minions. After that we can step back and consider step 2 again."

## Counts (from the records)

- Main: 70 commits, 27 of them story landings (7.0 to 7.11, with 7.10 in six stories and 7.10e in three
  builds), the rest spec, EPICS and docs. Nothing pushed.
- Suite: 1762 → 2083 passed (1 skipped). Source +6985 / −3555 over 49 files; tests +8415 / −974 over 61.
- `server.py`: 1686 → 507 lines. `hub/`: 15 modules, 4,135 lines; `Hub` has 40 acts.
- The boundary test's list of job-side imports of the store side: 26 → 0.
- Schema: 14 throughout. No migration.
- Lanes, by the job ids in the table (54 jobs): builds by Qwen3.8 on ai1 (the early stories and four of
  the last eleven) and Qwen4-35B on ai9 (seven of the last eleven); reviews by DeepSeek (7.0's design
  review to 7.7a, and two design reviews after), Qwen4-35B, Qwen3.8 and GLM-5.3-Flash; two Opus race
  reviews (7.7b, 7.9b).
- Jobs that hit their cap: 4 (two Qwen4 reviews on its first day, at 3000 and 3600 s with the probes
  written and not run; one DeepSeek review at 90 min with its probes written; the 7.9b build at 90 min
  and 515 turns inside its test migration, source committed).
- Every story was reviewed by a model that did not build it. Three design checks ran before a build
  (7.0's spec, 7.8b's `report`, 7.10 twice).

## Finds by finder

- **Operator:** the shape itself (hub, runner, relay through the hub; repos stay per machine); single
  owner as the rule; the business-layer grain; that DeepSeek reviews were costing 50 minutes each ("Either
  of the Qwen lanes are capable, especially if you scope it well"), which moved every later review to a
  Qwen lane or GLM; the ruling on a row that will not write ("Bounded retries sound correct - if that
  doesn't clear it then it's a manual restart I think"), built as 7.9d.
- **Reviews (reproduced defects in the story under review):** 7.4a one (a wait answered `timeout` for
  another server's job when its reads failed); 7.4b two (one-shot read failures in the wait); 7.6 two (the
  atomic save changed an existing sidecar's mode and replaced a symlink); 7.7a six filed, three folded;
  7.7b one by Opus (the admitted event set ahead of the ticket write); 7.9b one regression by Opus (a lost
  `ended` call left the row `running`) and, in the fold's review, one more (an ending that is not a
  mapping); 7.9c one (a surrogate made a settled job unreadable through a reply); 7.9d one (a failure
  while building the row's values escaped the guard); 7.10f one (a job left running at the smoke's cap);
  7.10d one (a brief listed twice scored once). Stories with a review that found nothing: 7.1, 7.3, 7.7c,
  7.8a, 7.9a, 7.10a, 7.10b, 7.10c, 7.10e (all three builds), 7.11.
- **Reviews (defects older than the epic):** the 7.9b Opus review recorded four the old tree shared; three
  became 7.9c and the fourth, with the operator's ruling, 7.9d.
- **Design checks:** 7.0's found nine points folded into the spec before any act was built. 7.10's found
  that the first draft's five calibration acts could not carry the runner's loop, an order hole between
  stories and two false sentences; point 19 was rewritten as six stories. 7.10e's mapped every store,
  config and endpoint touch of the runner to an act and field, added two acts and cut the story into
  three builds at the config boundary.
- **Coordinator at acceptance:** 7.7a (the config a job was decided on rides the record), 7.7b (cancel
  stops the waiting call), 7.7c (the prune had been put on every tick), 7.10e build 2 (the recompute
  command had lost its endpoint-name check). Each folded with a test.
- **Builders correcting or extending their briefs:** 7.10d named a reply change its brief had not listed
  (a verdict for an unknown job with a broken config); 7.10e build 2 named five; 7.11 found a second,
  Python-side copy of the live-status fact that a search for the SQL spelling could not find, and that
  the natural home for the owner was blocked by an import cycle.
- **Suite:** the 7.10a landing went red on four tests because 7.9d, landed minutes earlier, named a
  store the server no longer held. One `sed`.

## What worked

- **One script, two source trees.** From 7.3 on, a review is a probe that takes a tree's `src` as its
  argument and is run once on main and once on the branch; the diff of the two outputs is the finding.
  Every defect above that a review reproduced came from such a diff. No review filed a defect that did not
  reproduce.
- **A design check before a large story.** The two stories that would have gone worst (calibration, and
  7.10 as first drafted) were both corrected on paper. The 7.10e check cost nine minutes on Qwen4-35B and
  its three builds then landed with one coordinator fold and no review defect.
- **Cutting at the seam the tests share.** 7.9b's first build died in a 26-file test migration. 7.10a did
  a comparable migration by script, and 7.10e was cut where the tests' config seam fell, so the first
  build left 21 read-back tests untouched.
- **Stating the intended differences in the review brief.** From 7.10d the review brief listed each
  intended reply change and asked the reviewer to say whether it saw each and whether it reached further.
  Two reviews found one reaching further than stated; both are in the spec's deliberate list.
- **Qwen4-35B on ai9.** After its two capped reviews on the first day (probes written, not run) it built
  fenced stories in 8 to 45 minutes and reviewed in 6 to 28, with no false defect in this epic. Its briefs
  from then on carried "write the report after each probe" and a narrower probe list.

## What cost

- The 7.9b build's cap (90 minutes) and the tail job for its owed tests.
- Three early review jobs that ended at their cap with probes written and not run; the coordinator ran or
  replaced the probes by hand.
- DeepSeek's review times (37 to 90 minutes) until the operator's steer.
- Three landings needed a merge of main into the branch first because two stories had both appended acts
  to the end of `Hub` (7.10c with 7.10f, 7.10d with 7.10e build 1) or one had moved a name the other's
  tests used. Each was kept-both and re-run; none lost work.
- A pytest collection quirk both late builders and one reviewer tripped over independently: explicit file
  arguments that put a `tests/` root file between two `tests/router/` files lose the router conftest's
  fixtures. The bare `uv run pytest -q` never hits it. Not fixed.

## Reply and behaviour changes made on purpose

The spec's "Deliberate changes" section lists them (seven items). The ones a user of the tools could
meet: a pointer brief edited while its job runs is judged as it was at submit; `definitions` (dry run),
`preflight` and `verdict` answer differently when two failures meet; a refused calibration command opens
a session first and prints the runner's refusal line; the tick's work no longer stops when the heartbeat
write fails.

## Proposals

None that bind lanes beyond what the hints already say. Two notes for the operator's decision:

- The model profile for Qwen4-35B in the hints says to log results before trusting it on a state-shaped
  door. This epic's log: seven builds and nine reviews after the first day, including the review of 7.9b's
  fold (the lost-ending case) and the write-order trace of calibration, no false defect, no empty result.
  The line could be relaxed; it is the operator's to change.
- Races still went to Opus (7.7b, 7.9b) and both reviews found what no local review had. That rule earned
  its keep.

## Open, carried forward

For Step 2: the spec's section "As built, and what Step 2 inherits". Outside the boundary work: the two
pid readings (lenient and strict) still differ on another user's pid; `Registry.save` does not fsync;
`dispatch._WAKERS` is process-global; `run_agent`'s description still advertises effort `medium`; the
pytest collection quirk above.
