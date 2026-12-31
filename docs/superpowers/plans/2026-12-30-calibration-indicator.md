# Calibration Indicator Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show each endpoint's calibration state as a ring around the monitor's state dot, as a glyph in `localagents list`, and as a key in `list_models`.

**Architecture:** One store-side read derives the state per endpoint and served model from the scorecard's own rules and the hub's liveness rule. The fleet view (behind `list_models` and `localagents list`) and the monitor's snapshot both call it. The page draws a ring from the snapshot's key; the terminal table prints a glyph.

**Tech Stack:** Python (sqlite3, the existing `router/scorecard.py` and `hub/live.py`), the page's ES5 scripts and CSS, pytest, node for page-script tests, the DevTools-protocol smoke under `tools/smoke/`.

**Spec:** `docs/superpowers/specs/2026-12-30-calibration-indicator-design.md`

## Global Constraints

- The four states, spelled exactly: `none`, `calibrated`, `needs_recalibration`, `calibrating`.
- One owner per fact: "calibrated" is `scorecard.core_complete`; "needs recalibration" is the string `"needs recalibration"` in `scorecard.notices`; "a server is live" is `hub/live.py`'s predicate. The new read calls them or is written as one statement that provably agrees with them (a test compares both over the same store); nothing else in the tree decides a calibration state.
- The store side never reads the job-side run lock (`calibrate.lock_held`): `tests/test_hub_boundary.py` must still pass.
- The MCP server never imports the monitor package (`tests/test_monitor_boundary.py`, the guard in `tests/test_server.py`).
- Page scripts are ES5 (`tests/test_monitor_es5.py`).
- Ring colours: none `--untried` (new, a slate distinct from `--muted` #898781 and `--accent` #3987e5), calibrated `--good`, needs recalibration and calibrating `--warning`. No red ring.
- The inner dot stays 8 px with today's three colours and classes (`sdot sdot-live|down|dormant`). No row gets taller; `localagents list` gains no column.
- Terminal glyphs, all single-width: `●` none, `◉` calibrated, `◎` needs_recalibration, `◌` calibrating.
- A missing calibration fact (the store could not be read) draws no ring and prints no glyph.
- Tests use a state dir of their own. A page change is accepted by a DOM-only smoke over the DevTools protocol; nobody reads a screenshot.

## Review Focus

1. A calibration run that crashed (`calibration_runs.status = 'running'`, its server no longer beating): the state must fall back to what the row's completed runs say, and must not pulse. (Task 1)
2. A model rebuilt under the same endpoint (the old scorecard row archived, a new one without a core run): `none`, even though an archived row was calibrated. (Task 1)
3. An endpoint serving two models with different states: each model its own state in the fleet view and `list`; the monitor's one dot shows the state of the model the card shows. (Tasks 2, 3)
4. A snapshot from a store where the scorecard tables are empty (no router ever configured): every endpoint `none`, no error, no extra query per endpoint. (Tasks 1, 3)
5. A down or dormant endpoint whose last served model was calibrated: the ring shows that model's state (the card's `last_model`), and `at` is in the tooltip. (Task 3)

---

### Task 1: The one read

**Files:**
- Create: `src/localagents/hub/calibration_state.py`
- Test: `tests/test_calibration_state.py`

**Interfaces:**
- Produces, in `localagents.hub.calibration_state` (imports: stdlib, `localagents.db`, `localagents.hub.live`, `localagents.router.scorecard`; nothing from the job side, nothing from `monitor`):
  - `STATES = ("none", "calibrated", "needs_recalibration", "calibrating")`
  - `NONE = {"state": "none", "at": None}`
  - `states(conn: sqlite3.Connection, installed_set_version: str | None, now: float) -> dict[tuple[str, str], dict]` : for every live (not archived) scorecard row, `(endpoint_name, served_id) -> {"state": <one of STATES>, "at": <float | None>}`. `at` is the `finished` of the row's newest `calibration_runs` row with `tier = 'core'` and `status = 'complete'`, else None. A pair with no row is absent; callers use `.get(key, NONE)`.
  - `of(states: dict, endpoint: str, served_id: str | None) -> dict` : `states.get((endpoint, served_id), NONE)`, and `NONE` for a None served id.

**The rule (from the spec):**
- `calibrating`: the row has a run with `status = 'running'` and that run is live. Live means: the server owning the row's newest calibration job (`jobs.calibration = 1`, same endpoint name and served id, newest by `created_at`) is live by `hub/live.py`. Unverified, check first: which of `live.py`'s three rules fits a reader that only asks "is this server's heartbeat fresh" (`beats(stopped, updated, now)` at `hub/live.py:75` is the candidate), and the name of the jobs column that names the owning server (`mcp_server_id` at `db.py:109` is the candidate). If no job-to-server link exists, stop and report.
- else `needs_recalibration`: `scorecard.core_complete(conn, row.id)` and `"needs recalibration" in scorecard.notices(conn, row.id, installed_set_version)`.
- else `calibrated`: `scorecard.core_complete(conn, row.id)`.
- else `none`.

- [ ] **Step 1: Write the failing tests** in `tests/test_calibration_state.py`. Build the store rows with the helpers the existing scorecard tests use (find them with `grep -ln "calibration_runs" tests/*.py`; reuse, do not write a second fixture builder). Cases, one test each, asserting the whole dict:

```python
def test_no_scorecard_rows_is_an_empty_answer()                       # states(...) == {}
def test_a_row_without_a_completed_core_run_is_none()                  # {"state": "none", "at": None}
def test_an_incomplete_or_stopped_core_run_is_none()
def test_a_completed_core_run_is_calibrated_with_its_finish_time()     # at == the run's finished
def test_a_newer_installed_set_asks_for_recalibration()                # row.set_version "1", installed "2"
def test_a_disagreeing_latest_pass_asks_for_recalibration()            # constants disagreement 0.3
def test_pass_pending_alone_stays_calibrated()
def test_a_running_run_under_a_live_server_is_calibrating()            # heartbeat at now - 5
def test_a_running_run_whose_server_stopped_beating_falls_back()       # heartbeat at now - 3600:
    # with a completed core run -> "calibrated"; without -> "none"   (Review Focus 1)
def test_a_running_run_with_no_job_yet_is_not_calibrating()
def test_an_archived_calibrated_row_does_not_speak_for_its_successor() # (Review Focus 2)
def test_two_models_on_one_endpoint_keep_their_own_states()
def test_of_answers_none_for_an_unknown_pair_and_for_no_model()
def test_states_agrees_with_the_scorecards_own_rules_row_by_row()      # for every live row: state in
    # ("calibrated","needs_recalibration") iff scorecard.core_complete; "needs_recalibration" iff notices says so
def test_the_module_reads_no_job_side_lock()                           # its source has no "lock_held" and no "calibrate" import
```

- [ ] **Step 2: Run, expect failure.** `uv run pytest -q tests/test_calibration_state.py` : FAIL, no module.
- [ ] **Step 3: Implement `calibration_state.py`.** A handful of rows per fleet: calling the scorecard's functions per row is fine. If you write one statement instead, add it to `tests/test_query_plans.py` in that file's style.
- [ ] **Step 4: Run, expect pass**; then `uv run pytest -q tests/test_hub_boundary.py tests/test_monitor_boundary.py tests/test_server.py` pass.
- [ ] **Step 5: Commit:** `calibration state: one read over the scorecard and the hub's liveness`.

---

### Task 2: The fleet view, `list_models` and `localagents list`

**Files:**
- Modify: `src/localagents/hub/fleet.py` (`fleet_view`, `brief`), `src/localagents/fleet_list.py` (`_rows`, the `--help` text), `src/localagents/server.py` (the `list_models` docstring only)
- Test: `tests/test_hub_fleet.py`, `tests/test_fleet_list.py`

**Interfaces:**
- Consumes: `calibration_state.states`, `calibration_state.of` (Task 1).
- Produces:
  - `fleet_view`: each real endpoint that is up gains `"calibration": {served_id: {"state", "at"}}` for its served models. It is read inside the existing `try` around the store facts (`hub/fleet.py:124-131`: `exposed, pools = await _exposed_endpoints(...)` ... `except (sqlite3.Error, db.SchemaError, OSError)`), so a store failure leaves the key out and `facts_error` names it. The installed set version comes from where `_exposed_router` gets it (`load_set().version`, `hub/fleet.py:83`): lift that into one small helper both call; a set that cannot be read gives None (the notice then cannot say "set upgraded", as today).
  - `brief`: each model item gains `"calibration": <that dict>` when the view has it.
  - `fleet_list._rows`: the STATE cell of an up, non-router row is `"up " + GLYPH[state]` when the entry has `calibration` for that model, else `"up"`. `GLYPHS = {"none": "●", "calibrated": "◉", "needs_recalibration": "◎", "calibrating": "◌"}`. Router and down rows unchanged.

- [ ] **Step 1: Failing tests.** In `tests/test_fleet_list.py`, with hand-built views (the file's `_up`, `_view`, `_rows` helpers):

```python
def test_the_state_word_carries_the_models_calibration_glyph():
    # one endpoint, four models, one per state -> STATE cells "up ●", "up ◉", "up ◎", "up ◌"
def test_without_the_calibration_fact_the_state_word_stands_alone():   # no "calibration" key -> "up"
def test_the_glyph_widens_no_other_column_and_rows_stay_aligned():
    # every full row's MODEL cell starts at the same column as the header's MODEL
def test_a_down_row_and_a_router_row_carry_no_glyph():
def test_json_carries_calibration_per_model():                         # == fleet.brief(view)
```

In `tests/test_hub_fleet.py`, through the real store (the file's `fleet_store`, `_fake_probe`):

```python
def test_fleet_view_carries_each_served_models_calibration():          # seeded: one calibrated, one not
def test_a_failing_store_leaves_calibration_out_and_names_it():        # beside the existing facts_error test
def test_brief_passes_calibration_through():
```

- [ ] **Step 2: Run, expect failure.** `uv run pytest -q tests/test_fleet_list.py tests/test_hub_fleet.py`.
- [ ] **Step 3: Implement.** Add one sentence on `calibration` to the `list_models` docstring in `server.py` (per served id: `state` one of the four, `at` the last completed core run) and the glyph key to `fleet_list`'s `--help` description.
- [ ] **Step 4: Run, expect pass.**
- [ ] **Step 5: Commit:** `list_models and localagents list carry each model's calibration state`.

---

### Task 3: The monitor's snapshot and the ring

**Files:**
- Modify: `src/localagents/monitor/read.py` (the endpoint entry built around line 376-400), `src/localagents/monitor/static/app.js` (the three `sdot` call sites at lines 537, 559, 575), `src/localagents/monitor/static/endpoint.js` (the detail page's head, if it draws its own dot: check), `src/localagents/monitor/static/app.css` (`.sdot` at line 291), `src/localagents/monitor/seed.py`
- Test: `tests/test_monitor_read.py`, `tests/test_calibration_ring.py` (new, node), `tests/test_monitor_seed.py`; the smoke under `tools/smoke/`

**Interfaces:**
- Consumes: `calibration_state.states`, `calibration_state.of` (Task 1).
- Produces:
  - Snapshot: each endpoint entry gains `"calibration": {"state", "at"}` for `entry["model"]`, or for `entry["last_model"]` when the endpoint is down or dormant and `model` is null; `null` when neither is known. `states` is called ONCE per snapshot and passed down, never once per endpoint (Review Focus 4). A store failure follows the snapshot's existing error rule.
  - Page: one function `stateDot(state, calibration)` in `app.js`, exported on `window.localagentsMonitor`, returns the `span` all call sites use: class `"sdot sdot-" + state` plus `" cal-" + calibration.state` when `calibration` is an object with a string `state` among the four (`needs_recalibration` becomes class `cal-needs_recalibration`), `title` = the tooltip, `aria-hidden` dropped in favour of `role="img"` and `aria-label` = the tooltip.
  - Tooltip text, exactly: `"<state> · not calibrated"`, `"<state> · calibrated <YYYY-MM-DD>"`, `"<state> · needs recalibration (calibrated <YYYY-MM-DD>)"`, `"<state> · calibrating now"`; with no calibration fact, `"<state>"`. `<state>` is `live`, `down` or `dormant`; the date is local, from `at`.
  - CSS: `.sdot.cal-none|calibrated|needs_recalibration|calibrating` draw a ring outside the 8 px dot with a gap of the surface colour (two `box-shadow` spreads, or `outline` with `outline-offset`; neither changes layout, so the row keeps its height). `cal-calibrating` animates the ring's opacity with a new `@keyframes`; under `@media (prefers-reduced-motion: reduce)` the animation is off and the ring is dashed (`outline-style: dashed`, so use the outline form for that state). The dot's `margin-right` grows by the ring's reach so the name beside it does not touch the ring.

- [ ] **Step 1: Failing tests.**

`tests/test_monitor_read.py` (the file's seeded store): `test_the_snapshot_carries_each_endpoints_calibration` (live calibrated endpoint: `{"state": "calibrated", "at": <float>}`; an endpoint with no row: `{"state": "none", "at": None}`), `test_a_down_endpoint_shows_its_last_models_calibration` (Review Focus 5), `test_the_snapshot_reads_the_states_once` (count calls to `calibration_state.states` with a monkeypatched wrapper: 1 for a snapshot of N endpoints).

`tests/test_calibration_ring.py` (node over `tests/fakedom.js`, loader copied from `tests/test_window_format.py`):

```python
def test_the_dot_keeps_its_state_class_and_gains_a_ring_class_per_state(tmp_path):
    # M.stateDot("live", {state: s, at: T}).className for the four states ==
    # ["sdot sdot-live cal-none", "sdot sdot-live cal-calibrated",
    #  "sdot sdot-live cal-needs_recalibration", "sdot sdot-live cal-calibrating"]
def test_no_calibration_fact_draws_the_dot_as_it_was(tmp_path):
    # null, undefined, {}, {state: "bogus"}, {state: 7} -> className "sdot sdot-down", title "down"
def test_the_tooltip_says_both(tmp_path):
    # the four exact strings above, with T = a local noon so the date is unambiguous
def test_every_dot_on_the_page_comes_from_the_one_function():
    # static: app.js and endpoint.js contain no 'class: "sdot' outside stateDot
```

`tests/test_monitor_seed.py`: the seed leaves at least one endpoint in each of `calibrated`, `needs_recalibration` and `none` (read through `calibration_state.states`).

- [ ] **Step 2: Run, expect failure.**
- [ ] **Step 3: Implement** the snapshot key, `stateDot`, the CSS, and the seed's scorecard rows (a completed core run for one seeded endpoint; a completed run under an older `set_version` than the installed set for another; nothing for the rest). Keep the seed deterministic: timestamps relative to its `now`, as the rest of it is.
- [ ] **Step 4: Run, expect pass**, with `tests/test_monitor_es5.py`, `tests/test_monitor_page.py` and `tests/test_monitor_app.py`.
- [ ] **Step 5: DOM-only smoke.** `tools/smoke/cdp.mjs` already collects `sdots: q('.sdot').map(e => e.className)` (line 80). Extend it to also collect each dot's `title` and its computed `box-shadow` or `outline-color`, and the head line's height. Run it against a monitor serving a freshly seeded database (`localagents seed` into a file under `t/`, `localagents monitor --no-collect --no-open --port <free> --db <that file>` started and stopped inside the smoke's own script). Assert: the three seeded states appear with three different ring colours; the head line's height equals the height measured on the same seed with the `cal-*` rules disabled; no console error. Print the collected values in the report. Never open or read a screenshot.
- [ ] **Step 6: Commit:** `monitor: the state dot wears a ring for the model's calibration`.

---

### Task 4: Docs

**Files:**
- Modify: `README.md` (the `list` example), `docs/using.md` (the `list` paragraph, the `list_models` description if it lists keys), `docs/monitor.md` (the page's description, near line 105)

- [ ] **Step 1:** `docs/monitor.md`: the ring and its four colours, that it stays on a down or dormant endpoint, and the tooltip. `docs/using.md`: the four glyphs after the state word, and the `calibration` key in `list_models`. README: one glyph in the example table and a clause naming it. Voice rules: no operator hosts, IPs or fleet as examples; no "X, never Y" slogans; no bold-labelled inventory paragraphs; no colon-plus-feature-list sentences.
- [ ] **Step 2: Whole suite**, as its own command: `uv run pytest -q`. Read the summary line.
- [ ] **Step 3: Commit:** `Docs: the calibration ring and the list glyphs`.
