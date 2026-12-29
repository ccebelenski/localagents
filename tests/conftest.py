"""Shared fixtures."""

import pytest


@pytest.fixture(autouse=True)
def fresh_server_store(request, monkeypatch, tmp_path):
    """`boot.store` is module-level and caches its sqlite connection, which belongs to the state
    directory open on first use. For any test module that imported the server (or, since 7.10a,
    the hub's boot directly), point XDG_STATE_HOME at this test's directory and install a fresh
    store, so no test writes into another test's database (DeepSeek review of 1.2, finding 4)."""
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
    # the existing suite calls run_agent without looking; R2's gate has its own tests
    monkeypatch.setenv("LOCALAGENTS_REQUIRE_LOOK", "0")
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
    # story 7.10a: the store is hub/boot.py's now, so this rotates boot's where it rotated the
    # front's — and boot loads with the server, so a module that imported either one still gets
    # its fresh store, and one that imported neither still costs nothing
    if "localagents.hub.boot" not in sys.modules:
        yield
        return
    from localagents import jobs
    from localagents.hub import boot

    boot.store = jobs.JobStore()
    yield
