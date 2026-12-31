"""`localagents list` (docs/superpowers/specs/2026-12-30-cli-list-design.md): the terminal
rendering of ``hub.fleet.fleet_view``. The renderer runs over hand-built views in the view's own
shape; the command's exit statuses run through ``main`` with the view stood in for."""


import asyncio
import json
import sys
import unicodedata

import pytest

import localagents
from localagents import db, fleet_list, jobs, server
from localagents.hub import boot, calibration_state, fleet
from localagents.registry import Registry
from localagents.router import dispatch

from monitor_fixtures import LLAMACPP, serve


def _up(models, *, sessions=(2, 0, 0), queued=0, backend="llama.cpp"):
    """An up endpoint as ``fleet_view`` builds it; ``sessions=None`` is one without store facts."""
    e = {"base_url": "http://box:8080", "backend": backend, "host": "box", "notes": "", "up": True,
         "models": list(models), "context": {m: w for m, w in models.items() if w}}
    if sessions is not None:
        capacity, ours, foreign = sessions
        e["sessions"] = {"capacity": capacity, "ours": ours, "foreign": foreign}
        e["queue"] = {"count": queued, "head_priority": None}
    return e


def _down(error, backend="llama.cpp"):
    # a down endpoint carries sessions too: the capacity model admits nothing there
    return {"base_url": "http://box:8080", "backend": backend, "host": "box", "notes": "", "up": False,
            "models": [], "error": error, "sessions": {"capacity": 0, "ours": 0, "foreign": 0},
            "queue": {"count": 0, "head_priority": None}}


def _router(context_range, **kw):
    return {"base_url": "", "backend": "router", "host": "local", "notes": "", "up": True,
            "models": ["auto"], "router": True, "context": {}, "context_range": context_range, **kw}


def _view(endpoints, **kw):
    return {"config": "/etc/la/models.yaml", "default_model": None, "endpoints": endpoints, **kw}


def _rows(view):
    """The table's rows as cells, header and footer apart (columns are two spaces or more apart)."""
    import re
    lines = fleet_list.render(view).splitlines()
    return [re.split(r"  +", line) for line in lines[1:-2]]


# ---------------------------------------------------------------- the table


def test_the_whole_table_as_printed():
    view = _view({
        "box-a": _up({"coder-32b": 131_072}, sessions=(2, 1, 0)),
        "box-b": _up({"flash": 262_144}, sessions=(4, 0, 0), backend="vllm"),
        "box-c": _down("box-c reachable, port 8080 no response"),
        "auto": _router([131_072, 262_144]),
    })
    assert fleet_list.render(view).splitlines() == [
        "ENDPOINT  BACKEND    STATE  MODEL      CONTEXT    SLOTS     QUEUE  JOBS",
        "box-a     llama.cpp  up     coder-32b  131k       1/2 free  0      1 running",
        "box-b     vllm       up     flash      262k       4/4 free  0      -",
        "box-c     llama.cpp  down   (box-c reachable, port 8080 no response)",
        "auto      router     up     auto       131k-262k",
        "",
        "3 of 4 up · config /etc/la/models.yaml",
    ]


def test_an_up_endpoint_has_one_row_per_served_model():
    view = _view({"box-a": _up({"m1": 131_072, "m2": None}, sessions=(3, 1, 1), queued=2)})
    assert _rows(view) == [
        ["box-a", "llama.cpp", "up", "m1", "131k", "1/3 free", "2", "1 running, 1 foreign"],
        ["box-a", "llama.cpp", "up", "m2", "-", "1/3 free", "2", "1 running, 1 foreign"],
    ]


def test_foreign_work_alone_and_an_overfull_endpoint():
    view = _view({"box-a": _up({"m1": 512}, sessions=(1, 0, 2))})
    assert _rows(view) == [["box-a", "llama.cpp", "up", "m1", "512", "0/1 free", "0", "2 foreign"]]


def test_an_up_endpoint_serving_nothing_keeps_its_row():
    """The footer counts it as up, so the table has to show it."""
    view = _view({"box-a": _up({}, sessions=(1, 0, 0))})
    assert _rows(view) == [["box-a", "llama.cpp", "up", "-", "-", "1/1 free", "0", "-"]]


def test_a_down_reason_stays_on_its_row_and_widens_nothing():
    """httpx's status errors are two lines and longer than any served id."""
    reason = "HTTPStatusError: Client error '404 Not Found' for url 'http://box-b:8080/v1/models'"
    view = _view({"box-a": _up({"m1": 131_072}),
                  "box-b": _down(reason + "\nFor more information check: https://example.test/404")})
    lines = fleet_list.render(view).splitlines()
    assert lines[1] == "box-a     llama.cpp  up     m1     131k     2/2 free  0      -"
    assert lines[2] == f"box-b     llama.cpp  down   ({reason})"
    assert lines[4].startswith("1 of 2 up")


def test_a_router_row_without_a_range_and_a_router_that_is_down():
    assert _rows(_view({"auto": _router([])})) == [["auto", "router", "up", "auto", "-"]]
    assert _rows(_view({"auto": _router([131_072, 131_072])})) == [["auto", "router", "up", "auto", "131k"]]
    gone = _router([], up=False, models=[], error="health 503")
    assert _rows(_view({"auto": gone})) == [["auto", "router", "down", "(health 503)"]]


def test_without_session_facts_the_stores_columns_are_dashes():
    view = _view({"box-a": _up({"m1": 131_072}, sessions=None)},
                 facts_error="OperationalError: database is locked")
    assert _rows(view) == [["box-a", "llama.cpp", "up", "m1", "131k", "-", "-", "-"]]


def _calibrated(**states):
    """A view of one endpoint whose models stand in the given calibration states."""
    e = _up({m: 131_072 for m in states})
    e["calibration"] = {m: {"state": s, "at": None if s == "none" else 1.0} for m, s in states.items()}
    return {"box-a": e}


FOUR = {"m1": "none", "m2": "calibrated", "m3": "needs_recalibration", "m4": "calibrating"}


def test_the_state_word_carries_the_models_calibration_glyph():
    rows = [line.split("  ") for line in fleet_list.render(_view(_calibrated(**FOUR))).splitlines()[1:5]]
    cells = [[c.strip() for c in r if c.strip()] for r in rows]
    assert [(c[2], c[3]) for c in cells] == [("up ●", "m1"), ("up ◉", "m2"), ("up ◎", "m3"), ("up ◌", "m4")]
    assert set(fleet_list.GLYPHS) == set(calibration_state.STATES)


def test_without_the_calibration_fact_the_state_word_stands_alone():
    e = _up({"m1": 131_072, "m2": 131_072})
    assert [r[2] for r in _rows(_view({"box-a": e}))] == ["up", "up"]
    e["calibration"] = {"m2": {"state": "calibrated", "at": 1.0}}  # known for one model only
    assert [r[2:4] for r in _rows(_view({"box-a": e}))] == [["up", "m1"], ["up ◉", "m2"]]
    assert _rows(_view({"box-a": {**_up({}), "calibration": {}}}))[0][2] == "up"  # serving nothing


@pytest.mark.parametrize("value", [{}, {"state": "bogus"}, {"state": None}, None, "calibrated", 7, ["calibrated"]])
def test_a_calibration_value_that_is_not_one_of_the_four_states_is_no_fact(value):
    """Review of the build (probe 3): a state outside the four raised KeyError and a string
    TypeError, taking the whole table down. Anything but a mapping with a known state prints the
    bare word."""
    e = _up({"m1": 131_072, "m2": 131_072})
    e["calibration"] = {"m1": value, "m2": {"state": "calibrated", "at": 1.0}}
    assert [r[2] for r in _rows(_view({"box-a": e}))] == ["up", "up ◉"]


def test_the_glyph_widens_no_other_column_and_rows_stay_aligned():
    with_glyphs = _calibrated(**FOUR)
    without = {"box-a": {k: v for k, v in with_glyphs["box-a"].items() if k != "calibration"}}
    lines = fleet_list.render(_view(with_glyphs)).splitlines()
    plain = fleet_list.render(_view(without)).splitlines()
    assert lines[0] == plain[0]  # the header, so every column's width, is what it was
    at = lines[0].index("MODEL")
    for line, bare, model in zip(lines[1:5], plain[1:5], FOUR):
        assert line.index(model) == at and len(line) == len(bare)
        # one terminal cell each: not wide, not a combining mark, not an emoji by default
        glyph = line[lines[0].index("STATE") + 3]
        assert glyph in fleet_list.GLYPHS.values() and unicodedata.east_asian_width(glyph) in "NA"
        assert not unicodedata.combining(glyph)


def test_a_down_row_and_a_router_row_carry_no_glyph():
    states = {"m1": {"state": "calibrated", "at": 1.0}, "auto": {"state": "calibrated", "at": 1.0}}
    view = _view({"box-b": {**_down("gone"), "calibration": states},
                  "auto": {**_router([131_072]), "calibration": states}})
    assert [r[2] for r in _rows(view)] == ["down", "up"]


def test_json_carries_calibration_per_model(monkeypatch, capsys):
    view = _view(_calibrated(**FOUR))
    assert _main(monkeypatch, view, "--json") == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == fleet.brief(view)
    assert [(m["model"], m["calibration"]["state"]) for m in printed["models"]] == list(FOUR.items())


def test_help_names_the_glyphs(capsys):
    with pytest.raises(SystemExit):
        fleet_list.main(["--help"])
    said = " ".join(capsys.readouterr().out.split())
    for glyph in fleet_list.GLYPHS.values():
        assert glyph in said


def test_no_endpoints_is_one_sentence_with_the_config(tmp_path, monkeypatch):
    cfg = tmp_path / "models.yaml"
    cfg.unlink()  # the suite's fixture made one
    assert fleet_list.render({**_view({}), "config": str(cfg)}) == f"No endpoints configured (looked in {cfg})."
    # the default lookup found no file: every place it looked is named, home as ~
    monkeypatch.setenv("HOME", str(tmp_path))
    other = tmp_path / ".config" / "localagents" / "models.yaml"
    monkeypatch.setattr(fleet_list, "DEFAULT_CONFIG_LOCATIONS", (cfg, other))
    said = fleet_list.render({**_view({}), "config": str(cfg)})
    assert said == "No endpoints configured (looked in ~/models.yaml, ~/.config/localagents/models.yaml)."
    cfg.write_text("")  # found and empty: that file is the one that was read
    assert fleet_list.render({**_view({}), "config": str(cfg)}) == "No endpoints configured (looked in ~/models.yaml)."


# ---------------------------------------------------------------- the command


def _main(monkeypatch, view, *argv):
    async def fleet_view(store, reg):
        return view

    monkeypatch.setattr(fleet, "fleet_view", fleet_view)
    with pytest.raises(SystemExit) as e:
        fleet_list.main(list(argv))
    return e.value.code


@pytest.mark.parametrize("endpoints,status", [
    ({"box-a": _up({"m1": 131_072}), "box-b": _down("gone")}, 0),
    # review of the build: a router that answers with every server behind it down has nothing
    # to run a job on (--json lists no model), so it is not a 0; the footer still says 1 of 2 up
    ({"auto": _router([]), "box-b": _down("gone")}, 1),
    ({"auto": _router([131_072, 131_072]), "box-a": _up({"m1": 131_072})}, 0),
    ({"box-b": _down("gone")}, 1),
    ({}, 1),
], ids=["one-up", "router-alone-up", "router-and-one-up", "none-up", "none-configured"])
def test_the_exit_status_is_whether_anything_is_up(monkeypatch, capsys, endpoints, status):
    view = _view(endpoints)
    assert _main(monkeypatch, view) == status
    out = capsys.readouterr()
    assert out.out == fleet_list.render(view) + "\n" and out.err == ""


@pytest.mark.parametrize("text", ["endpoints: [unclosed\n", "endpoints: [a, b]\n"])
def test_a_config_that_cannot_be_read_exits_2_with_one_line(tmp_path, capsys, text):
    cfg = tmp_path / "broken.yaml"
    cfg.write_text(text)
    with pytest.raises(SystemExit) as e:
        fleet_list.main(["--config", str(cfg)])
    out = capsys.readouterr()
    assert e.value.code == 2 and out.out == ""
    assert out.err.startswith(f"localagents list: cannot read the config {cfg}: ") and out.err.count("\n") == 1


def test_a_config_path_that_names_no_file_exits_2(tmp_path, capsys):
    """Review of the build: a mistyped --config read as an empty fleet and exit 1 (Registry.load
    reads a missing file as empty). A typed path that is not there is a mistake."""
    missing = tmp_path / "modles.yaml"
    for path in (missing, tmp_path):  # no such file; a directory
        with pytest.raises(SystemExit) as e:
            fleet_list.main(["--config", str(path)])
        out = capsys.readouterr()
        assert e.value.code == 2 and out.out == ""
        assert out.err == f"localagents list: no config file at {path}\n"


def test_the_default_lookup_finding_nothing_is_still_an_empty_fleet(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("LOCALAGENTS_CONFIG", str(tmp_path / "nothing-here.yaml"))
    with pytest.raises(SystemExit) as e:
        fleet_list.main([])
    out = capsys.readouterr()
    assert e.value.code == 1 and out.out.startswith("No endpoints configured")


@pytest.mark.parametrize("tokens,text", [(999, "999"), (1000, "1k"), (1499, "1k"), (1500, "2k"),
                                         (2500, "3k"), (131_072, "131k"), (262_144, "262k"),
                                         (786_432, "786k"), (999_499, "999k"), (999_500, "1.0M"),
                                         (1_000_000, "1.0M"), (1_048_576, "1.0M"), (1_050_000, "1.1M"),
                                         (2_097_152, "2.1M"), (10_000_000, "10.0M")])
def test_a_window_rounds_halves_up(tokens, text):
    """Review of the build: round() goes to even, so 2500 printed 2k beside 1500's 2k. From a
    million up the figure is in millions (the operator's listing printed 1049k, 2026-12-30)."""
    assert fleet_list._window(tokens) == text


def test_the_table_reaches_a_pipe_before_the_stderr_line(tmp_path):
    """Review of the build: piped, stdout is block-buffered, so the line that qualifies the table
    was logged above it. One pipe for both streams, the state dir under a regular file so the job
    facts cannot be read."""
    import os
    import subprocess
    from pathlib import Path

    blocker = tmp_path / "file"
    blocker.write_text("")
    cfg = tmp_path / "models.yaml"
    cfg.write_text("endpoints:\n  box-b:\n    base_url: http://127.0.0.1:1\n    backend: llama.cpp\n")
    env = {k: v for k, v in os.environ.items() if k != "LOCALAGENTS_DB"}
    env.update(XDG_STATE_HOME=str(blocker / "state"), LOCALAGENTS_CONFIG=str(cfg))
    src = Path(fleet_list.__file__).resolve().parents[1]
    out = subprocess.run([sys.executable, "-c", "import sys; sys.argv=['localagents','list']; "
                          "import localagents; localagents.main()"], cwd=src, env=env, timeout=60,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    assert out.returncode == 1, out.stdout
    assert out.stdout.index("ENDPOINT") < out.stdout.index("the job facts")


def test_missing_job_facts_are_said_once_on_stderr(monkeypatch, capsys):
    view = _view({"box-a": _up({"m1": 131_072}, sessions=None)}, facts_error="OperationalError: locked")
    assert _main(monkeypatch, view) == 0
    out = capsys.readouterr()
    assert out.err.count("\n") == 1 and "OperationalError: locked" in out.err
    assert "locked" not in out.out


def test_json_is_the_short_listing_of_the_same_view(monkeypatch, capsys):
    view = _view({"box-a": _up({"m1": 131_072, "m2": None}, sessions=(3, 1, 1), queued=2),
                  "box-b": _down("gone"), "auto": _router([131_072, 131_072])})
    view["endpoints"]["box-a"]["record"] = {"m1": {"jobs": 4}, "m2": {"jobs": 0}}
    assert _main(monkeypatch, view, "--json") == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == fleet.brief(view)
    assert printed["models"][0] == {"endpoint": "box-a", "model": "m1", "context": 131_072, "free": 1,
                                    "queued": 2, "record": {"jobs": 4}}


def test_json_keeps_stdout_for_the_json(monkeypatch, capsys):
    view = _view({"box-b": _down("gone")}, facts_error="OperationalError: locked")
    assert _main(monkeypatch, view, "--json") == 1
    out = capsys.readouterr()
    assert json.loads(out.out) == {"models": [], "down": ["box-b"], "facts_error": "OperationalError: locked"}
    assert out.err.count("\n") == 1


# ---------------------------------------------------------------- the real view

QWEN = "esatapedico/Qwen3.8-27B-NVFP4-MTP-GGUF"  # what the capture serves


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A config of one llama.cpp server (the captured one) and one address that refuses."""
    cfg = tmp_path / "fleet.yaml"
    cfg.write_text("endpoints:\n"
                   "  box-a: {base_url: 'http://box-a:8080', backend: llama.cpp, host: box-a}\n"
                   "  box-b: {base_url: 'http://box-a:8080/off', backend: vllm, host: box-b}\n")
    serve(monkeypatch, "http://box-a:8080", {**LLAMACPP, "/off/v1/models": None})
    return cfg


def _cli(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["localagents", "list", *argv])
    with pytest.raises(SystemExit) as e:
        localagents.main()
    return e.value.code


def test_the_command_over_the_real_view_and_store(box, monkeypatch, capsys):
    """Dispatch, config, probes and store, all real but the wire: a server's running job and its
    waiting one are read from the shared database, and the command leaves no row of its own."""
    store = jobs.JobStore()
    try:
        for forced in (True, False):
            job = dispatch.new_job(store, priority="normal", forced=forced, task="t", model=QWEN,
                                   endpoint="box-a", base_url="http://box-a:8080", cwd="/w", run_cwd="/w",
                                   isolation="none", backend="llama.cpp", host="box-a", context=262_144)
        assert job.status == "queued"
        before = list(store.conn.iterdump())
        assert _cli(monkeypatch, "--config", str(box)) == 0
        out = capsys.readouterr()
        assert out.err == ""
        lines = out.out.splitlines()
        assert lines[1].split() == ["box-a", "llama.cpp", "up", "●", QWEN, "262k", "1/2", "free", "1", "1", "running"]
        assert lines[2].endswith("down   (box-a reachable, port 8080 no response)")
        assert lines[4] == f"1 of 2 up · config {box}"

        assert _cli(monkeypatch, "--config", str(box), "--json") == 0
        listed = json.loads(capsys.readouterr().out)
        assert list(store.conn.iterdump()) == before
        # the tool's short form over the same config and database, but for the look it stamps
        monkeypatch.setattr(boot, "_reg", lambda: Registry.load(box))
        told = asyncio.run(server.list_models(brief=True))
        assert told.pop("valid_s") and listed == told and listed["down"] == ["box-b"]
    finally:
        store.close()


@pytest.mark.parametrize("breakage", ["not a database", "newer schema", "no directory"])
def test_a_database_that_cannot_be_opened_leaves_the_live_listing(box, tmp_path, monkeypatch, capsys, breakage):
    path = tmp_path / "broken.db"
    if breakage == "not a database":
        path.write_text("not a database, and long enough for sqlite to read a header from it" * 20)
    elif breakage == "newer schema":
        conn = db.open_db(path)
        conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
        conn.close()
    else:
        path.write_text("")
        path = path / "sub" / "x.db"  # its parent is a file: mkdir raises an OSError
    monkeypatch.setenv("LOCALAGENTS_DB", str(path))
    assert _cli(monkeypatch, "--config", str(box)) == 0
    out = capsys.readouterr()
    assert out.out.splitlines()[1].split() == ["box-a", "llama.cpp", "up", QWEN, "262k", "-", "-", "-"]
    assert out.err.startswith("localagents list: the job facts (SLOTS, QUEUE, JOBS) are missing: ")
    assert out.err.count("\n") == 1


def test_the_top_level_help_names_the_command(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["localagents", "--help"])
    with pytest.raises(SystemExit):
        localagents.main()
    assert "list: which endpoints are up" in " ".join(capsys.readouterr().out.split())
