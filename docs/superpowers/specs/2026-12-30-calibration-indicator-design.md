# Calibration state on the monitor and in `localagents list`: design

Date: 2026-12-30. Size: a small change across four places (one new read in the scorecard, the
fleet view, the monitor's snapshot and page, the terminal table).

## Intent

Nothing today shows whether an endpoint's model has been calibrated. The monitor reads none of
the scorecard, and `list_models` names calibrated rows only under a router entry. The operator
wants it visible on the monitor and in `localagents list` without taking more space, by making
the existing state dot carry it.

## Goals

- The page's state dot gains a ring that shows the calibration state of the endpoint's model.
- `localagents list` shows the same state as one glyph after the state word, with no new column.
- `list_models` carries the same fact per served model, so a coordinator choosing a model sees it.
- One function derives the state; all three read it.

## Non-goals

- Starting, stopping or scheduling a calibration from the page.
- Scores, cells or anything else from the scorecard.
- The "pass pending" notice (it asks for nothing from the operator).

## Anti-goals

- A second derivation of "calibrated" or "needs recalibration" beside the scorecard's own
  (`scorecard.core_complete`, `scorecard.notices`) or of "a server is live" beside
  `hub/live.py`'s.
- Red for an endpoint that is merely untried: on this page red means down.
- A ring that pulses for ever after a calibration run crashed.
- A row that gets taller or a table that gets wider.

## Approaches

1. **A ring around the dot (chosen; the operator's design).** The inner dot keeps today's
   meaning (live, down, dormant) and the ring's colour is the calibration state.
2. The dot's shape (solid, half, hollow). The designer's first proposal; it changes what the
   existing dot looks like, where the ring is purely additive.
3. Emoji. Unreadable at 8 px, different per browser, and double-width in a terminal.

## Design

### The four states (one owner)

A new read in `router/scorecard.py` answers, for every live scorecard row at once, one of:

| state | when |
|---|---|
| `calibrating` | the row has a `calibration_runs` row with status `running` AND that run is live (see "Is a run live" below); a `running` row that is not live is a crashed run and is not this state |
| `needs_recalibration` | not calibrating, `core_complete`, and `notices` includes "needs recalibration" (the probe set was upgraded since, or the latest pass's disagreement is over its threshold) |
| `calibrated` | not calibrating, `core_complete`, no such notice |
| `none` | everything else: no row, or no completed core run |

**Is a run live** (corrected while planning, 2026-12-30). The design first said "its run lock
is held (`calibrate.lock_held`)". That lock is a file on the job side of the hub boundary, and
this read is on the store side: `hub/calibration.py`'s `running_run` says of the same question
"the row alone cannot tell", and the fleet view cannot open a job-side file. The store-side
fact is the session's heartbeat: a calibration runs under a session row (`open_session` with
transport `calibrate`) that beats while the process lives. So a run is live when the server
that owns the row's newest calibration job is live by `hub/live.py`'s rule (its one predicate,
not a second window). A run that has not launched its first job yet is not shown as
calibrating; the ring starts to pulse with the first probe.

Amended at the build and its review (2026-12-30):

- A run counts as possibly live when it is anything but `complete`, not only when it is marked
  `running`: a resumed run keeps its `stopped` or `incomplete` mark (`calibration.open_run`),
  and would never have shown.
- Only a calibration job made strictly after the unfinished run's start and after every
  finished run of the row counts: a router session outlives its runs, so an older job under a
  server that still beats says nothing about this run.
- Known and left: a run started through the router's `calibrate` tool that dies on an exception
  is never closed while its session keeps beating, so the ring pulses until that session ends
  (the fix is the runner closing its run); two tiers of one row running at once can hide the
  earlier one's pulse when the other finishes; `●` and `◎` are ambiguous-width in Unicode, so a
  terminal set to draw such characters wide shifts those rows by one column.

with `at`: when the newest completed core run finished (null for `none`). Keyed by endpoint
name and served id, as the scorecard's rows are. An endpoint and model with no scorecard row is
`none`.

`fleet.fleet_view` adds it per real endpoint as `calibration` (served id: `{state, at}`), read
inside the same guard as the other store facts, so a database failure leaves it out and is
named by `facts_error` as today. `fleet.brief` passes each model's entry through. The router
entry's existing `calibrated_rows` and `notices` stay as they are.

The monitor's snapshot adds `calibration: {state, at}` to each endpoint entry, for the model it
already shows, through the same scorecard read.

### The page

The dot stays 8 px and keeps its colours. Around it: a gap of the surface colour, then a ring.

| ring | state |
|---|---|
| grey-blue (a new `--untried`, a slate distinct from the dormant grey and the link blue) | none |
| green (`--good`) | calibrated |
| yellow (`--warning`) | needs recalibration |
| yellow, pulsing | calibrating |

The whole mark is about 14 px and fits the head line's height. The ring is drawn on live, down
and dormant endpoints alike: a calibration stands while the box is off. When the snapshot has
no calibration fact (the store could not be read), no ring is drawn.

The dot's tooltip says both: "live · calibrated 2026-12-28", "live · not calibrated",
"down · needs recalibration (calibrated 2026-12-20)", "live · calibrating now". The pulse
respects `prefers-reduced-motion` (a steady yellow ring with a dashed edge instead).

The endpoint detail page's head uses the same mark.

### `localagents list`

One glyph after the state word of an up row, inside the STATE column:

```
dgx1-a    basalt     up ◉   Hy4.1-flash NVFP4       786k   2/2 free  0  -
ai2       maya       up ●   glm-5.3-flash           131k   1/1 free  0  -
dgx2      vllm       down   (10.0.0.71 reachable, port 8000 no response)
```

`●` none, `◉` calibrated, `◎` needs recalibration, `◌` calibrating. All single-width. A down row
has no model to name, so it carries no glyph. With no calibration fact (the job database could
not be read) the word stands alone. `--json` carries `calibration` per model as `brief` does.
The key to the glyphs lives in `--help` and the docs; the table gains no line.

### Docs

README's `list` example and `docs/using.md`: the glyphs. `docs/monitor.md`: the ring. The
`list_models` docstring: the `calibration` key.

## Left to the builder

- The exact slate for `--untried`, checked against the page's dark surface for contrast.
- The ring's CSS (a box-shadow pair or an outline with offset) and the pulse's timing.
- The name and shape of the scorecard read, and its statement (one query for the fleet, pinned
  in `tests/test_query_plans.py` if it is a new walk).

## Tests

The scorecard read over a store with: no row, a row with an incomplete run, a complete core
run, a complete run plus a newer installed set, a `running` run with and without its lock
held. `fleet_view` and `brief` carry it; a failing store leaves it out. The snapshot carries it.
The page: the ring's class per state under node, and a DOM-only browser smoke of the four
states on a seeded database (the seed grows a calibrated, a stale and an uncalibrated
endpoint). `list`: the four glyphs, alignment unchanged, no glyph without the fact.
