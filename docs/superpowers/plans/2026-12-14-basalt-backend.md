# `backend: basalt` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An endpoint declared `backend: basalt` reports window, slot occupancy, queue depth, per-job figures and hardware the way a strata endpoint does.

**Architecture:** `basalt` becomes a `registry.backend_kind` value. The probe's llama.cpp-compatible branch reads basalt's always-on `/slots` and JSON `/metrics` as it does strata's; two new parsers (`parse_basalt_metrics`, `parse_basalt_extra`) map basalt's own key names and per-card hardware list onto the short names and columns the store already has. `fetch_metrics_doc` tags a JSON document with the kind the endpoint declares, and every consumer dispatches on that tag.

**Tech Stack:** Python 3, httpx, pytest; captured HTTP fixtures under `tests/fixtures/monitor/` with a manifest.

**Spec:** `docs/superpowers/specs/2026-12-14-basalt-backend-design.md`

## Global Constraints

- The backend stays declared, never detected: no code path switches the probe by what a server answers. A hint is text only.
- A figure the document does not carry is ABSENT (key missing / None), never 0.
- No schema change (`db.py` untouched).
- One owner per fact: slots, queue depth, `since`, state and `gen_tps` are read by the code that reads them for strata; a second derivation is a defect.
- Every parser test runs over a CAPTURED document, never a typed one (variants are made by deleting or editing keys of a capture).
- Docs use generic hosts, never the operator's.
- Hardware fold: sum `mem_used`, `mem_total`, `power`, `power_limit`, `pcie_rx_mb`, `pcie_tx_mb` over the cards that report the key; max of `util` and `temp`; a key no card reports is None.
- No push.

## Review Focus

1. A basalt server mid-generation: `live.state` is not `"idle"`, `/slots` has `is_processing: true` -> `busy: 1`, `requests_running: 1`. (Task 1 captures a busy pass; Task 2 pins it.)
2. A basalt document with no `hardware`, an empty `gpus`, a non-dict card, or one card -> `hardware` None or the one card's values, never an exception. (Task 2.)
3. An endpoint declared `basalt` that is really strata or llama.cpp (wrong declaration) -> the probe stays up, counters absent, no crash. (Task 2.)
4. `totals` missing `reused`, `prompt` or `written` -> the dependent keys absent, as the strata parser's rule. (Task 2.)
5. A `basalt` job's `metrics_delta` across a restart (`since` changes, counters go backwards) -> the existing reset rule fires, as for strata. (Task 3, `rates` test over the two captures reversed.)

---

### Task 1: Capture the fixtures

**Files:**
- Create: `tests/fixtures/monitor/basalt/ai9_{health,models,props,slots,metrics}_{1,2}.json` and `.headers` sidecars
- Modify: `tests/fixtures/monitor/manifest.json`, `tests/fixture_parsers.py`, `tests/monitor_fixtures.py`

**Interfaces:**
- Produces: `monitor_fixtures.BASALT_AI9` (route table, pass 1); manifest parser name `basalt_metrics`.

- [ ] Step 1: Read `tests/test_fixture_manifest.py` for the sidecar and digest rules. Capture pass 1 (idle) of the five routes with `curl -D`, pass 2 of `/slots` and `/metrics` WHILE a small generation request runs (so pass 2 is a busy state and the totals advanced).
- [ ] Step 2: Add the manifest rows (`backend: basalt`, `parser: json`, `/metrics` rows `basalt_metrics`), the route table, and `PARSERS["basalt_metrics"]` (lands red until Task 2).
- [ ] Step 3: Commit with Task 2 (the manifest test needs the parser).

### Task 2: Registry: the kind, the parsers, the probe

**Files:**
- Modify: `src/localagents/registry.py`
- Test: `tests/test_basalt.py` (new), `tests/test_fixture_manifest.py` runs unchanged

**Interfaces:**
- Produces:
  - `backend_kind("basalt") == "basalt"`
  - `parse_basalt_metrics(doc: dict) -> dict[str, float]`: keys `prompt_tokens` (= `totals.prompt - totals.reused`), `prompt_tokens_cached`, `generated_tokens` (= `totals.written`), `prompt_seconds`, `generated_seconds`, `requests_waiting`.
  - `parse_basalt_extra(doc) -> dict`: keys `since`, `gen_tps`, `hardware`, `requests_running`, `state` (the `parse_strata_extra` contract); `hardware` holds the `STRATA_HARDWARE_KEYS` columns, GPU ones folded from `hardware.gpus`.
  - `fetch_metrics_doc(ep)` returns `("basalt", doc)` for a JSON document from an endpoint whose kind is `basalt`; otherwise unchanged.
  - Probe of a basalt endpoint: `context_source == "basalt:/props n_ctx"`, `slots == {total, busy, free}`, `metrics is True`, `load == {"requests_waiting": n}`.
  - Hint: a `llamacpp`- or `strata`-declared endpoint whose `/health` says `service: basalt` gets `"/health reports basalt; set `backend: basalt` for endpoint '<name>' ..."`.

- [ ] Step 1: Failing tests in `tests/test_basalt.py`, all over the captures:
  - `test_kind`: `backend_kind("basalt") == "basalt"`, `backend_kind("Basalt") == "basalt"`.
  - `test_probe_reads_basalt`: probe over `BASALT_AI9` -> the four probe facts above, window 524288.
  - `test_probe_busy`: route table with the pass-2 `/slots` -> `busy == 1`.
  - `test_counters`: `parse_basalt_metrics(pass1)` equals the values computed from the capture's `totals`; no `spec_draft_tokens` key.
  - `test_counters_absent_keys`: delete `reused` -> `prompt_tokens == totals.prompt`, no `prompt_tokens_cached`; delete `prompt` -> no `prompt_tokens`; `{"totals": {}}` -> `{}`.
  - `test_extra_hardware_fold`: sums and maxes computed from the capture's two cards; `cpu`, `ram_used`, `ram_total`, `disk_read_mb` verbatim; `disk_write_mb` None.
  - `test_extra_hardware_shapes`: no `hardware` -> None; `gpus: []` with host keys -> GPU columns None, host columns kept; a non-dict card ignored; one card -> its values.
  - `test_extra_state`: pass 1 `requests_running == 0`, `state == "idle"`; pass 2 `requests_running == 1`, `state` verbatim; `since == totals.since`.
  - `test_fetch_doc_tag`: basalt endpoint -> `"basalt"`; the same bytes from a `llama.cpp`-declared endpoint -> `"strata"` (today's tag).
  - `test_fetch_metrics_basalt`: `fetch_metrics(ep)` == `parse_basalt_metrics(doc)`.
  - `test_delta`: `metrics_delta(parse(pass1), parse(pass2), "basalt")` has `prompt_tokens_processed`, `prompt_tokens_cached`, `cache_hit_ratio`, `generate_tps`, no `spec_decode_acceptance`.
  - `test_hint`: `llama.cpp`-declared and `strata`-declared endpoints over `BASALT_AI9` carry the hint; a basalt-declared one does not.
  - `test_wrong_declaration`: basalt-declared endpoint over `STRATA_AI2` and over `LLAMACPP` -> `up`, no exception, counters `{}`.
- [ ] Step 2: Run: `pytest tests/test_basalt.py -q` -> all fail.
- [ ] Step 3: Implement. `_strata_hint` becomes one `/health` read that names whichever of strata/basalt the service is and the declaration is not; the JSON-metrics branch of the probe is shared (`kind in ("strata", "basalt")`). `parse_basalt_extra` calls the same helper as `parse_strata_extra` for `since`/`gen_tps`/state (factor it), differing only in `hardware`.
- [ ] Step 4: Run `pytest tests/test_basalt.py tests/test_fixture_manifest.py tests/test_monitor_parsers.py tests/test_probe.py tests/test_strata.py -q` -> pass.
- [ ] Step 5: Commit.

### Task 3: The consumers

**Files:**
- Modify: `src/localagents/monitor/rows.py` (`parse_doc`), `src/localagents/monitor/read.py` (`COUNTER_BACKENDS`), `src/localagents/router/capacity.py` (`PRIOR_CURVES`), `src/localagents/install_check.py`, `src/localagents/server.py` (`register_endpoint` text), any other spot `grep -rn strata src` shows listing kinds (monitor static JS included)
- Test: `tests/test_basalt.py`, `tests/test_install_check.py`

- [ ] Step 1: Failing tests:
  - `test_rows`: `rows.parse_doc(("basalt", pass1))` == `(parse_basalt_metrics(pass1), parse_basalt_extra(pass1))`; `probe_to_rows` over the basalt probe and doc gives a counters row and a hardware row with the folded values.
  - `test_counter_backend`: `"basalt" in read.COUNTER_BACKENDS`.
  - `test_prior`: the prior curve for `"basalt"` equals the one for `"llamacpp"`.
  - `test_rates_reset`: `rates` over (pass2, pass1) reports a reset, as the strata test does.
  - `test_check_url_basalt` (in `test_install_check.py`'s style): `check --url` over `BASALT_AI9` -> `backend == "basalt"`, stanza line `backend: basalt`, the "not llama.cpp, vLLM or Strata" note absent.
  - `test_register_text`: the `register_endpoint` description names `basalt` (and `test_clients` pins stay green).
- [ ] Step 2: Run -> fail. Step 3: Implement. Step 4: Run the whole suite in its own command, read the fail line. Step 5: Commit.

### Task 4: Live captures: overflow wording and effort

**Files:**
- Modify (only if the capture shows a difference): `src/localagents/shim_wire.py`, `src/localagents/shim.py`
- Create: the captured bodies under `tests/fixtures/` beside the strata ones
- Test: beside the existing overflow and effort tests

- [ ] Step 1: Send basalt a request past its window on `/v1/messages` and on `/v1/chat/completions`; store status and body verbatim. Feed each to the shim's overflow translation: if it is already understood, pin it with a test over the capture; if not, add the wording and the test.
- [ ] Step 2: Send two small `/v1/chat/completions` requests differing only in `reasoning_effort` (`none` vs `high`), and the `chat_template_kwargs` form, and compare reasoning output; record which lever basalt honours. If it differs from what `shim.py` writes today, fix with a test; if not, a one-line note in the README section.
- [ ] Step 3: Commit.

### Task 5: Docs and the example config

**Files:**
- Modify: `README.md` (Backends: a Basalt section after Strata; the `backend: other` and intro sentences that list kinds), `models.example.yaml` (a `basalt-box` stanza, generic host), `INSTALL.md:110` (the list of kinds), module docstrings that list kinds (`sampling.py`, `install_check.py`, `status.py`)

- [ ] Step 1: Write, in the README's existing voice (no bold-labelled inventories, no "X, never Y"). State what basalt shows, that draft acceptance is not reported, and that a multi-card box's GPU figures are folded (memory and power summed, utilisation and temperature the hottest card).
- [ ] Step 2: `pytest -q` (docs are pinned by some tests). Commit.

### Task 6: Live check

- [ ] Step 1: Set the basalt endpoint's `backend: basalt` in the operator's `models.yaml`; run `Registry.probe` and `fetch_metrics` against it from a one-off command and confirm slots `{total, busy, free}`, `metrics: true`, `load`, folded hardware.
- [ ] Step 2: Cross-model construct-it review of the whole diff (a model that wrote none of it); fold its reproduced findings; re-run the suite.
