"""Shared fixtures."""

import pytest


@pytest.fixture(autouse=True)
def fresh_server_store(request, monkeypatch, tmp_path):
    """`localagents.server.store` is module-level and caches its sqlite connection, which belongs
    to the state directory open on first use. For any test module that imported the server, point
    XDG_STATE_HOME at this test's directory and install a fresh store, so no test writes into
    another test's database (DeepSeek review of 1.2, finding 4)."""
    import sys

    # Both database variables, unconditionally: db_path() prefers LOCALAGENTS_DB, so a developer
    # with it exported would otherwise have the suite read (and write) the real database.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAGENTS_DB", str(tmp_path / "localagents" / "localagents.db"))
    # and the config: config_path() falls back to ./models.yaml or ~/.config/localagents, and
    # register_endpoint writes models.local.yaml beside it (review of 1.7, item 13)
    cfg = tmp_path / "models.yaml"
    cfg.write_text("")
    monkeypatch.setenv("LOCALAGENTS_CONFIG", str(cfg))
    # the hub's data-only check, on for the whole suite (spec "The boundary test", 3): every
    # act's arguments and return pass through json.loads(json.dumps(x)) in the decorator, so a
    # suite run is the boundary run. Imported here, not looked up in sys.modules: a module that
    # imports the server inside its tests would otherwise run its first test unchecked when
    # run alone (review of 7.4a).
    import localagents.hub.core as hub_core

    monkeypatch.setattr(hub_core, "CHECK_DATA", True)
    # story 7.7c: the relay port's once-flag is the submit act's module's now (it was the
    # front's); it is the process's, so every test starts it as a fresh process would.
    import localagents.hub.submit as hub_submit

    hub_submit._shim_port_recorded = False
    server = sys.modules.get("localagents.server")
    if server is None:
        yield
        return
    from localagents import jobs

    server.store = jobs.JobStore()
    yield
