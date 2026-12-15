"""Epic 6.11: `localagents check` — the install's state item by item, read-only — and `check
--url`, what serves at an address. INSTALL.md (the brief a coding agent installs from) reads
both; these pin what it relies on.

The operator (2026-11-18): "Let's be creative with the installation - this is an LLM oriented
project, so maybe the installation itself is instructions for a model to install in claude code
or opencode? The user just tells the LLM 'Use these instructions to install'."
"""

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import httpx
import pytest

from localagents import install_check as ic

ROOT = Path(__file__).resolve().parents[1]
REAL_CLIENT = httpx.AsyncClient


def _backend(routes):
    """httpx.AsyncClient with every request answered from ``routes`` (path -> (status, body))."""
    def handler(req):
        if "refused" in str(req.url):
            raise httpx.ConnectError("[Errno 111] Connection refused", request=req)
        status, body = routes.get(req.url.path, (404, {}))
        return httpx.Response(status, json=body)

    def make(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return REAL_CLIENT(*a, **kw)
    return make


def _identify(monkeypatch, routes, url="http://box.lan:8080", **kw):
    monkeypatch.setattr(httpx, "AsyncClient", _backend(routes))
    return asyncio.run(ic.identify(url, **kw))


def test_identify_llamacpp_names_the_missing_flags(monkeypatch):
    out = _identify(monkeypatch, {
        "/v1/models": (200, {"data": [{"id": "qwen", "owned_by": "llamacpp"}]}),
        "/health": (200, {"status": "ok"}),
        "/props": (200, {"default_generation_settings": {"n_ctx": 131072}, "endpoint_slots": True,
                         "endpoint_metrics": False}),
    }, url="http://box.lan:8080/v1/")
    assert out["backend"] == "llama.cpp" and out["models"] == ["qwen"] and out["context"] == {"qwen": 131072}
    assert out["url"] == "http://box.lan:8080" and any("without /v1" in n for n in out["notes"])
    assert any("--metrics" in n and "--slots" not in n for n in out["notes"])
    assert out["entry"] == "  box:\n    base_url: http://box.lan:8080\n    backend: llama.cpp\n    host: box"


def test_identify_strata_vllm_and_other(monkeypatch):
    out = _identify(monkeypatch, {
        "/v1/models": (200, {"data": [{"id": "q", "owned_by": None}]}),
        "/health": (200, {"status": "ok", "service": "strata"}),
        "/props": (200, {"default_generation_settings": {"n_ctx": 65536}}),
    }, url="http://10.0.0.5:8080")
    # another machine by IP: a host line all the same (the rehearsal left two boxes as `local`)
    # the 6.11 review: two boxes of one kind by IP must not suggest one YAML key (one would be lost)
    assert out["backend"] == "strata" and out["entry"].startswith("  strata-5:\n") and "    host: strata-5" in out["entry"]
    assert any("under 128k" in n for n in out["notes"])
    out = _identify(monkeypatch, {"/v1/models": (200, {"data": [{"id": "q", "owned_by": "llamacpp"}]}), "/props": (200, {})},
                    url="http://127.0.0.1:8080")
    assert "host:" not in out["entry"]  # this machine: the default
    out = _identify(monkeypatch, {"/v1/models": (200, {"data": [{"id": "ds", "owned_by": "vllm", "max_model_len": 300000}]})})
    assert out["backend"] == "vllm" and out["context"] == {"ds": 300000}
    assert any("--enable-prompt-tokens-details" in n for n in out["notes"])
    out = _identify(monkeypatch, {"/v1/models": (200, {"data": [{"id": "x", "owned_by": "someone"}]})})
    assert out["backend"] == "other" and out["up"]


def test_identify_basalt(monkeypatch):
    """The answers are basalt 0.7.3's (tests/fixtures/monitor/basalt/, read through this file's
    route form): /health names the service, so the entry declares `backend: basalt`."""
    import json
    from pathlib import Path
    cap = Path(__file__).parent / "fixtures" / "monitor" / "basalt"
    routes = {route: (200, json.loads((cap / f"ai9_{name}_1.json").read_text()))
              for route, name in (("/v1/models", "models"), ("/health", "health"), ("/props", "props"),
                                  ("/slots", "slots"), ("/metrics", "metrics"))}
    out = _identify(monkeypatch, routes, url="http://10.0.0.9:8080")
    assert out["backend"] == "basalt" and out["up"]
    assert out["entry"] == "  basalt-9:\n    base_url: http://10.0.0.9:8080\n    backend: basalt\n    host: basalt-9"
    assert out["context"] == {"Qwen4-35B-A3B": 524288} and out["slots"] == {"total": 1, "busy": 0, "free": 1}
    assert out["notes"] == []


def test_identify_says_what_is_wrong_with_an_answer(monkeypatch):
    """The 6.11 review: an answer that is not a model list read as a raw AttributeError."""
    for routes in ({"/v1/models": (200, ["a"])}, {"/v1/models": (200, {"data": "x"})}, {"/v1/models": (500, {})}):
        out = _identify(monkeypatch, routes)
        assert out["up"] and "not an OpenAI-compatible server" in out["error"], out


def test_identify_a_key_and_a_dead_port(monkeypatch):
    out = _identify(monkeypatch, {"/v1/models": (401, {"error": "no"})})
    assert "api_key" in out["error"]
    out = _identify(monkeypatch, {"/v1/models": (200, {"data": [{"id": "q", "owned_by": "llamacpp"}]}),
                                  "/props": (200, {})}, api_key="sk-x")
    assert out["entry"].endswith("api_key: <the key>") and "sk-x" not in json.dumps(out)
    out = _identify(monkeypatch, {}, url="http://refused:1")
    assert out["up"] is False and out["error"]


# ---------- the client items, in a scratch HOME ----------


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv(ic.AUTO_BACKGROUND, raising=False)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    return h, bindir


def _exe(bindir, name, body="exit 0"):
    p = bindir / name
    p.write_text(f"#!/bin/sh\n{body}\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)


def _items(items):
    return {i.id: i for i in items}


def test_claude_code_absent_then_each_item(home, tmp_path):
    h, bindir = home
    cfg = tmp_path / "models.yaml"
    assert _items(ic.check_claude_code("local", cfg, tmp_path))["claude-code"].status == "absent"  # no claude
    _exe(bindir, "claude")
    _exe(bindir, "localagents")
    got = _items(ic.check_claude_code("local", cfg, tmp_path))
    assert got["claude-code"].status == "absent" and "4a" in got["claude-code"].fix
    assert got["claude-code.auto-background"].status == "warn"
    assert got["claude-code.relay"].status == "absent" and got["claude-code.statusline"].status == "absent"

    (h / ".claude.json").write_text(json.dumps({"mcpServers": {"local": {
        "type": "stdio", "command": "localagents", "args": ["--config", str(cfg)]}}}))
    (h / ".claude" / "settings.json").write_text(json.dumps({
        "env": {ic.AUTO_BACKGROUND: "10000"}, "statusLine": {"type": "command", "command": str(ROOT / "tools" / "statusline.sh")}}))
    (h / ".claude" / "agents").mkdir()
    (h / ".claude" / "agents" / "local-agent.md").symlink_to(ROOT / "agents" / "claude-code" / "local-agent.md")
    got = _items(ic.check_claude_code("local", cfg, tmp_path))
    assert {k: v.status for k, v in got.items()} == {
        "claude-code": "ok", "claude-code.auto-background": "ok", "claude-code.relay": "ok", "claude-code.statusline": "ok"}
    # the old path (agents/local-agent.md, a symlink kept for earlier installs) is the same relay
    (h / ".claude" / "agents" / "local-agent.md").unlink()
    (h / ".claude" / "agents" / "local-agent.md").symlink_to(ROOT / "agents" / "local-agent.md")
    assert _items(ic.check_claude_code("local", cfg, tmp_path))["claude-code.relay"].status == "ok"


def test_claude_code_registration_problems(home, tmp_path):
    h, bindir = home
    _exe(bindir, "claude")
    cfg = tmp_path / "models.yaml"

    def reg(entry):
        (h / ".claude.json").write_text(json.dumps({"mcpServers": {"local": entry}}))
        return _items(ic.check_claude_code("local", cfg, tmp_path))["claude-code"]
    assert reg({"command": "localagents", "args": ["--config", str(cfg)]}).status == "fail"  # not on PATH
    _exe(bindir, "localagents")
    other = reg({"command": "localagents", "args": ["--config", "/elsewhere/models.yaml"]})
    assert other.status == "warn" and "/elsewhere/models.yaml" in other.detail
    assert reg({"command": "localagents", "args": []}).status == "warn"  # no --config
    assert reg({"command": "localagents", "args": [f"--config={cfg}"]}).status == "ok"
    # a malformed file is reported as not registered, never a traceback
    (h / ".claude.json").write_text(json.dumps({"mcpServers": ["local"], "projects": "x"}))
    (h / ".claude" / "settings.json").write_text(json.dumps({"env": ["x"], "statusLine": "a string"}))
    got = _items(ic.check_claude_code("local", cfg, tmp_path))
    assert got["claude-code"].status == "absent" and got["claude-code.statusline"].status == "absent"
    _exe(bindir, "someserver")
    assert "different server" in reg({"command": "someserver", "args": []}).detail
    other = reg({"type": "http", "url": "https://elsewhere/mcp"})  # the 6.11 review: read as command ''
    assert other.status == "warn" and "different server" in other.detail and "elsewhere" in other.detail
    (h / ".claude.json").write_text(json.dumps({}))
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"local": {"command": "localagents", "args": ["--config", str(cfg)]}}}))
    got = _items(ic.check_claude_code("local", cfg, tmp_path))["claude-code"]
    assert got.status == "ok" and "project scope" in got.detail


def test_a_stale_relay_copy_and_a_renamed_one(home, tmp_path):
    h, bindir = home
    _exe(bindir, "claude")
    (h / ".claude" / "agents").mkdir()
    relay = h / ".claude" / "agents" / "local-agent.md"
    # a link into a checkout that moved: there, so `ln -s` would fail — never "absent"
    relay.symlink_to(tmp_path / "old-checkout" / "local-agent.md")
    got = _items(ic.check_claude_code("local", tmp_path / "m.yaml", tmp_path))["claude-code.relay"]
    assert got.status == "warn" and "gone" in got.detail
    relay.unlink()
    relay.write_text("an old relay")
    assert _items(ic.check_claude_code("local", tmp_path / "m.yaml", tmp_path))["claude-code.relay"].status == "warn"
    relay.write_text((ROOT / "agents" / "claude-code" / "local-agent.md").read_text().replace("mcp__local__", "mcp__lab__"))
    assert _items(ic.check_claude_code("lab", tmp_path / "m.yaml", tmp_path))["claude-code.relay"].status == "ok"


def test_opencode_reads_opencodes_own_parse(home, tmp_path):
    h, bindir = home
    cfg = tmp_path / "models.yaml"
    assert _items(ic.check_opencode("local", cfg, tmp_path))["opencode"].status == "absent"
    _exe(bindir, "localagents")
    docs = [{"type": "document", "path": str(h / ".config/opencode/opencode.json"),
             "info": {"mcp": {"servers": {"local": {"type": "local", "command": ["localagents", "--config", str(cfg)]}}}}}]
    (tmp_path / "debug.json").write_text(json.dumps(docs))
    # only the standalone reading is this environment's (the service answers from its own)
    _exe(bindir, "opencode", f'case "$*" in *--standalone*) cat "{tmp_path / "debug.json"}";; esac')
    got = _items(ic.check_opencode("local", cfg, tmp_path))
    assert got["opencode"].status == "ok" and "opencode.json" in got["opencode"].detail
    assert got["opencode.relay"].status == "absent"
    agents = h / ".config" / "opencode" / "agents"
    agents.mkdir(parents=True)
    (agents / "local-agent.md").symlink_to(ROOT / "agents" / "opencode" / "local-agent.md")
    assert _items(ic.check_opencode("local", cfg, tmp_path))["opencode.relay"].status == "ok"
    docs[0]["info"]["mcp"]["servers"]["local"]["enabled"] = False
    (tmp_path / "debug.json").write_text(json.dumps(docs))
    assert "disabled" in _items(ic.check_opencode("local", cfg, tmp_path))["opencode"].detail
    _exe(bindir, "opencode", "echo not json")
    assert _items(ic.check_opencode("local", cfg, tmp_path))["opencode"].status == "warn"


def test_config_items(tmp_path):
    assert ic.check_config(tmp_path / "none.yaml")[0].status == "fail"
    p = tmp_path / "models.yaml"
    p.write_text("endpoints: {}\n")
    assert ic.check_config(p)[0].status == "fail"
    p.write_text("endpoints:\n  a: {base_url: 'http://127.0.0.1:9', backend: llama.cpp}\n")
    item, reg = ic.check_config(p)
    assert item.status == "ok" and reg is not None
    p.write_text("endpoints: [\n")
    assert ic.check_config(p)[0].status == "fail"
    p.write_text("endpoints:\n  auto: {backend: router, decision_url: 'http://127.0.0.1:9'}\n")
    assert "nothing to route to" in ic.check_config(p)[0].detail
    # the 6.11 review: an unknown defaults key was a TypeError out of every load (the server's too)
    p.write_text("defaults: {frobnicate: 1, max_turns: 7}\nendpoints:\n  a: {base_url: 'http://127.0.0.1:9'}\n")
    item, reg = ic.check_config(p)
    assert item.status == "ok" and reg.defaults.max_turns == 7


def test_the_command_exits_1_on_a_fail(home, tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        ic.main(["--config", str(tmp_path / "none.yaml"), "--json"])
    assert e.value.code == 1
    items = json.loads(capsys.readouterr().out)
    assert {"id": "config", "status": "fail"}.items() <= next(i for i in items if i["id"] == "config").items()


# ---------- INSTALL.md and the code agree ----------


def test_install_md_names_only_items_the_command_reports():
    text = (ROOT / "INSTALL.md").read_text()
    named = set(re.findall(r"`((?:claude-code|opencode)(?:\.[a-z-]+)?|package|config|harness)`", text))
    named -= {n for n in named if n.endswith(".json")}  # a file (`opencode.json`), not an item
    src = (ROOT / "src" / "localagents" / "install_check.py").read_text()
    reported = set(re.findall(r'Item\("([a-z.:-]+)"', src)) | set(re.findall(r'\.id = "([a-z.-]+)"', src))
    assert named - {"opencode"} <= reported | {"opencode"}, named - reported
    assert {"package", "config", "claude-code", "claude-code.relay", "opencode.relay", "harness"} <= named


def test_install_md_statusline_lines_are_the_shipped_scripts():
    """The two lines INSTALL.md has the agent add to a user's own status line are the ones
    tools/statusline.sh runs, so the two never drift."""
    text = (ROOT / "INSTALL.md").read_text()
    block = re.search(r"add\s+them at its end with their agreement:\n\n   ```bash\n(.*?)   ```", text, re.S).group(1)
    script = (ROOT / "tools" / "statusline.sh").read_text()
    for line in [ln.strip() for ln in block.splitlines() if ln.strip()]:
        assert line in script, line


def test_the_readme_sends_people_to_install_md():
    assert "INSTALL.md" in (ROOT / "README.md").read_text()


# ---------- review 6.11: reproduced defects ----------


def test_a_relay_that_is_a_directory_is_a_status(home, tmp_path):
    """A relay path that exists and is not a file (a directory, or a link to one) is a warn
    with the fix, never an IsADirectoryError out of the check."""
    h, bindir = home
    _exe(bindir, "claude")
    (h / ".claude" / "agents" / "local-agent.md").mkdir(parents=True)
    got = _items(ic.check_claude_code("local", tmp_path / "m.yaml", tmp_path))["claude-code.relay"]
    assert got.status == "warn" and "not a file" in got.detail and got.fix
    _exe(bindir, "opencode", "echo not json")
    (h / ".config" / "opencode" / "agents" / "local-agent.md").mkdir(parents=True)
    got = _items(ic.check_opencode("local", tmp_path / "m.yaml", tmp_path))["opencode.relay"]
    assert got.status == "warn" and "not a file" in got.detail and got.fix


def test_a_status_line_run_through_an_interpreter_is_found(home, tmp_path):
    """INSTALL.md has the agent add the two lines to the user's own script, then says
    claude-code.statusline is ok; `bash <script>` and a quoted path are how people write it."""
    h, bindir = home
    _exe(bindir, "claude")
    script = tmp_path / "status.sh"
    script.write_text("#!/bin/bash\nlocalagents statusline\n")
    for command in (f"bash {script}", f"'{script}'", f'"{script}"', f"bash {script} --color"):
        (h / ".claude" / "settings.json").write_text(
            json.dumps({"statusLine": {"type": "command", "command": command}}))
        got = _items(ic.check_claude_code("local", tmp_path / "m.yaml", tmp_path))["claude-code.statusline"]
        assert got.status == "ok", command
    # a script that does not run it still says absent, and a real inline command is ok
    script.write_text("#!/bin/bash\necho hello\n")
    (h / ".claude" / "settings.json").write_text(
        json.dumps({"statusLine": {"type": "command", "command": f"bash {script}"}}))
    assert _items(ic.check_claude_code("local", tmp_path / "m.yaml", tmp_path))["claude-code.statusline"].status == "absent"


def _install_settings_snippet() -> str:
    text = (ROOT / "INSTALL.md").read_text()
    block = re.search(r"python3 - <<'EOF'\n(.*?)\n\s*EOF", text, re.S).group(1)
    return textwrap.dedent(block)


def test_install_md_snippet_writes_where_check_reads(home, tmp_path, monkeypatch):
    """The auto-background snippet INSTALL.md gives (step 4a.2) must honour CLAUDE_CONFIG_DIR
    as the step's own sentence does, or its check can never turn ok when that is set."""
    h, bindir = home
    _exe(bindir, "claude")
    cfg = h / "cfg"
    env = {**os.environ, "HOME": str(h), "CLAUDE_CONFIG_DIR": str(cfg)}
    subprocess.run([sys.executable, "-c", _install_settings_snippet()], env=env, check=True)
    assert (cfg / "settings.json").exists()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    got = _items(ic.check_claude_code("local", tmp_path / "m.yaml", tmp_path))
    assert got["claude-code.auto-background"].status == "ok"


def test_the_opencode_status_block_item(home, tmp_path):
    """Epic 6.12: cli.json lists the checkout's plugins/opencode (optional; absent until it does)."""
    h, _ = home
    cfg = h / ".config" / "opencode"
    cfg.mkdir(parents=True)
    root = ic.checkout()
    assert ic.check_opencode_statusline(root).status == "absent"
    (cfg / "cli.json").write_text(json.dumps({"$schema": "x", "plugins": ["other-plugin", str(root / "plugins" / "opencode")]}))
    assert ic.check_opencode_statusline(root).status == "ok"
    (cfg / "cli.json").write_text(json.dumps({"plugins": [{"package": str(tmp_path / "old" / "plugins" / "opencode")}]}))
    got = ic.check_opencode_statusline(root)
    assert got.status == "warn" and "gone" in got.detail
    (cfg / "cli.json").write_text("{not json")
    assert ic.check_opencode_statusline(root).status == "warn"
    # a relative entry reads from cli.json's directory (the 6.12 review), whatever check's cwd
    (cfg / "plugins").symlink_to(root / "plugins")
    (cfg / "cli.json").write_text(json.dumps({"plugins": ["./plugins/opencode"]}))
    assert ic.check_opencode_statusline(root).status == "ok"  # found, and through the link it is this checkout's


def test_a_commented_cli_json_is_readable(home, tmp_path):
    """OpenCode parses cli.json as JSONC: a comment must not read as an unreadable file."""
    h, _ = home
    cfg = h / ".config" / "opencode"
    cfg.mkdir(parents=True)
    root = ic.checkout()
    (cfg / "cli.json").write_text("// scratch\n" + json.dumps({"plugins": [str(root / "plugins" / "opencode")]}))
    got = ic.check_opencode_statusline(root)
    assert got.status == "ok" and "lists" in got.detail


def test_the_plugin_and_the_cli_agree():
    """The plugin runs `localagents statusline --session <ids>`; the CLI parses exactly that."""
    tui = (ROOT / "plugins" / "opencode" / "src" / "tui.tsx").read_text()
    assert '"statusline", "--session"' in tui and '"session.composer.top"' in tui
    assert 'arg == "--session"' in (ROOT / "src" / "localagents" / "__init__.py").read_text()
    pkg = json.loads((ROOT / "plugins" / "opencode" / "package.json").read_text())
    assert pkg["exports"]["./tui"] == "./src/tui.tsx"
