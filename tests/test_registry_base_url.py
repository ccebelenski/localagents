"""An endpoint entry whose ``base_url`` is null, or not a string, is a bad entry and nothing more.

Found by the build and the review of ``localagents list`` (2026-12-30): ``validate`` marked a null
``base_url`` invalid, but ``Endpoint.url`` still called ``.rstrip`` on it, and the fleet listing
reads ``.url`` of every entry, so one such line in models.yaml crashed ``list_models`` and
``localagents list`` whole. A number or a list passed ``validate`` and crashed the probe twice
over. The rule: ``url`` answers for any entry, and an entry whose ``base_url`` is not a non-empty
string is marked invalid with a sentence that says which, probes down and takes nothing else
with it."""

import asyncio

import pytest

from localagents.hub import boot, core
from localagents.registry import Registry


def _config(tmp_path, body):
    cfg = tmp_path / "bad.yaml"
    cfg.write_text(body)
    return Registry.load(cfg)


GOOD = "  good:\n    base_url: http://127.0.0.1:1\n    backend: llama.cpp\n"


@pytest.mark.parametrize("value,sentence", [
    ("null", "needs base_url"),
    ("", "needs base_url"),            # `base_url:` with nothing after it is YAML's null too
    ('""', "needs base_url"),
    ('"   "', "needs base_url"),       # review: spaces alone passed and probed as a box that may be off
    ("0", "base_url must be a string such as http://host:8080, got int"),
    ("8080", "base_url must be a string"),
    ("[http://a, http://b]", "base_url must be a string"),
    ("{a: 1}", "base_url must be a string"),
    ("true", "base_url must be a string"),
])
def test_a_base_url_that_is_not_a_usable_string_marks_the_entry(tmp_path, capsys, value, sentence):
    reg = _config(tmp_path, f"endpoints:\n  bad:\n    base_url: {value}\n    backend: llama.cpp\n{GOOD}")
    bad = reg.endpoints["bad"]
    assert bad.invalid is not None and bad.invalid.startswith(sentence)
    assert bad.url == ""                                   # answers, whatever the file said
    assert reg.endpoints["good"].invalid is None
    assert [e.name for e in reg.real_endpoints()] == ["good"]
    assert "endpoint 'bad'" in capsys.readouterr().err     # load says it once, as for any bad entry
    probe = asyncio.run(reg.probe(bad))
    assert probe == {"up": False, "models": [], "error": bad.invalid}


@pytest.mark.parametrize("value", ["null", "8080"])
def test_a_router_entry_does_not_need_a_base_url_and_survives_a_bad_one(tmp_path, value):
    reg = _config(tmp_path, f"endpoints:\n  auto:\n    backend: router\n    base_url: {value}\n"
                            f"    decision_url: http://127.0.0.1:1\n{GOOD}")
    assert reg.endpoints["auto"].invalid is None and reg.endpoints["auto"].url == ""


@pytest.mark.parametrize("value", ["null", "8080", "[a, b]"])
@pytest.mark.parametrize("backend,extra", [("llama.cpp", ""), ("router", "    decision_url: http://127.0.0.1:1\n")])
def test_the_fleet_listing_stands_with_such_an_entry_in_the_file(tmp_path, value, backend, extra):
    """Through the act ``list_models`` and ``localagents list`` both render, over the real store."""
    reg = _config(tmp_path, f"endpoints:\n  bad:\n    base_url: {value}\n    backend: {backend}\n{extra}{GOOD}")
    view = asyncio.run(core.Hub(lambda: boot.store, lambda: reg).fleet_view())
    assert "facts_error" not in view
    assert set(view["endpoints"]) == {"bad", "good"}
    assert view["endpoints"]["bad"]["base_url"] == ""
    assert view["endpoints"]["good"]["up"] is False and "error" in view["endpoints"]["good"]  # a closed port
    if backend != "router":
        assert view["endpoints"]["bad"] == {**view["endpoints"]["bad"], "up": False, "models": []}
        assert view["endpoints"]["bad"]["error"].startswith(("needs base_url", "base_url must be a string"))
