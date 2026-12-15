# `backend: basalt` design (2026-12-14)

## Intent

Basalt is a new inference engine. An endpoint that runs it is declared `backend: basalt` in
`models.yaml` and then gives the monitor and the router the same figures a strata endpoint does:
window, slot occupancy, queue depth, per-job cache and throughput figures, hardware rows.

Read through the llama.cpp probe (the state on 2026-12-14, basalt 0.7.3) the window is right and
everything else is missing: slots are `total` only because basalt does not advertise
`endpoint_slots`, `metrics` is false, so there is no queue depth, no per-job figures and no
hardware rows.

## Goals

- `basalt` is a backend kind of its own (`registry.backend_kind`), declared, never detected.
- The probe reads `/props` (window), `/slots` (occupancy, always on) and the JSON `/metrics`
  (queue depth, counters, state, `since`, hardware).
- Per-job figures (`metrics_delta`) work with the llama.cpp/strata arithmetic: the basalt parser
  splits processed from cached prompt tokens itself, as the strata parser does.
- `check --url` names a basalt server from `/health` (`"service": "basalt"`); an endpoint
  declared `llama.cpp` or `strata` that answers as basalt gets a hint to set `backend: basalt`.
- README Backends, the example config, INSTALL and the `register_endpoint` text name it, with
  generic hosts.

## Non-goals

- No schema change. No per-card hardware rows.
- No speculative-decode acceptance for basalt: `totals` carries no draft counters, and the
  rolling `requests` list drops entries, so a sum over it would under-count. The figure stays
  absent (the store's "NULL when absent" rule).
- No measured capacity curve: calibration supplies it later.

## Anti-goals

- Auto-switching the probe by what the server answers (the backend stays declared).
- A zero standing in for a figure basalt does not report.
- A second derivation of a fact strata's reading already owns (slots, queue depth, `since`,
  state): where the shapes agree, one function reads both.

## What basalt 0.7.3 answers (captured from a live server, GETs only)

- `/health`: `{"status": "ok", "service": "basalt", "max_context": ..., "loaded": true, ...}`
- `/v1/models`: entries with `owned_by: "basalt"`, `context_length`, `meta.n_ctx`.
- `/props`: `default_generation_settings.n_ctx`, `total_slots`, `build_info: "basalt 0.7.3"`;
  no `endpoint_slots`, no `endpoint_metrics`.
- `/slots`: a list of objects with `is_processing` (the llama.cpp shape).
- `/metrics`: JSON. `totals` = `since`, `requests`, `prompt`, `reused`, `written`, `prompt_ms`,
  `decode_ms` (strata: `prompt_tokens`, `output_tokens`, plus draft counters). `live` = `state`,
  `queued`, `tok_s`, `slots: {total, active, queue_depth}`. `hardware` = `gpus: [{index, util,
  mem_used, mem_total, temp, power, power_limit, pcie_rx_mb, pcie_tx_mb, ...}]`, `cpu`,
  `ram_used`, `ram_total`, `disk_read_mb` (no `disk_write_mb` seen).

## Approaches

1. **A backend kind of its own, sharing the strata reading where shapes agree (picked).** One
   parser for basalt's totals and hardware; slots, queue depth, `since`, state go through the
   existing code. Costs a kind in each place that lists kinds.
2. **Teach the strata parser basalt's key names.** Less code, but `backend: strata` would then
   mean two servers, the hardware shapes differ anyway, and the next divergence lands in a
   shared parser.
3. **`backend: other` plus sniffing.** Rejected: the project rule is a declared backend.

Hardware, two cards against one set of GPU columns:

- **Fold into the existing columns (picked, operator 2026-12-14):** sum `mem_used`, `mem_total`,
  `power`, `power_limit`, `pcie_rx_mb`, `pcie_tx_mb`; take the max of `util` and `temp`. A key
  no card reports stays None; a sum is over the cards that report it.
- Per-card rows: a schema bump that migrates the live shared store on landing. Rejected.

## Design

- `registry.backend_kind`: `basalt` is a kind.
- Probe: the llama.cpp-compatible branch treats basalt as it treats strata for `/slots` and
  `/metrics` (always on, unadvertised); `context_source` is `basalt:/props n_ctx`.
- `parse_basalt_metrics(doc)`: `prompt - reused` -> `prompt_tokens`, `reused` ->
  `prompt_tokens_cached`, `written` -> `generated_tokens`, the two `_ms` -> seconds,
  `live.queued` -> `requests_waiting`. A key the document lacks is absent from the result.
- `parse_basalt_extra(doc)`: the same five keys as `parse_strata_extra`, with `hardware` folded
  as above.
- `fetch_metrics_doc` returns the JSON document tagged with the kind the ENDPOINT declares
  (`strata` or `basalt`); a JSON document from an endpoint that declares neither keeps today's
  `strata` tag.
- `metrics_delta`: basalt names its counter format, so it never sniffs for vLLM.
- Hint: an endpoint declared anything else whose `/v1/models` entries say `owned_by: basalt`
  is told to set `backend: basalt`. (Changed at build: the first draft read `/health`, but a
  strata probe is pinned to make no `/health` request, and `/v1/models` is already read.)
- `install_check`: `service == "basalt"` -> `backend: basalt`.
- `monitor.read.COUNTER_BACKENDS` gains `basalt`; capacity uses the llama.cpp prior curve.
- Tests run on the captured documents, stored as fixtures through the fixture manifest.

## Captured live before pinning

- The wording of basalt's context-overflow error (the shim translates the backends' own 400s).
- How basalt takes reasoning effort per request (`/v1/models` lists `supported_efforts`).

Both need a generation request to a live basalt server; each is captured, then pinned.

Captured 2026-12-14 (basalt 0.7.3):

- Overflow: HTTP 400 with the same body on `/v1/messages` and `/v1/chat/completions`, in
  strata's earlier wording ("prompt (N tokens) + max tokens (M) exceeds the context (L)");
  `max_tokens` counts against the window. The shim's existing pattern reads it; the capture is
  pinned (`tests/fixtures/opencode/wire/basalt-overflow-400.txt`).
- Effort: `/v1/chat/completions` reads `reasoning_effort` and
  `chat_template_kwargs.enable_thinking`. `/v1/messages` reads neither; it reads Anthropic's
  `output_config.effort` (an unknown value is a 400) and `thinking: {"type": "disabled"}`. So
  the shim now also writes the effort lever as `output_config.effort` on a `/v1/messages` body
  (`local_complete(effort=)` reached basalt in no key it read). A consequence nothing here
  changes: Claude Code sends `output_config.effort` on every request by itself, and basalt
  honours it where the other backends ignore it.
- Seen, not worked around: a refused over-window request still adds its prompt tokens to
  `totals.prompt`, so a job that hits a refusal shows that many tokens as processed.

## Left to the builder

Names of helpers, where the shared strata/basalt reading is factored, test layout.

## Addendum, same day

**`backend_sampling`.** `list_models` shows the server's own sampler defaults (`/props`
`default_generation_settings.params`, `seed` left out) for llama.cpp, strata, basalt and maya:
the kinds measured to apply them to a request that sends none.

**Review fold (DeepSeek, construct-it, over 59a364a).** Five reproduced defects, each pinned in
`tests/test_basalt.py`: a number that is not finite or does not fit a float is a figure not
reported (it raised, or came out as 0.0); `live.slots.active` counts only as a non-negative whole
number; an unreadable side route (`/slots`, `/metrics`) no longer discards the window `/props`
gave; the basalt hint reaches every other declaration (vllm and ollama returned before it); the
probe's queue depth is the counters parser's reading.

**`backend: maya`.** Maya 1.2.9 writes strata's `/props`, `/slots` and `/metrics` (captures
under `tests/fixtures/monitor/maya/`), so the kind reads through strata's two parsers
(`JSON_METRICS["maya"]`). Its own: the overflow wording ("maximum context length is L tokens;
prompt (N tokens) + max tokens (M) exceeds the context"), which gained a pattern, and its name,
found only in `/metrics` `engine.maya_version`, which `check --url` reads. The regular probe
does not ask for it, so a Maya declared strata gets no hint. Effort and thinking: as basalt.
