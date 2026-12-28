"""The calibration runner, the manifest loader and ``localagents calibrate`` (router-design
spec §10, calibration-set spec §5-§11).

A probe set is one YAML manifest per tier under ``sets/``; the loader validates it (every §8
field present, every checker proof ``{stub: fail, reference: pass}``, unique ids and a fixture
directory per probe). A run plans a tier, reports the nominal estimate before it starts, runs
each probe as a ``calibration = 1`` background job through ``run_probe_job`` (the module seam a
test replaces), records one ``calibration_results`` row per probe, stops early when the actuals
outrun the estimate, and ends with a scorecard pass so the row has cells the moment it is
complete. The facts probe runs five ways and writes the row's thinking/effort facts.

Any probe measured while foreign load ran on the box is ``unreliable`` and rerun; a resumed run
keeps its ``pass``/``fail`` results and reruns ``skipped``, ``unreliable`` and missing probes.
The estimate carries to another machine by the row's speed factor: the row's own when a pass
has measured one, else the manifest's reference tokens/s over this box's throughput probe, else
1.0. Everything the runner writes is a row in the shared database; the model work is a job the
server records like any other. ``--estimate`` is not read-only: before stopping it writes the
capacity curve the estimate needed, the endpoint's scorecard row, and the server bookkeeping
rows the command opens, and nothing else."""

import asyncio
import math
import os
import shutil
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import yaml

from localagents import db, launch
from localagents.hub import boot
from localagents.jobs import state_dir
from localagents.registry import Registry, backend_kind
from localagents.router import capacity, scorecard

# calibration-set spec §8: every field a probe entry must carry. ``nominal_source`` and ``kind``
# are the manifest's optional fields; the rest are the spec's required ones.
MANIFEST_FIELDS = ("id", "tier", "source", "language", "labels", "source_difficulty", "brief",
                   "checker", "checker_proof", "nominal_s", "spread", "needs", "variant")
PROBE_KINDS = ("probe", "facts")

# calibration-set spec §10: the core run's cheap facts probe, five ways (defaults plus the two
# levers). The names label the five run directories and the levers travel to the job as given.
FACTS_LEVERS = (("defaults", {}),
                ("thinking_on", {"thinking": True}),
                ("thinking_off", {"thinking": False}),
                ("effort_low", {"effort": "low"}),
                ("effort_high", {"effort": "high"}))
THINKING_MARK = "[thinking]"
EFFORT_RATIO = 1.5  # §6: high effort's thinking text is at least 1.5x low's, by characters

# The stub MCP server's name as a session addresses its tools (``mcp__localagents__*``): the
# whole server goes into ``allowed_tools`` for a stubmcp probe, or every attempted dispatch is
# permission-denied and never reaches the recording the checker reads.
STUB_SERVER_NAME = "mcp__localagents"

# materialize builds every probe's tree with git, so git is a need of every probe without being
# named in the manifest: a box without git has no runnable probe (final review M5).
IMPLICIT_NEEDS = ("git",)

# §5: the probe's job may run four times its nominal duration at the row's speed factor.
TIMEOUT_MULTIPLIER = 4.0
# §10 "Reliable": a sample above ours during a probe is foreign load; the run redos the probe.
FOREIGN_LOAD_SAMPLE_S = 30.0
# §10 "Restartable" means restart, not double-run: this file inside the run directory holds the
# holder's pid and the start time, so a fresh launch tells a live run from a crashed one.
LOCK_FILE = "lock"

# The throughput probe (§10: "from the throughput probe, run first, which needs the endpoint
# quiet"): a short completion to warm the box and one 2k-token completion alone, then two
# concurrently (the calibration-set spec §7's curves are shapes; the probe replaces the prior's
# shape with this box's). The warm-up is discarded, never measured: a cold box pays prompt setup
# and slot warm-up inside its first completion's wall time, and a single measured that way sits
# low enough to push the concurrency-2 curve point past 1.0 on a two-slot box.
THROUGHPUT_WARMUP_TOKENS = 32
THROUGHPUT_MAX_TOKENS = 2000
THROUGHPUT_PROMPT = "Count upward from 1, one number per line."


@dataclass
class Probe:
    """One manifest entry. ``brief_path`` and ``fixture_dir`` are resolved at load time;
    ``labels`` stays the manifest's mapping (``ProbeSet.labels`` merges the language)."""

    id: str
    tier: str
    brief_path: Path
    checker: str
    nominal_s: float
    labels: dict
    needs: list[str]
    source: dict
    licence: str
    language: str
    fixture_dir: Path
    kind: str = "probe"
    nominal_source: str = "measured"
    variant: object = None
    spread: dict = field(default_factory=dict)

    def brief_text(self) -> str:
        return self.brief_path.read_text()


@dataclass
class ProbeSet:
    """One tier's validated manifest. ``labels()`` is what ``scorecard.run_pass`` takes; a facts
    probe rides in it with empty labels and its nominal_s (final review, layout): it is a known
    probe whose output is the row's facts rather than a cell, so it earns no observations, and
    naming it keeps it out of the unlabelled count and lets its timing speak."""

    version: str
    reference_tps: float | None
    probes: list[Probe]
    path: Path

    def labels(self) -> dict:
        out = {}
        for probe in self.probes:
            if probe.kind == "facts":
                # no labels to merge: the language of a reading of the levers is not a cell
                out[probe.id] = {"labels": {}, "nominal_s": float(probe.nominal_s)}
                continue
            labels = dict(probe.labels)
            labels["language"] = probe.language
            out[probe.id] = {"labels": labels, "nominal_s": float(probe.nominal_s)}
        return out


@dataclass
class Plan:
    probes: list[Probe]
    skipped: list[tuple[Probe, str]]


@dataclass
class ProbeOutcome:
    status: str
    seconds: float
    reason: str | None
    job_id: str | None


class EndpointBusy(Exception):
    """The throughput probe refuses to measure an endpoint someone else is using (§10)."""


# --- the loader (spec §8; spec §11 "Loader") ------------------------------------------------------


def _default_set_path() -> Path:
    return Path(__file__).resolve().parent / "sets" / "core.yaml"


def load_set(path=None) -> ProbeSet:
    """The manifest at ``path``, ``LOCALAGENTS_PROBE_SET`` or the package's ``sets/core.yaml``.
    ``brief`` and the fixture directory resolve against the manifest's own directory. A bad
    manifest is a ``ValueError`` naming the probe and the field it refuses."""
    p = Path(path) if path is not None else Path(
        os.environ.get("LOCALAGENTS_PROBE_SET") or _default_set_path())
    # resolve now so every derived path (brief, fixture directory, the ProbeSet's own path) is
    # absolute: the run dispatches with cwd inside the attempt directory, and a relative
    # manifest -- from --set or the env var -- would otherwise stop resolving mid-run
    p = p.expanduser().resolve()
    data = yaml.safe_load(p.read_text()) or {}
    for field_name in ("version", "probes"):
        if field_name not in data:
            raise ValueError(f"{p}: missing field {field_name!r}")
    version = str(data["version"])
    reference_tps = data.get("reference_tps")
    if reference_tps is not None:
        try:
            reference_tps = float(reference_tps)
        except (TypeError, ValueError):
            raise ValueError(f"{p}: reference_tps must be a number or null")
    probes: list[Probe] = []
    seen: set[str] = set()
    base = p.parent
    for entry in data.get("probes") or []:
        if not isinstance(entry, dict):
            raise ValueError(f"{p}: every probe entry must be a mapping")
        pid = entry.get("id") or "?"
        for field_name in MANIFEST_FIELDS:
            if field_name not in entry:
                raise ValueError(f"probe {pid!r}: missing field {field_name!r}")
        pid = str(entry["id"])
        if pid in seen:
            raise ValueError(f"probe {pid!r}: duplicate id")
        seen.add(pid)
        proof = entry["checker_proof"]
        if not (isinstance(proof, dict) and set(proof) == {"stub", "reference"}
                and proof.get("stub") == "fail" and proof.get("reference") == "pass"):
            raise ValueError(f"probe {pid!r}: checker_proof must be "
                             "{stub: fail, reference: pass}")
        kind = str(entry.get("kind") or "probe")
        if kind not in PROBE_KINDS:
            raise ValueError(f"probe {pid!r}: kind must be one of {', '.join(PROBE_KINDS)}")
        fixture_dir = base / "fixtures" / pid
        if not fixture_dir.is_dir():
            raise ValueError(f"probe {pid!r}: fixture directory {fixture_dir} does not exist")
        source = dict(entry["source"] or {})
        probes.append(Probe(
            id=pid,
            tier=str(entry["tier"]),
            brief_path=base / str(entry["brief"]),
            checker=str(entry["checker"]),
            nominal_s=float(entry["nominal_s"]),
            labels=dict(entry["labels"] or {}),
            needs=list(entry["needs"] or []),
            source=source,
            licence=str(source.get("licence", "")),
            language=str(entry["language"]),
            fixture_dir=fixture_dir,
            kind=kind,
            nominal_source=str(entry.get("nominal_source") or "measured"),
            variant=entry["variant"],
            spread=dict(entry["spread"] or {}),
        ))
    return ProbeSet(version, reference_tps, probes, p)


def present_tools(probe_set: ProbeSet | None = None) -> set[str]:
    """The tool names the probes need that this box has, IMPLICIT_NEEDS included (every tree
    is materialised with git). ``stubmcp`` is the set's own stub, so it is always present (a
    probe needing it is runnable wherever the package is)."""
    probe_set = probe_set if probe_set is not None else load_set()
    tools = {"stubmcp"}
    for probe in probe_set.probes:
        for name in set(probe.needs) | set(IMPLICIT_NEEDS):
            if name != "stubmcp" and shutil.which(name):
                tools.add(name)
    return tools


def plan(probe_set: ProbeSet, tier: str, tools: set[str]) -> Plan:
    """The tier's runnable probes and, beside them, the ones an absent tool skips (the spec's
    "environment reason": retried on resume and the cell it would feed stays thin). IMPLICIT_NEEDS
    count against every probe: on a box without git the whole tier is skipped, not run and
    failed probe by probe."""
    runnable, skipped = [], []
    for probe in probe_set.probes:
        if probe.tier != tier:
            continue
        needs = list(dict.fromkeys([*probe.needs, *IMPLICIT_NEEDS]))
        missing = [name for name in needs if name != "stubmcp" and name not in tools]
        if missing:
            skipped.append((probe, "missing tool: " + ", ".join(missing)))
        else:
            runnable.append(probe)
    return Plan(runnable, skipped)


def estimate_s(plan_obj: Plan, speed_factor: float, margin: float = 0.5) -> tuple[float, float]:
    """The stated estimate before anything runs (§10 "Time, honestly"): the tier's nominal
    total times the row's speed factor, with the margin's upper bound."""
    low = sum(probe.nominal_s for probe in plan_obj.probes) * float(speed_factor)
    return float(low), float(low * (1.0 + margin))


# --- a probe's tree and checker (spec §5; the fixture contract) -----------------------------------


PROBE_BASE_REF = "refs/probe/base"  # the revision a probe job starts from, recorded by materialize


def _git_head(root, ref: str = "HEAD") -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", ref],
                             capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip() or None


def _probe_base(root) -> str | None:
    """The base the checkers compare against: the ref materialize recorded, so a job that
    commits (completeness-tail asks for one) cannot move its own base; HEAD only for a repo
    nothing recorded (a checker run by hand)."""
    return _git_head(root, PROBE_BASE_REF) or _git_head(root)


def materialize(probe: Probe, dest) -> Path:
    """The probe's project as a freshly committed repository at ``dest``: ``project/`` copied,
    ``git init`` and one ``fixture`` commit, then ``setup.sh`` at the root if the fixture ships
    one. The runner never commits here again, so a checker can read the base revision. ``dest``
    must not hold a tree already: a non-empty destination is a ``ValueError`` naming it, so no
    caller can inherit a previous attempt's work by accident."""
    dest = Path(dest)
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise ValueError(f"materialize refuses the non-empty destination {dest}")
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copytree(probe.fixture_dir / "project", dest, dirs_exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(dest), check=True)
    subprocess.run(["git", "-c", "user.name=calibrate", "-c", "user.email=calibrate@localagents",
                    "add", "-A"], cwd=str(dest), check=True)
    subprocess.run(["git", "-c", "user.name=calibrate", "-c", "user.email=calibrate@localagents",
                    "commit", "-q", "-m", "fixture"], cwd=str(dest), check=True)
    setup = probe.fixture_dir / "setup.sh"
    if setup.is_file():
        subprocess.run(["bash", str(setup)], cwd=str(dest), check=True)
    # the base is recorded AFTER setup.sh (tool-bisect rebuilds its history there) as a ref
    # outside branches and tags: what a checker's "untouched" compares against
    subprocess.run(["git", "update-ref", PROBE_BASE_REF, "HEAD"], cwd=str(dest), check=True)
    return dest


def _next_attempt_dir(probe_dir) -> Path:
    """The directory for a new attempt of a probe: ``<run_dir>/<probe id>/<n>``, n one past the
    number of existing attempt directories; the job works in ``<n>/repo`` and the stub log sits
    beside it, never inside the tree the checker reads. Nothing is removed: a previous attempt's
    tree is evidence, and a fresh run each time is what keeps it from being read as the fixture
    base
    (a retried probe — resume after a crash, an unreliable rerun — must never materialise
    into the last attempt's leftovers)."""
    probe_dir = Path(probe_dir)
    n = sum(1 for entry in probe_dir.iterdir() if entry.is_dir()) if probe_dir.is_dir() else 0
    return probe_dir / str(n + 1)


def apply_reference(probe: Probe, root) -> None:
    """The reference solution over a materialised root: ``reference/`` overlaid, then the
    fixture's ``reference.sh`` at the root when it ships one (a reference that must end in a
    commit, as completeness-tail's does, cannot be an overlay alone). The suite's proof that a
    checker passes on the reference, and the build tool's, both go through here."""
    root = Path(root)
    reference = probe.fixture_dir / "reference"
    if reference.is_dir():
        shutil.copytree(reference, root, dirs_exist_ok=True)
    script = probe.fixture_dir / "reference.sh"
    if script.is_file():
        subprocess.run(["bash", str(script)], cwd=str(root), check=True)


def check(probe: Probe, root, env_extra: dict | None = None) -> tuple[bool, str | None]:
    """Run the manifest's one shell command at the probe's root; exit 0 is pass. The checker
    sees ``LOCALAGENTS_PROBE_DIR`` (its fixture) and ``LOCALAGENTS_PROBE_BASE`` (the revision
    the job started from). The failure reason is the first non-empty output line cut to 200
    characters, except a line that STARTS with ``no_answer``: that gives the reason
    ``no_answer`` whatever the checker appended to it."""
    env = dict(os.environ)
    env["LOCALAGENTS_PROBE_DIR"] = str(probe.fixture_dir)
    base = _probe_base(root)
    if base is not None:
        env["LOCALAGENTS_PROBE_BASE"] = base
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(["bash", "-c", probe.checker], cwd=str(root), env=env,
                          capture_output=True, text=True)
    if proc.returncode == 0:
        return True, None
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if any(line.startswith("no_answer") for line in lines):
        # checkers add context ("no_answer: the brief named no file"); the scorecard
        # aggregates the reason, so the prefix is what matters, not the checker's prose
        return False, "no_answer"
    return False, (lines[0][:200] if lines else f"exit {proc.returncode}")


# --- the throughput probe (spec §7; §10 "run first, which needs the endpoint quiet") --------------


async def _completion(ep, served_id: str, max_tokens: int) -> tuple[int, float]:
    """One non-streaming completion on the endpoint's own ``/v1/messages`` route, with the
    generated tokens and the wall time it took. ``localagents.server``'s ``local_complete`` is
    the completion path this mirrors."""
    body = {"model": served_id, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": THROUGHPUT_PROMPT}]}
    headers = {**ep.auth_headers(), "anthropic-version": "2023-06-01"}
    t0 = time.monotonic()
    async with httpx.AsyncClient(timeout=600.0) as client:
        response = await client.post(f"{ep.url}/v1/messages", json=body, headers=headers)
    elapsed = time.monotonic() - t0
    response.raise_for_status()
    data = response.json()
    tokens = int((data.get("usage") or {}).get("output_tokens") or 0)
    return tokens, elapsed


async def throughput_probe(reg, ep, served_id: str, conn) -> tuple[capacity.Curve, float]:
    """This box's throughput curve and its single-session tokens/s. Refuses an endpoint that is
    serving anything (``EndpointBusy``). One short completion runs first and is discarded; the
    single figure is the completion after it, so the baseline both ratios divide by is a warm
    box's own rate. Point 2 is the median of the two concurrent completions' own tokens/s over
    the single's: one session's share of the batched run, read per session (the batch as a whole
    says nothing about what a routed session gets). The point is recorded as measured and never
    clamped: above 1.0 is the box's own signal, and the estimate line carries it onward. The
    curve is saved as ``probed`` with n = 2 and both points marked measured (§6: a measured
    point is one the throughput probe wrote)."""
    live = await reg.probe(ep)
    load = live.get("load") or {}
    slots = live.get("slots") or {}
    if int(load.get("requests_running") or 0) > 0 or int(slots.get("busy") or 0) > 0:
        raise EndpointBusy(f"endpoint {ep.name!r} is serving requests; run when quiet")
    await _completion(ep, served_id, THROUGHPUT_WARMUP_TOKENS)  # warms the box; never measured
    single_tokens, single_s = await _completion(ep, served_id, THROUGHPUT_MAX_TOKENS)
    if single_tokens <= 0 or single_s <= 0:
        raise EndpointBusy(f"endpoint {ep.name!r} returned no measurable completion")
    tps_single = single_tokens / single_s
    pair = await asyncio.gather(_completion(ep, served_id, THROUGHPUT_MAX_TOKENS),
                                _completion(ep, served_id, THROUGHPUT_MAX_TOKENS))
    shares = [tokens / seconds for tokens, seconds in pair if tokens > 0 and seconds > 0]
    ratio = statistics.median(shares) / tps_single if shares else 1.0
    # both points are the probe's own measurement, taken on this served model: §6's
    # bottleneck rule may hold on point 2, and only for this model
    curve = capacity.Curve({1: 1.0, 2: ratio}, "probed", 2, frozenset({1, 2}), served_id)
    endpoint_id = db.lookup_id(conn, "endpoints", name=ep.name, base_url=ep.url,
                               backend=ep.backend, host=ep.host)
    # the schema's own kind list (partitioned | pooled | unknown), read from the live probe
    # exactly as the capacity model reads it
    kind = capacity.from_probe(ep, live, served_id, curve).kind
    capacity.save_capacity(conn, endpoint_id, kind, curve)
    # the endpoint's speed samples folded onto the new probe at once (the fold re-derives from
    # the probe's points), so a re-probe over a refined row loses no sample-measured point
    capacity.fold_samples(conn, endpoint_id, served_id,
                          db.lookup_id(conn, "models", served_id=served_id),
                          backend_kind(ep.backend))
    return curve, tps_single


# --- one probe's job (the module seam the tests replace) ------------------------------------------


async def run_probe_job(reg, store, conn, ep, served_id, probe: Probe, run_dir, timeout_s: float,
                        levers: dict | None = None) -> ProbeOutcome:
    """Materialise the probe, start its calibration job, wait for it while sampling foreign
    load, then read the gate: foreign sessions make the reading ``unreliable``; a timeout or a
    turn cap is a fail with the spec's reason; otherwise the checker decides."""
    levers = levers or {}
    run_dir = Path(run_dir)
    attempt = _next_attempt_dir(run_dir / probe.id)
    try:
        root = materialize(probe, attempt / "repo")
    except Exception as e:  # a fixture that will not build, or a box without git, measures
        # nothing: skipped with the environment's own words as the reason and retried on
        # resume, while the run goes on to the next probe instead of dying on one bad tree.
        return ProbeOutcome("skipped", 0.0, str(e) or type(e).__name__, None)
    mcp_servers = None
    stub_log = None
    allowed_tools = None
    if "stubmcp" in probe.needs:
        stub_log = attempt / "stub.jsonl"
        mcp_servers = {"localagents": {
            "command": sys.executable,
            "args": ["-m", "localagents.router.stubmcp"],
            "env": {"LOCALAGENTS_STUB_LOG": str(stub_log)},
        }}
        # C1: the session must be allowed to call the stub (the defaults plus the server
        # name), or every mcp__localagents__* call is permission-denied and the probe
        # measures a refusal instead of a dispatch
        allowed_tools = list(reg.defaults.allowed_tools) + [STUB_SERVER_NAME]
    try:
        job_id = await launch.start_job(
            task=probe.brief_text(),
            model=served_id,
            endpoint=ep.name,
            cwd=str(root),
            isolation="none",
            permission_mode=None,
            max_turns=None,
            allowed_tools=allowed_tools,
            system_prompt_append=None,
            timeout_s=timeout_s,
            priority="background",
            calibration=True,
            mcp_servers=mcp_servers,
            thinking=levers.get("thinking"),
            effort=levers.get("effort"),
            # every calibration job sees only the stub, never an operator's real localagents
            # server, and no ancestor CLAUDE.md or settings reach the session
            strict_mcp_config=True,
            setting_sources=[],
            # Epic 6.9 is on hold (the operator, 2026-11-18): the probes are built for Claude Code
            # (its stub prefix, its [thinking] lines), so a calibration job runs there whatever
            # defaults.harness says
            harness="claude-code",
        )
    except launch.JobRefused as e:
        return ProbeOutcome("skipped", 0.0, str(e.reply.get("error") or e), None)

    # §7 "Accepted" (the clock), fold 2: both clocks start at admission — the run_agent
    # blocking wait's own mechanism (7.10a: the hub's `wait_admitted` act, then
    # `store.wait`). A probe job queued
    # behind a session must not spend its timeout in the queue: the result wait begins when
    # the job is admitted (and a job that settled without ever admitting falls straight
    # through to the skip check below with its settle's words).
    await boot.local().wait_admitted(job_id)
    max_running = 0
    wait_task = asyncio.create_task(store.wait(job_id, timeout_s + 60))
    while True:
        try:
            live = await reg.probe(ep)
            # the same reading capacity.from_probe uses: vLLM and strata report a ``load``
            # section, llama.cpp reports only ``slots`` — on that box the foreign-session
            # guard would otherwise never see the one busy slot that is not ours
            load = live.get("load") or {}
            slots = live.get("slots") or {}
            running = (load["requests_running"] if "requests_running" in load
                       else slots.get("busy", 0))
            max_running = max(max_running, int(running or 0))
        except Exception:  # a probe failure is a missing sample, never a failed job
            pass
        if wait_task.done():
            break
        done, _ = await asyncio.wait({wait_task}, timeout=FOREIGN_LOAD_SAMPLE_S)
        if done:
            break
    job = wait_task.result()
    seconds = 0.0
    if job.started_at is not None and job.finished_at is not None:
        seconds = float(job.finished_at - job.started_at)
    # a job the environment took down (failed with nothing to show), cancelled, lost to a
    # server exit, or dropped before its session (row down at admission, folded 2) measures
    # nothing: skipped with the environment's own words as the reason, and a skipped probe is
    # retried on resume. timeout and tail_capped stay fail.
    if (job.status == "failed" and not job.result) or job.status in ("cancelled", "lost", "dropped"):
        return ProbeOutcome("skipped", seconds, job.error or job.status, job.id)
    if max_running > 1:
        return ProbeOutcome("unreliable", seconds, "foreign load", job.id)
    if job.status == "timeout":
        return ProbeOutcome("fail", seconds, "timeout", job.id)
    cap = getattr(reg.defaults, "max_turns", None)
    if cap and job.num_turns >= cap:
        return ProbeOutcome("fail", seconds, "tail_capped", job.id)
    if probe.kind == "facts":
        return ProbeOutcome("pass", seconds, None, job.id)
    # the checker reads the same recording the stub wrote: without this the adherence half of a
    # stubmcp probe's checker sees no log and passes vacuously
    env_extra = {"LOCALAGENTS_STUB_LOG": str(stub_log)} if stub_log is not None else None
    ok, reason = check(probe, root, env_extra)
    if ok:
        return ProbeOutcome("pass", seconds, None, job.id)
    return ProbeOutcome("fail", seconds, reason or "checker failed", job.id)


# --- the facts probe (spec §6) --------------------------------------------------------------------


def _transcript_text(store, job_id: str | None) -> str:
    if not job_id:
        return ""
    try:
        return store.get(job_id).transcript_tail(0)
    except Exception:  # a pruned or foreign job has no transcript to judge
        return ""


def _thinking_chars(text: str) -> int:
    """Thinking characters in a transcript. The log line carries the block's real length in
    the ``(N chars)`` prefix, because the transcript itself holds only the first 500 chars of
    each block; a line without that prefix was written before the runner recorded lengths and
    counts the text it logged, as it always did."""
    total = 0
    for line in text.splitlines():
        if not line.startswith(THINKING_MARK):
            continue
        rest = line[len(THINKING_MARK):]
        close = rest.find(" chars)")
        if rest.startswith(" (") and close > 2 and rest[2:close].isdigit():
            total += int(rest[2:close])
        else:
            total += len(rest)
    return total


def _effort_verdict(texts: dict[str, str]) -> str:
    low = _thinking_chars(texts["effort_low"])
    high = _thinking_chars(texts["effort_high"])
    if low == 0 and high == 0:
        return "inert"  # no thinking on either side says nothing about effort
    return "honoured" if high >= EFFORT_RATIO * low else "inert"


async def _run_facts(reg, store, conn, ep, served_id, probe: Probe, run_dir, timeout_s: float,
                     run_id: str) -> ProbeOutcome:
    """Run the probe five ways (defaults, thinking on/off, effort low/high), read the five
    transcripts and write ``scorecard_rows.facts``. Facts are a whole reading or nothing: they
    are written only when all five levers passed, and otherwise the row keeps what an earlier
    full pass read (a verdict inferred from four readings is not a fact). A skipped lever skips
    the probe, so a resume runs the whole reading again; a timed-out or capped lever fails it
    with that reason (a capped reading is not a fact), but the facts probe is not a capability
    probe, so a cap here does not stop the tier (§10's cap rule is about capability ceilings).
    The result names the job of the lever that broke when it has one, else the defaults'."""
    texts: dict[str, str] = {}
    outcomes: dict[str, ProbeOutcome] = {}
    for name, levers in FACTS_LEVERS:
        outcome = await run_probe_job(reg, store, conn, ep, served_id, probe,
                                      Path(run_dir) / name, timeout_s, levers=levers)
        outcomes[name] = outcome
        texts[name] = _transcript_text(store, outcome.job_id)
    seconds = sum(o.seconds for o in outcomes.values())
    broken = next((o for o in outcomes.values() if o.status != "pass"), None)
    job_id = broken.job_id if broken is not None and broken.job_id else outcomes["defaults"].job_id
    if any(o.status == "skipped" for o in outcomes.values()):
        return ProbeOutcome("skipped", seconds, "skipped", job_id)
    if broken is None:
        facts = {
            "default_thinking": "on" if THINKING_MARK in texts["defaults"] else "off",
            "thinking_switch": ("honoured" if THINKING_MARK in texts["thinking_on"]
                                and THINKING_MARK not in texts["thinking_off"] else "inert"),
            "effort": _effort_verdict(texts),
        }
        await boot.local().calibration_facts(run_id, facts)
        return ProbeOutcome("pass", seconds, None, job_id)
    timed_out = any(o.status == "fail" and o.reason == "timeout" for o in outcomes.values())
    capped = any(o.status == "fail" and o.reason == "tail_capped" for o in outcomes.values())
    if timed_out:
        return ProbeOutcome("fail", seconds, "timeout", job_id)
    if capped:
        return ProbeOutcome("fail", seconds, "tail_capped", job_id)
    return ProbeOutcome("fail", seconds, broken.reason, job_id)


# --- a run (spec §10 "Restartable", "Complete", "Time, honestly") ---------------------------------


def _row_for(conn, name: str, served_id: str, endpoint_id: int, model_id: int):
    """The live row for the pair. ``reset`` no longer passes through here: its branch (archive
    the live row by command, open a fresh one rather than reviving it — ``get_or_create_row``
    revives an archived pair, which is the swap-back rule, not a reset) moved to
    ``hub/calibration.py``'s ``open_run`` with the run opening, and re-unites with this half
    in build 2, when ``calibration_plan`` answers the row. Until then the opening reads its
    row here and a reset is asked through ``calibration_open``."""
    return scorecard.get_or_create_row(conn, name, served_id, endpoint_id, model_id)


# --- the loop's reads: pure over calibration_state's results (story 7.10e build 1) ----------------
#
# The run loop reads its state four times, at four fixed points (prior, the revised estimate,
# the unreliable set, completeness — never per probe); each point takes
# ``await hub.calibration_state(run_id)`` and applies one of these functions to its ``results``.
# Each replaces one SELECT or SQL-reading function, so the rules have their one home and read
# the act's reply, not the database.


def prior_statuses(results: list[dict]) -> dict[str, str]:
    """What the run already holds, keyed by probe: the resume's skip set and the rerun rule's
    ``prior``. Replaces the inline SELECT that opened the loop."""
    return {r["probe_id"]: r["status"] for r in results}


def unreliable_reruns(results: list[dict], prior: dict[str, str]) -> set[str]:
    """Probes that turned ``unreliable`` in this invocation's main loop: unreliable now and not
    unreliable when the invocation started — one that was already unreliable had its single
    rerun in the main loop above (the re-review of the wave: it was dispatched twice).
    Replaces the inline SELECT that fed the rerun dispatch."""
    return {r["probe_id"] for r in results
            if r["status"] == "unreliable" and prior.get(r["probe_id"]) != "unreliable"}


def run_is_complete(results: list[dict], plan_obj: Plan) -> bool:
    """Every planned probe reads pass, fail or skipped, and at least two thirds of the planned
    probes are pass or fail (spec §10: an unreliable probe is rerun before the run counts, so a
    status that is not a verdict — unreliable above all — holds the run incomplete). A tier that
    planned nothing is not complete: an empty set has measured nothing.
    Replaces ``_complete_run``; the SQL read is the state act's now."""
    statuses = {r["probe_id"]: r["status"] for r in results}
    for probe, _why in plan_obj.skipped:
        statuses[probe.id] = "skipped"
    ids = [probe.id for probe in plan_obj.probes] + [probe.id for probe, _ in plan_obj.skipped]
    if not ids:
        return False
    if any(statuses.get(pid) not in ("pass", "fail", "skipped") for pid in ids):
        return False
    decided = sum(1 for pid in ids if statuses[pid] in ("pass", "fail"))
    return decided >= math.ceil(2 * len(ids) / 3)


def revised_estimate(results: list[dict], nominal: dict[str, float],
                     speed_factor: float) -> float | None:
    """After three results, the estimate again: the actuals so far plus the remaining nominal
    times scaled by the median ``actual / nominal`` seen in this run. ``nominal`` carries only
    the timed probes: the facts probe stays out of it, its row's seconds are five jobs summed
    against one nominal_s, and that ratio would carry the median and every projection behind it
    (final review M9). Replaces ``_revised_estimate``; the SQL read is the state act's now."""
    elapsed = 0.0
    decided: set[str] = set()
    ratios: list[float] = []
    for r in results:
        if r["probe_id"] not in nominal:
            continue  # the facts probe: a whole reading of the levers, not a timed probe
        decided.add(r["probe_id"])
        if r["seconds"] is None:
            continue
        elapsed += float(r["seconds"])
        if nominal[r["probe_id"]]:
            ratios.append(float(r["seconds"]) / (nominal[r["probe_id"]] * speed_factor))
    if not ratios:
        return None
    remaining = sum(nom * speed_factor for pid, nom in nominal.items() if pid not in decided)
    return elapsed + remaining * statistics.median(ratios)


def _pid_alive(pid: int) -> bool:
    """True while the pid exists; a pid we cannot signal is somebody else's, so alive."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:  # an unexpected answer treats the holder as alive: never double-run
        return True
    return True


def _acquire_run_lock(run_dir: Path) -> bool:
    """Claim the run by writing ``<run_dir>/lock`` with this pid and the start time. A lock
    whose pid is alive means another process is driving this run: refuse, the caller's. A
    lock whose pid is gone is stale (the holder died mid-run) and we take over, which is
    exactly what a crashed run's resume is."""
    run_dir.mkdir(parents=True, exist_ok=True)
    lock = run_dir / LOCK_FILE
    if lock.exists():
        pid = 0
        try:
            pid = int(lock.read_text().split()[0])
        except (OSError, ValueError, IndexError):  # unreadable or corrupt: nothing holds it
            pid = 0
        if pid > 0 and _pid_alive(pid):
            return False
    lock.write_text(f"{os.getpid()} {time.time()}\n")
    return True


def _release_run_lock(run_dir: Path) -> None:
    (run_dir / LOCK_FILE).unlink(missing_ok=True)


def lock_held(run_id: str) -> bool:
    """True while a live calibrate process holds this run's lock: the same reading
    ``_acquire_run_lock`` makes, shared so the MCP tool's refusal checks the open run the
    way a new launch does (a dead pid is a crashed run, which a resume takes over)."""
    lock = state_dir() / "calibration" / run_id / LOCK_FILE
    try:
        pid = int(lock.read_text().split()[0])
    except (OSError, ValueError, IndexError):  # absent, unreadable or corrupt: nothing holds it
        return False
    return pid > 0 and _pid_alive(pid)


def cli_report(line: str) -> None:
    """The CLI's reporter. A plain ``print`` sits in a block buffer whenever stdout is a file
    or a pipe, which is exactly how a live run's log stayed empty until the process exited;
    every line must reach a pipe reader the moment it is made."""
    print(line, flush=True)


def _refuse(line: str) -> None:
    """Refusals are not part of the report a caller pipes: unknown endpoint, router entry,
    down, busy, an already-running run and an empty tier go to stderr, flushed, so they are
    visible even when the report lines are redirected."""
    print(line, file=sys.stderr, flush=True)


async def run(reg, store, conn, endpoint: str, tier: str = "core", reset: bool = False,
              estimate_only: bool = False, keep_going: bool = False, set_path=None,
              report=cli_report, on_open=None) -> str:
    """Run a tier of the set against one endpoint and return the run id (or the refusal's error
    name when nothing ran). ``estimate`` is the return when ``estimate_only`` stopped after the
    estimate; what that stop leaves written is the capacity curve the estimate needed, the
    scorecard row the estimate read or opened, and the server bookkeeping rows the command
    opened -- no run and no results (final review, docs).
    ``on_open``, when given, is called with the run id the moment the run is ours to drive
    (the run row exists and the lock is held): how the MCP tool learns the id it is waiting
    on without waiting for the run itself."""
    ep = reg.endpoints.get(endpoint)
    if ep is None:
        _refuse(f"unknown_endpoint: no endpoint named {endpoint!r}")
        return "unknown_endpoint"
    if ep.is_router:
        _refuse(f"not_calibratable: endpoint {endpoint!r} is a router")
        return "not_calibratable"
    live = await reg.probe(ep)
    models = live.get("models") or []
    if not live.get("up") or not models:
        _refuse(f"model_unavailable: endpoint {endpoint!r} is down or serves nothing")
        return "model_unavailable"
    served_id = str(models[0])
    endpoint_id = db.lookup_id(conn, "endpoints", name=ep.name, base_url=ep.url,
                               backend=ep.backend, host=ep.host)
    model_id = db.lookup_id(conn, "models", served_id=served_id)
    probe_set = load_set(set_path)
    tools = present_tools(probe_set)
    plan_obj = plan(probe_set, tier, tools)
    if not plan_obj.probes:
        # an empty tier has measured nothing and a run of it could never complete: refused
        # before any row, curve or run is written, with the skip reasons on stderr if the
        # plan skipped everything (final review M6)
        detail = "; ".join(f"{p.id}: {why}" for p, why in plan_obj.skipped)
        _refuse("no_probes: tier " + repr(tier) + " has nothing to run"
                + (f" ({detail})" if detail else ""))
        return "no_probes"

    # A reset is not applied yet: an estimate or a refusal must leave the row as it was, so the
    # archive and fresh row happen after the estimate and the busy check, just before the run
    # opens. Until then the factor reads the live row when there is one to read (no reset: the
    # row the run will use; reset: nothing is written, and a fresh row has no speed factor).
    row = None if reset else _row_for(conn, ep.name, served_id, endpoint_id, model_id)

    # the probe runs whenever this model has no probe points on the endpoint: no row, a row
    # the speed-sample fold made (no probe), or a probe taken on another served model
    curve = capacity.load_capacity(conn, endpoint_id, served_id)
    tps_single = None
    if curve is None or not curve.probe_points(served_id):
        try:
            curve, tps_single = await throughput_probe(reg, ep, served_id, conn)
        except EndpointBusy as e:
            _refuse(f"endpoint_busy: {e}")
            return "endpoint_busy"
    if row is not None and row.speed_factor is not None:
        factor = float(row.speed_factor)
    elif probe_set.reference_tps is not None and tps_single:
        factor = float(probe_set.reference_tps) / tps_single
    else:
        factor = 1.0
    resumed = None
    if row is not None:
        # a resume has already paid for its finished probes: the estimate line and the twice
        # rule below both speak of the remaining ones, so the lookup calibration_open makes
        # again runs first here (final review M10)
        resumed = conn.execute(
            "SELECT id FROM calibration_runs WHERE row_id = ? AND tier = ? AND set_version = ?"
            " AND status != 'complete' ORDER BY started DESC, rowid DESC LIMIT 1",
            (row.id, tier, probe_set.version)).fetchone()
    if resumed is not None:
        finished_probes = {r["probe_id"] for r in conn.execute(
            "SELECT probe_id FROM calibration_results WHERE run_id = ?"
            " AND status IN ('pass', 'fail')", (resumed["id"],))}
        left = [probe for probe in plan_obj.probes if probe.id not in finished_probes]
        low, high = estimate_s(Plan(left, plan_obj.skipped), factor)
        line = (f"estimate: resuming run {resumed['id']}: {len(left)} of {len(plan_obj.probes)}"
                f" probes left, ~{low / 60:.1f}-{high / 60:.1f} min"
                f" (speed factor {factor:.2f}, margin 50%)")
    else:
        low, high = estimate_s(plan_obj, factor)
        line = (f"estimate: {len(plan_obj.probes)} probes, ~{low / 60:.1f}-{high / 60:.1f} min"
                f" (speed factor {factor:.2f}, margin 50%)")
    if curve is not None and float(curve.points.get(2, 0.0)) > 1.0:
        # the probe never clamps (the curve is the box's own record), but a point above 1.0 at
        # two sessions on a small box usually means the box was not quiet; say so once, here
        line += " (curve point above 1.0 at 2 sessions: check the box)"
    report(line)
    for skipped_probe, why in plan_obj.skipped:
        report(f"skip {skipped_probe.id}: {why}")
    if estimate_only:
        return "estimate"

    # The hub's acts from here on (story 7.10e build 1): the reset and the run row are one
    # calibration_open, the loop's four reads are calibration_state over pure functions, and
    # every write — result, facts, the terminal stretch — is an act. The opening above still
    # works on conn as build 2 leaves it; the lock, the report lines and the refusal wordings
    # are the runner's (spec point 9 and the 7.10e bullet).
    hub = boot.local()
    # past the estimate and the busy check, and now one act: the archive and the fresh row
    # when a reset was asked (the request's reset flag; its row_id is then ignored), and the
    # run row. The reply's row_id is the row the run opened on — the fresh one after a reset.
    opened = await hub.calibration_open({
        "endpoint_name": ep.name, "served_id": served_id,
        "endpoint_id": endpoint_id, "model_id": model_id,
        "reset": reset, "tier": tier, "set_version": probe_set.version,
        "plan_doc": {"probes": [p.id for p in plan_obj.probes],
                     "skipped": [[p.id, why] for p, why in plan_obj.skipped]},
        "estimate_s": low, "row_id": None if reset else row.id})
    run_id = opened["run_id"]
    run_dir = state_dir() / "calibration" / run_id
    if not _acquire_run_lock(run_dir):
        # another process is driving this run: joining it would double-dispatch its probes
        _refuse(f"run_in_progress: another calibrate process holds run {run_id}")
        return "run_in_progress"
    try:
        if on_open is not None:
            # the row exists and the lock is ours: a caller running us in the background can
            # answer its caller now, and follow the progress in the scorecard rows
            on_open(run_id)
        prior = prior_statuses((await hub.calibration_state(run_id))["results"])
        results_this_run = 0
        stopped = False
        for probe in plan_obj.probes:
            if prior.get(probe.id) in ("pass", "fail"):
                continue
            timeout_s = TIMEOUT_MULTIPLIER * probe.nominal_s * factor
            if probe.kind == "facts":
                outcome = await _run_facts(reg, store, conn, ep, served_id, probe, run_dir,
                                           timeout_s, run_id)
            else:
                outcome = await run_probe_job(reg, store, conn, ep, served_id, probe, run_dir,
                                              timeout_s)
            await hub.calibration_result(run_id, {
                "probe_id": probe.id, "job_id": outcome.job_id, "status": outcome.status,
                "seconds": outcome.seconds, "reason": outcome.reason})
            results_this_run += 1
            detail = f"; {outcome.reason}" if outcome.reason else ""
            report(f"{probe.id}: {outcome.status} ({outcome.seconds:.1f}s{detail})")
            if (outcome.status == "fail" and outcome.reason == "tail_capped"
                    and probe.kind != "facts"):
                stopped = True
                report("stopping: a capped probe stops the tier")
                break
            if not keep_going and results_this_run == 3:
                # the nominal map is the timed probes only (the facts row is five jobs
                # against one nominal_s, final review M9) — the pure function's rule, built
                # where _revised_estimate built it
                nominal = {p.id: p.nominal_s for p in plan_obj.probes if p.kind != "facts"}
                state = await hub.calibration_state(run_id)
                revised = revised_estimate(state["results"], nominal, factor)
                if revised is not None and revised > 2.0 * low:
                    # low is the estimate this invocation budgeted: the whole plan on a fresh
                    # run, the remaining probes on a resume (final review M10)
                    stopped = True
                    report("stopped: actuals exceed twice the estimate"
                           " (rerun with --keep-going to continue)")
                    break
        if not stopped:
            # spec §10 "Reliable": every unreliable probe is rerun ONCE in the same invocation, a
            # fresh attempt. A rerun that comes back unreliable again holds the run incomplete and
            # is left for the next resume: never a second rerun here. A probe that was already
            # unreliable when this invocation started had its one rerun in the main loop above
            # (the re-review of the wave: it was dispatched twice), so only a probe that turned
            # unreliable in this invocation's main loop is rerun here.
            state = await hub.calibration_state(run_id)
            unreliable = unreliable_reruns(state["results"], prior)
            for probe in plan_obj.probes:
                if probe.id not in unreliable:
                    continue
                report(f"rerun {probe.id}: unreliable load, one fresh attempt")
                timeout_s = TIMEOUT_MULTIPLIER * probe.nominal_s * factor
                if probe.kind == "facts":
                    outcome = await _run_facts(reg, store, conn, ep, served_id, probe, run_dir,
                                               timeout_s, run_id)
                else:
                    outcome = await run_probe_job(reg, store, conn, ep, served_id, probe, run_dir,
                                                  timeout_s)
                await hub.calibration_result(run_id, {
                    "probe_id": probe.id, "job_id": outcome.job_id, "status": outcome.status,
                    "seconds": outcome.seconds, "reason": outcome.reason})
                detail = f"; {outcome.reason}" if outcome.reason else ""
                report(f"{probe.id}: {outcome.status} ({outcome.seconds:.1f}s{detail})")
        if stopped:
            status = "stopped"
        else:
            state = await hub.calibration_state(run_id)
            status = "complete" if run_is_complete(state["results"], plan_obj) else "incomplete"
        # the terminal writes, the pass and the row's fresh speed factor are the act's
        # (calibration_close stamps finished and actual_s from its one clock reading, as
        # today's pair came from one reading); the reply's factor feeds the report line
        closed = await hub.calibration_close(run_id, {
            "status": status, "set_version": probe_set.version,
            "labels": probe_set.labels()})
        if status == "complete":
            speed = closed["speed_factor"]
            report(f"complete: speed factor {speed:.2f}" if speed is not None
                   else "complete: speed factor unmeasured")
        report(f"run {run_id}: {status}")
    finally:
        _release_run_lock(run_dir)
    return run_id


# --- the CLI (spec §10: started from the CLI the way `localagents monitor` is) --------------------


def _recompute(conn, endpoint: str, set_path=None) -> None:
    """``--recompute``: a pass for every live row of the endpoint with the labels of the set
    named by ``--set`` (the default set when none is named), then each cell as
    ``dimension[/language]: estimate (count, thin?)``."""
    probe_set = load_set(set_path)
    labels = probe_set.labels()
    for row in scorecard.rows(conn):
        if row.endpoint_name != endpoint:
            continue
        scorecard.run_pass(conn, row.id, probes=labels)
        for cell in scorecard.cells(conn, row.id):
            dimension = cell.dimension + (f"/{cell.language}" if cell.language else "")
            estimate = "none" if cell.estimate is None else f"{cell.estimate:.2f}"
            thin = ", thin" if cell.thin else ""
            print(f"{dimension}: {estimate} ({cell.count:g}{thin})")


async def _go(reg, conn, args):
    """Start the in-process store and shim the way ``server.main`` does, then run."""
    await boot.shim.start()
    boot.store.describe_server(config=str(reg.path) if reg.path else None,
                               transport="calibrate")
    launch.keep_alive()
    return await run(reg, boot.store, conn, args.endpoint, tier=args.tier, reset=args.reset,
                     estimate_only=args.estimate, keep_going=args.keep_going,
                     set_path=args.set_path)


def main(argv=None) -> None:
    import argparse

    ap = argparse.ArgumentParser(
        prog="localagents calibrate",
        description="run a tier of the calibration set against one endpoint",
    )
    ap.add_argument("endpoint", help="the endpoint name from models.yaml")
    ap.add_argument("--tier", default="core", choices=["core", "medium", "large"])
    ap.add_argument("--reset", action="store_true", help="archive the row and start fresh")
    ap.add_argument("--estimate", action="store_true",
                    help="print the estimate and stop; writes the capacity curve and the"
                         " scorecard row (and the server bookkeeping rows) and nothing else")
    ap.add_argument("--recompute", action="store_true",
                    help="run a scorecard pass for the endpoint's rows and exit")
    ap.add_argument("--keep-going", action="store_true",
                    help="do not stop when the revised estimate exceeds twice the original")
    ap.add_argument("--set", dest="set_path", default=None, help="the manifest path")
    ap.add_argument("--config", default=None, help="path to models.yaml (or LOCALAGENTS_CONFIG)")
    a = ap.parse_args(argv)
    if a.config:
        os.environ["LOCALAGENTS_CONFIG"] = str(Path(a.config).expanduser().resolve())
    try:
        reg = Registry.load(Path(a.config).expanduser() if a.config else None)
    except Exception as e:  # a config file is operator input
        print(f"localagents calibrate: cannot read the config: {e}", file=sys.stderr)
        raise SystemExit(2)
    ep = reg.endpoints.get(a.endpoint)
    if ep is None:
        print(f"localagents calibrate: unknown endpoint {a.endpoint!r}", file=sys.stderr)
        raise SystemExit(2)
    if ep.is_router:
        print(f"localagents calibrate: endpoint {a.endpoint!r} is a router; not calibratable",
              file=sys.stderr)
        raise SystemExit(2)
    conn = db.open_db()
    try:
        if a.recompute:
            _recompute(conn, a.endpoint, a.set_path)
            return
        result = asyncio.run(_go(reg, conn, a))
        if result == "estimate":
            return
        if result in ("unknown_endpoint", "not_calibratable", "no_probes"):
            raise SystemExit(2)
        if result in ("model_unavailable", "endpoint_busy", "run_in_progress"):
            raise SystemExit(1)
        row = conn.execute("SELECT status FROM calibration_runs WHERE id = ?",
                           (result,)).fetchone()
        raise SystemExit(0 if row is not None and row["status"] == "complete" else 1)
    finally:
        conn.close()
