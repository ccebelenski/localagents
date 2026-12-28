"""Story 7.7c: the grant's builders (hub/grant.py) and the one resolver's data forms.

The builders tested directly — no store, no acts (the acts' use of them is pinned in
tests/test_hub_submit.py and tests/test_hub_turn.py). Real ``Defaults`` and ``Resolution`` stand
where the config and the admission do; the live record ``build`` reads is the four attributes it
reads (``_session``, ``_resolution``, ``levers``, ``log_dir``)."""

import json
from types import SimpleNamespace

from localagents import sampling
from localagents.harnesses import policy
from localagents.hub import grant
from localagents.registry import Defaults, Endpoint, Resolution

# a key a leaking grant would show: recognisable, and never the placeholder the session gets
SECRET = "sk-REAL-KEY-9e5f4c1a"


def _endpoint(**kw) -> Endpoint:
    kw.setdefault("env", {"EXTRA": "1"})
    return Endpoint(name="ai1", base_url="http://ai1:8080/", backend="vllm", api_key=SECRET, **kw)


def _res(**kw) -> Resolution:
    return Resolution(_endpoint(**kw.pop("endpoint_kw", {})), "served-model", 131_072, "probe")


def _job(**over) -> SimpleNamespace:
    """The live record build reads: a session resolved from the real Defaults, a resolution with
    a keyed endpoint, levers with a sampling entry, a log directory, and the facts of the
    ``job`` entry — the three of 7.8b plus the cwd, run directory, isolation, harness and
    worktree of 7.9b."""
    over.setdefault("_session", grant.session_settings(Defaults(), timeout_s=30))
    over.setdefault("_resolution", _res())
    over.setdefault("levers", {"sampling": {"temperature": 0.2}})
    over.setdefault("log_dir", "/state/jobs/j1")
    over.setdefault("id", "j1")
    over.setdefault("task", "the brief")
    over.setdefault("log_events", False)
    over.setdefault("cwd", "/work")
    over.setdefault("run_cwd", "/work")
    over.setdefault("isolation", "none")
    over.setdefault("harness", "claude-code")
    over.setdefault("worktree", None)
    return SimpleNamespace(**over)


# --- the one resolver's data forms --------------------------------------------------------------


def test_to_data_from_data_round_trips_a_policy_with_every_field_set():
    pol = policy.Policy(
        permission_mode="plan", allowed_tools=("Read", "Bash"), disallowed_tools=("Agent", "Task"),
        max_turns=9, config_append="the config's append", caller_append="the call's",
        setting_sources=("user", "project", "local"), background=False, thinking=True,
        effort="high", mcp_servers={"tools": {"type": "stdio", "command": "x"}},
        strict_mcp_config=True)
    data = policy.to_data(pol)
    assert json.loads(json.dumps(data)) == data  # plain data: the grant's shape
    assert policy.from_data(data) == pol
    # copies, both ways: the data's dicts are not the Policy's and the Policy's are not the data's
    data["mcp_servers"]["late"] = {}
    assert pol.mcp_servers == {"tools": {"type": "stdio", "command": "x"}}


def test_to_data_from_data_round_trips_a_policy_with_every_caller_value_none():
    pol = policy.resolve(Defaults(), background=True)
    assert (pol.thinking, pol.effort, pol.strict_mcp_config) == (None, None, None)
    assert pol.config_append == "" and pol.caller_append == "" and pol.mcp_servers == {}
    assert policy.from_data(policy.to_data(pol)) == pol


# --- session_settings: the part known at submit --------------------------------------------------


def test_session_settings_resolves_each_value_as_the_old_code_did():
    d = Defaults()
    plain = grant.session_settings(d)
    assert plain["policy"]["permission_mode"] == d.permission_mode
    assert plain["policy"]["allowed_tools"] == list(d.allowed_tools)
    assert plain["policy"]["disallowed_tools"] == list(d.disallowed_tools)
    assert plain["policy"]["max_turns"] == d.max_turns
    assert plain["policy"]["config_append"] == d.system_prompt_append
    assert plain["policy"]["setting_sources"] == list(d.setting_sources)
    assert plain["policy"]["background"] is d.background_tasks  # None: the config's
    assert plain["timeout_s"] == d.timeout_s
    assert plain["bash_timeout_s"] == d.bash_timeout_s
    assert plain["bash_max_timeout_s"] == d.bash_max_timeout_s
    assert plain["probe_timeout_s"] == d.probe_timeout_s  # 7.9b: kept for the record, off the grant
    assert plain["resume_session"] is None

    caller = grant.session_settings(
        d, background_tasks=False, timeout_s=90, resume_session="sess-1", permission_mode="plan",
        max_turns=7, allowed_tools=["Read"], system_prompt_append="mine",
        mcp_servers={"tools": {"type": "stdio", "command": "x"}}, thinking=True, effort="low",
        strict_mcp_config=False, setting_sources=[])
    assert caller["policy"]["permission_mode"] == "plan" and caller["policy"]["max_turns"] == 7
    assert caller["policy"]["allowed_tools"] == ["Read"] and caller["policy"]["caller_append"] == "mine"
    assert caller["policy"]["background"] is False  # the call's own, not the config's (True)
    assert caller["policy"]["thinking"] is True and caller["policy"]["effort"] == "low"
    assert caller["policy"]["strict_mcp_config"] is False
    assert caller["policy"]["mcp_servers"] == {"tools": {"type": "stdio", "command": "x"}}
    assert caller["timeout_s"] == 90 and caller["resume_session"] == "sess-1"
    assert caller["policy"]["setting_sources"] == []  # an empty list is the caller's own


def test_session_settings_an_empty_allowed_tools_is_the_configs_and_empty_sources_are_not():
    d = Defaults(allowed_tools=["Glob"], setting_sources=["project", "local"])
    assert grant.session_settings(d, allowed_tools=[])["policy"]["allowed_tools"] == ["Glob"]
    assert grant.session_settings(d, setting_sources=[])["policy"]["setting_sources"] == []


# --- build: plus the facts of the admission -----------------------------------------------------


def test_build_carries_the_resolution_facts_and_passes_json_dumps():
    g = grant.build(_job(), "http://127.0.0.1:9/job/j1")
    assert g["relay_url"] == "http://127.0.0.1:9/job/j1"
    assert g["endpoint"] == "ai1"
    assert g["endpoint_url"] == "http://ai1:8080"  # the url property, trailing slash gone
    assert g["env"] == {"EXTRA": "1"}
    assert g["served_model"] == "served-model"
    assert g["context"] == 131_072 and g["context_source"] == "probe"
    assert g["log_dir"] == "/state/jobs/j1"
    assert g["sampling_label"] == sampling.describe({"temperature": 0.2})
    assert g["job"] == {"id": "j1", "task": "the brief", "log_events": False,  # 7.8b
                        "cwd": "/work", "run_cwd": "/work", "isolation": "none",  # 7.9b
                        "harness": "claude-code", "worktree": None}
    assert g["timeout_s"] == 30  # the session's part rode along
    assert "probe_timeout_s" not in g  # 7.9b: the metrics probes are the hub's (hub/run.py)
    assert g["policy"]["permission_mode"] == Defaults().permission_mode
    assert json.loads(json.dumps(g)) == g  # JSON types only, end to end


def test_build_the_job_entry_carries_a_copy_of_the_worktree():
    """The resume's earlier tree rides the grant as plain data, deep-copied: a session or
    runner mutating the grant touches no live record (7.9b)."""
    wt = {"repo": "/repo", "root": "/wt", "path": "/wt/sub", "branch": "local-agent/j1",
          "base": "abc", "files": ["a.py"]}
    job = _job(worktree=wt)
    g = grant.build(job, "http://r/job/j1")
    assert g["job"]["worktree"] == wt
    assert g["job"]["worktree"] is not wt
    g["job"]["worktree"]["files"].append("b.py")
    assert job.worktree["files"] == ["a.py"]


def test_build_the_sampling_label_is_there_only_when_the_levers_carry_one():
    assert grant.build(_job(), "http://r/job/j1")["sampling_label"] is not None
    for levers in (None, {}, {"effort": "high"}):
        assert grant.build(_job(levers=levers), "http://r/job/j1")["sampling_label"] is None


def test_build_never_carries_the_endpoint_key():
    g = grant.build(_job(), "http://r/job/j1")
    assert SECRET not in json.dumps(g)


def test_build_returns_copies():
    job = _job()
    g = grant.build(job, "http://r/job/j1")
    g["policy"]["allowed_tools"].append("Sudo")
    g["policy"]["mcp_servers"]["late"] = {}
    g["env"]["EXTRA"] = "changed"
    g["timeout_s"] = 1
    assert "Sudo" not in job._session["policy"]["allowed_tools"]
    assert job._session["policy"]["mcp_servers"] == {}
    assert job._session["timeout_s"] == 30
    assert job._resolution.endpoint.env == {"EXTRA": "1"}  # the endpoint's own map is untouched
