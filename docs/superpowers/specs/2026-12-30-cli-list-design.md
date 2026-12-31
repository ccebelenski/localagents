# `localagents list`: design

Date: 2026-12-30. Size: a small change (one new module, a dispatch branch, docs). Approved by
the operator in conversation the same day.

## Intent

A quick look, from a terminal, at which endpoints are up and what they serve, without starting
the monitor and without an MCP client.

## Goals

- `localagents list` probes every endpoint in `models.yaml` once and prints a table.
- `--json` prints the short listing for scripts.
- It says the same thing `list_models` says, because it asks the same function.

## Non-goals

- The 30-day record per model (jobs, verdicts, median minutes). A later `--record` flag could add it.
- Watching or refreshing. It prints once and exits.
- Anything about the monitor process (`localagents monitor status` covers that).

## Anti-goals

- A second derivation of any listed fact. The table is a rendering of `fleet.fleet_view`; free
  slots and queue count are the ones `fleet.brief` computes, not recomputed.
- A listing that fails whole because the database cannot be read.

## Approaches

1. **Render `hub.fleet.fleet_view` (chosen).** `list_models` is already this function plus two
   keys of the MCP front's own, so the CLI and the tool cannot disagree.
2. Probe through the registry alone and skip the store. Simpler, but loses our queue and running
   jobs, and is a second path to the same facts.
3. Read the monitor's history tables. Needs a monitor to have been running; the point is not to
   need one.

## Design

### The command

```
localagents list [--config PATH] [--json]
```

`--config` as elsewhere (default: `LOCALAGENTS_CONFIG`, `./models.yaml`,
`~/.config/localagents/models.yaml`).

### The table

One row per served model of each endpoint that is up, in config order; one row per endpoint
that is down; one row for a router entry.

```
ENDPOINT   BACKEND     STATE  MODEL               CONTEXT  SLOTS     QUEUE  JOBS
box-a      llama.cpp   up     qwen-coder-32b      131k     1/2 free  0      1 running
box-b      vllm        up     deepseek-flash      262k     4/4 free  0      -
box-c      llama.cpp   down   (connection refused)
router     router      up     router              131k-262k

3 of 4 up · config ~/.config/localagents/models.yaml
```

- ENDPOINT, BACKEND: the entry's name and the view's `backend` (a `detect` entry shows the kind
  its server named, as the view already does).
- STATE: `up` or `down`.
- MODEL: the served id. For a down endpoint, the probe's reason in parentheses.
- CONTEXT: the model's probed window, in thousands with a `k`; `-` when unknown. For a router
  entry, the view's `context_range` as `min-max`, or `-` when no real endpoint answered.
- SLOTS: `<free>/<capacity> free`, from the same numbers `fleet.brief` uses; `-` when the view
  has no session facts for the endpoint.
- QUEUE: our queue's waiting count; `-` when unknown.
- JOBS: `<n> running` for our sessions there, plus `<n> foreign` when the endpoint is busy with
  work that is not ours; `-` when neither.
- Columns are padded to the widest cell. No colour, no box drawing.
- The last line: `<up> of <total> up · config <path>`, counting endpoints, the router entry
  included.
- When the view carries `facts_error`: the live columns print, the store's columns read `-`,
  and one line on stderr says the job facts are missing and why.
- No endpoints configured: one sentence saying so and where the config was looked for.

### `--json`

Prints `fleet.brief(view)` as JSON on stdout (the same short form `list_models(brief=True)`
returns, without `valid_s`, which is about the MCP server's look and means nothing here).

### Exit status

0 when at least one real endpoint is up; 1 when none is (including none configured); 2 when the
config cannot be read, with one sentence on stderr.

Amended at the review (2026-12-30): a router entry that is up does not count towards 0, because
with every server behind it down there is nothing to run a job on and `--json` lists no model;
the footer still counts it, as the table shows it. A `--config` path that names no file is exit
2: a typed path that is not there is a mistake, where a default lookup that finds nothing is an
empty fleet.

### The store

The command opens the job store the way the other CLI commands do, to read the queue's facts.
It does not record a look for `run_agent` (that memory belongs to a running MCP server), and it
writes nothing of its own.

## Left to the builder

- The module's name and layout; how the store and registry are opened (follow the nearest
  existing CLI command that does both).
- The exact wording of the stderr sentences.
- Whether the probe's own writes (if `fleet_view` causes any) are acceptable for a read-only
  command: report what it writes, if anything.

## Tests

The renderer over hand-built views: an up endpoint with two models, a down one with a reason, a
router entry, `facts_error`, no session facts, no endpoints. `--json` equals `fleet.brief` of
the same view. Exit statuses 0, 1 and 2. One test through the real `fleet_view` against a fake
endpoint server, as the registry's tests stand one up, in a state dir of the test's own.
