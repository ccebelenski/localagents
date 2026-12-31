"""Epic 6.1: the server's client-facing text, one version per client over a shared core.

Claude Code's text must be exactly what the server said before 6.1 (the snapshot fixture);
OpenCode's carries none of Claude Code's settings or mechanics; only the sentences that differ
are the clients' own. The client is read from the ``initialize`` request's ``clientInfo.name``
(captured fixtures) unless ``--client`` declares it.
"""

import copy
import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.runner import ServerRunner

from localagents import clients, server
from localagents.clients import claude_code, opencode

FIX = Path(__file__).resolve().parent / "fixtures" / "clients"
BEFORE = json.loads((FIX / "claude-code-before-6.1.json").read_text())
CLIENT_INFO = json.loads((FIX / "initialize-client-info.json").read_text())
SLOTS = ("NAME", "WAIT", "WAIT_MORE", "REVIEWER", "WAIT_S")


@pytest.fixture
def restore_default():
    yield
    clients.apply(server.mcp, clients.DEFAULT)


def _runner() -> SimpleNamespace:
    """What ServerRunner._handle_initialize reads off its runner: the options fixed before the
    handshake and the version negotiation (a static method, reached through self)."""
    return SimpleNamespace(init_options=server.mcp._lowlevel_server.create_initialization_options(), server=None,
                           _negotiate_initialize=ServerRunner._negotiate_initialize)


def _tool_text() -> dict[str, str]:
    return {t.name: t.description for t in server.mcp._tool_manager.list_tools()}


# what a later story changed in the shared text, on purpose: (story, the old text, the new).
# 6.7: the job sentences harness-neutral and `harness` described. (6.7 also tightened `model` and
# `endpoint` to fit Claude Code's 2048-character cap; out of the description, in the input
# schema, there is no cap, and those two read as they did before 6.7: no entry.)
CHANGED_SINCE: list[tuple[str, str, str]] = [
    ('6.7', 'job is a headless Claude Code session (same tools, CLAUDE.md, working tree) on a local model.\n',
     'job is a headless agent session (Claude Code, or OpenCode with harness=) on a local model.\n'),
    ('6.7', '    A headless Claude Code session (same tools, project CLAUDE.md, working tree): brief it\n    like a junior engineer (what, where, how to verify).\n',
     '    A headless agent session in the working tree (project CLAUDE.md): brief it like a\n    junior engineer (what, where, how to verify).\n'),
    ('6.7', "      background_tasks: false: foreground only, the job ends at its result; true (config\n        default) allows background commands; a resume keeps its job's.\n",
     "      background_tasks: false: foreground only, the job ends at its result; true (config\n        default) allows background commands; a resume keeps its job's.\n      harness: claude-code (config default) | opencode; a resume keeps its job's.\n"),
    # the 6.6+6.7 review: cancel_job's description named Claude Code's session
    ("6.7", "Cancel a running job (kills the headless Claude session).", "Cancel a running job (ends its agent session)."),
    # `sampling`: list_models names the sampler defaults it shows
    ("sampling", "    with `pool_sessions` (`cap`, `used`) when it is in one.\n",
     "    with `pool_sessions` (`cap`, `used`) when it is in one, and `sampling` (served id: the\n    sampler defaults a job there gets, set_sampling) when any apply.\n"),
    # `backend_sampling`: list_models names the server's own defaults beside ours
    ("basalt", "sampler defaults a job there gets, set_sampling) when any apply.\n",
     "sampler defaults a job there gets, set_sampling) when any apply; `backend_sampling` is the\n    server's own, used for any key `sampling` leaves out (llama.cpp, strata, basalt and maya report them).\n"),
    # `backend: basalt` and `backend: maya`: register_endpoint names the kinds
    ("basalt", "    `backend` is one of llama.cpp | vllm | strata | ollama | other; it selects how the context\n    window and occupancy are probed (strata is llama.cpp-compatible but advertises nothing).\n",
     "    `backend` is one of llama.cpp | vllm | strata | basalt | maya | ollama | other; it selects\n    how the context window and occupancy are probed (strata, basalt and maya are\n    llama.cpp-compatible but advertise nothing).\n"),
    # `backend: detect`: list_models names what it shows for such an entry, register_endpoint the kind
    ("detect", "    server's own, used for any key `sampling` leaves out (llama.cpp, strata, basalt and maya report them).\n",
     "    server's own, used for any key `sampling` leaves out (llama.cpp, strata, basalt and maya report them).\n"
     "    An entry declared `backend: detect` shows the kind its server named in `backend`, with\n"
     "    `detected` (`backend`, and `by`: where the name was read, null when the server named\n"
     "    nothing and is read as `other`); while it is down `backend` is `detect`.\n"),
    ("detect", "    llama.cpp-compatible but advertise nothing).\n",
     "    llama.cpp-compatible but advertise nothing). `detect` reads the kind from the server's own\n"
     "    name on every probe, for an address whose server is swapped by hand.\n"),
    # R1: list_models names the recent record its real endpoints carry
    ("R1", "    nothing and is read as `other`); while it is down `backend` is `detect`.\n",
     "    nothing and is read as `other`); while it is down `backend` is `detect`.\n"
     "    Every real endpoint that is up also carries `record`, each served id's finished-job record over\n"
     "    30 days with `jobs`, `succeeded`, `timeout`, `failed`, `lost`, `cancelled`, `dropped`,\n"
     "    `empty`, `compacted`, `median_minutes`, `last_days`, `accepted` and `rejected` (zero counts\n"
     "    and a missing median are omitted, and a served id with no jobs reads `jobs`: 0).\n"),
    # R2: list_models documents brief=True, and the instructions and model argument name the look rule
    ("R2", "    `facts_error` names a database failure that left the queue facts out.\n",
     "    `facts_error` names a database failure that left the queue facts out.\n"
     "    `brief=True` returns the short form (`models`, `down`, `valid_s`, and `facts_error` when set)\n"
     "    with one entry per served id and its window, free slots, queue count and recent record.\n"
     "    Repeat this short form shortly before `run_agent`: it is the cheap look that lets it name a model.\n"),
    ("R2", "  1. `list_models`: live endpoints and what they serve. Nothing is vetted; you judge suitability.\n",
     "  1. `list_models` first: live endpoints and what they serve; `list_models(brief=True)` is the\n"
     "     short form, cheap to repeat. Nothing is vetted; you judge suitability.\n"),
    ("R2", "     `model_unavailable`: tell the user what is up, ask them to start a model, retry when told.\n",
     "     `run_agent` refuses a named model that was not in a listing from the last 15 minutes with\n"
     "     `look_first`: repeat `list_models(brief=True)` and choose from what it shows.\n"
     "     `model_unavailable`: tell the user what is up, ask them to start a model, retry when told.\n"),
    ("R2", "      model: Served id, glob or fuzzy name (list_models), or a router entry's name to route\n"
     "        (the record names the real endpoint and model, plus `routed_by`).\n",
     "      model: Served id, glob or fuzzy name from a `list_models` listing of the last 15 minutes\n"
     "        (use `list_models(brief=True)` to repeat it cheaply), or a router entry's name to route\n"
     "        (the record names the real endpoint and model, plus `routed_by`). A named model outside\n"
     "        that listing is refused with `look_first`.\n"),
    # R3: step 4 names the verdict the review ends with
    ("R3", "  4. Review the work (`diff_files`: a worktree job's changes, null without one; `files_touched`\n"
     "     misses shell writes): local models are less reliable than Claude; treat output as a draft.\n",
     "  4. Review the work (`diff_files`: a worktree job's changes, null without one; `files_touched`\n"
     "     misses shell writes): local models are less reliable than Claude; treat output as a draft.\n"
     "     After reviewing a job, record `verdict(job_id, accepted)`.\n"),
    # the calibration indicator: list_models names the state each served model stands in
    ("calibration", "    and a missing median are omitted, and a served id with no jobs reads `jobs`: 0).\n",
     "    and a missing median are omitted, and a served id with no jobs reads `jobs`: 0).\n"
     "    Beside it, `calibration` gives each served id's `state` (`none`, `calibrated`,\n"
     "    `needs_recalibration` or `calibrating`) and `at`, when its last completed core run finished.\n"),
    ("calibration", "    with one entry per served id and its window, free slots, queue count and recent record.\n",
     "    with one entry per served id and its window, free slots, queue count, recent record and\n"
     "    calibration.\n"),
]
# tools added since the snapshot, with the story that added each: their text is their own
ADDED_SINCE = {"set_sampling": "sampling", "verdict": "R3"}
# run_agent arguments added since the snapshot, with the story that added each
ARGS_ADDED_SINCE = {"effort": "effort", "sampling": "sampling"}
ARGS_MARK = "\n    Args:\n"


def _before_plus_changes(text: str) -> str:
    for _story, old, new in CHANGED_SINCE:
        if old in text:
            assert text.count(old) == 1, old
            text = text.replace(old, new)
    return text


def _snapshot_args(block: str) -> dict[str, str]:
    """The snapshot's `Args:` block as {argument: its text, whitespace collapsed}. Two arguments
    may share a line (`permission_mode: ... max_turns: Turn cap.`); a name in backticks
    (`` `model`: whatever it serves``) is a mention, not an entry."""
    import re

    flat = " ".join(block.split())
    names = "|".join(sorted(clients.RUN_AGENT_ARGS, key=len, reverse=True))
    parts = re.split(rf"(?:^| )(?<![`\w])({names}): ", flat)
    assert parts[0] == "", parts[0]
    return dict(zip(parts[1::2], (p.strip() for p in parts[2::2])))


def test_claude_code_text_is_exactly_the_text_before_6_1(restore_default):
    """Byte for byte the text before 6.1, changed only as CHANGED_SINCE lists (each change
    applies to exactly one of the two texts, once), except that run_agent's `Args:` block left the
    description for the arguments' own descriptions in the input schema: each reads as its
    snapshot entry did, whitespace aside."""
    clients.apply(server.mcp, "claude-code")
    assert server.mcp.instructions == _before_plus_changes(BEFORE["instructions"])
    # cleandoc both sides: Python 3.13 strips a docstring's common indentation at compile time
    # (the snapshot was taken on 3.12), so the same tool reads indented on one, flush on the other
    expected = {name: _before_plus_changes(text) for name, text in BEFORE["tools"].items()}
    head, args_block = expected["run_agent"].split(ARGS_MARK)
    expected = {name: inspect.cleandoc(text) for name, text in {**expected, "run_agent": head}.items()}
    now = _tool_text()
    assert set(now) == set(expected) | set(ADDED_SINCE)
    assert {name: inspect.cleandoc(now[name]) for name in expected} == expected

    schema = server.mcp._tool_manager.get_tool("run_agent").parameters["properties"]
    described = {name: " ".join(p["description"].split()) for name, p in schema.items()}
    before = _snapshot_args(args_block)
    assert set(described) == set(before) | set(ARGS_ADDED_SINCE)
    assert {name: described[name] for name in before} == before
    # each change's old text occurs exactly once in the text as the changes before it left it
    text = BEFORE["instructions"] + "".join(BEFORE["tools"].values())
    for _story, old, new in CHANGED_SINCE:
        assert text.count(old) == 1, old
        text = text.replace(old, new)


def test_both_clients_texts_fit_claude_codes_cap(restore_default):
    for c in ("claude-code", "opencode"):
        assert len(clients.instructions(c)) <= clients.DESCRIPTION_CAP, c
        assert len(clients.run_agent_description(c)) <= clients.DESCRIPTION_CAP, c
    # and the module's import-time default is the same text
    assert server.INSTRUCTIONS == _before_plus_changes(BEFORE["instructions"])


def test_every_run_agent_argument_is_described_and_a_missing_one_fails_loud(restore_default, monkeypatch):
    for c in clients.CLIENTS:
        clients.apply(server.mcp, c)
        schema = server.mcp._tool_manager.get_tool("run_agent").parameters["properties"]
        assert all(p.get("description") for p in schema.values()), c
    monkeypatch.delitem(clients.RUN_AGENT_ARGS, "effort")
    try:
        with pytest.raises(KeyError, match="effort"):
            clients.apply(server.mcp, clients.DEFAULT)
    finally:
        monkeypatch.undo()  # before restore_default re-applies: the autouse fixture's monkeypatch outlives it


def test_opencode_text_carries_nothing_of_claude_codes_mechanics(restore_default):
    text = (clients.instructions("opencode") + clients.run_agent_description("opencode")
            + "".join(clients.run_agent_args("opencode").values()))
    for claude_only in ("CLAUDE_CODE_", "CLAUDE_AUTO_BACKGROUND", "task notification", "task id",
                        "auto-background", "than Claude", "Claude Code backgrounds"):
        assert claude_only not in text, claude_only
    assert "`local-agent` subagent" in clients.instructions("opencode")
    assert "OpenCode" in clients.run_agent_args("opencode")["wait_s"]


def _schemas() -> dict[str, dict]:
    return {t.name: t.parameters for t in server.mcp._tool_manager.list_tools()}


def test_only_run_agents_arguments_and_the_instructions_differ_between_clients(restore_default):
    clients.apply(server.mcp, "claude-code")
    claude, claude_schemas = _tool_text(), copy.deepcopy(_schemas())
    clients.apply(server.mcp, "opencode")
    oc, oc_schemas = _tool_text(), _schemas()
    assert server.mcp.instructions == clients.instructions("opencode")
    assert {n for n in claude if claude[n] != oc[n]} == set()
    assert {n for n in claude_schemas if claude_schemas[n] != oc_schemas[n]} == {"run_agent"}
    differ = {a for a, p in claude_schemas["run_agent"]["properties"].items()
              if p != oc_schemas["run_agent"]["properties"][a]}
    assert differ == {"task", "wait_s"}


def test_every_client_module_fills_every_slot():
    assert set(clients.CLIENTS) == {"claude-code", "opencode"}
    for name, mod in clients.CLIENTS.items():
        assert mod.NAME == name
        for slot in SLOTS:
            assert isinstance(getattr(mod, slot), str), (name, slot)
    # the templates name exactly the slots the modules fill
    assert set(clients.INSTRUCTIONS.count("{" + s + "}") for s in ("wait", "wait_more", "reviewer")) == {1}
    joined = "".join(clients.RUN_AGENT_ARGS.values())
    assert set(joined.count("{" + s + "}") for s in ("infer", "wait_s")) == {1}
    assert "{" not in clients.RUN_AGENT


def test_the_client_name_comes_from_the_captured_client_info():
    assert clients.from_client_info({"clientInfo": CLIENT_INFO["claude-code"]["clientInfo"]}) == "claude-code"
    assert clients.from_client_info({"clientInfo": CLIENT_INFO["opencode"]["clientInfo"]}) == "opencode"
    assert clients.from_client_info({"clientInfo": {"name": "some-other-client"}}) is None
    assert clients.from_client_info({}) is None
    assert clients.from_client_info(None) is None


def test_the_sdk_method_the_handshake_hook_wraps_is_there():
    """An SDK upgrade that renames or reshapes it must fail here, not silently serve the
    default text to every client."""
    import inspect

    assert list(inspect.signature(ServerRunner._handle_initialize).parameters) == ["self", "params"]


@pytest.mark.parametrize("who", ["claude-code", "opencode"])
def test_the_handshake_answers_each_client_with_its_own_text(who, monkeypatch, restore_default):
    monkeypatch.setattr(ServerRunner, "_handle_initialize", ServerRunner._handle_initialize)  # restored after
    seen = []
    clients.adapt_at_handshake(server.mcp, lambda client, info: seen.append((client, info)))
    runner = _runner()
    params = {"protocolVersion": CLIENT_INFO[who]["protocolVersion"], "capabilities": {},
              "clientInfo": CLIENT_INFO[who]["clientInfo"]}
    result = ServerRunner._handle_initialize(runner, params)
    assert result.instructions == clients.instructions(who)
    assert _tool_text()["run_agent"] == clients.run_agent_description(who)
    assert _schemas()["run_agent"]["properties"]["wait_s"]["description"] == clients.run_agent_args(who)["wait_s"]
    assert seen == [(who, CLIENT_INFO[who]["clientInfo"])]


def test_an_unknown_client_gets_the_default_text(monkeypatch, restore_default):
    monkeypatch.setattr(ServerRunner, "_handle_initialize", ServerRunner._handle_initialize)
    clients.apply(server.mcp, "opencode")  # whatever was there before
    clients.adapt_at_handshake(server.mcp, lambda client, info: None)
    runner = _runner()
    result = ServerRunner._handle_initialize(runner, {"protocolVersion": "2025-11-25", "capabilities": {},
                                                      "clientInfo": {"name": "unknown", "version": "1"}})
    assert result.instructions == _before_plus_changes(BEFORE["instructions"])
    assert inspect.cleandoc(_tool_text()["run_agent"]) == inspect.cleandoc(
        _before_plus_changes(BEFORE["tools"]["run_agent"]).split(ARGS_MARK)[0])
    assert _schemas()["run_agent"]["properties"]["wait_s"]["description"] == \
        clients.run_agent_args(clients.DEFAULT)["wait_s"]


def test_client_modules_are_not_shared_text():
    """The two versions really differ where they are the clients' own."""
    for slot in ("WAIT", "REVIEWER", "WAIT_S"):
        assert getattr(claude_code, slot) != getattr(opencode, slot), slot
