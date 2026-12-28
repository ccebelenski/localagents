"""Story 7.10e build 3: the shared probe-set loader (src/localagents/probeset.py).

The manifest's fields, the ``Probe``/``ProbeSet`` shapes and ``load_set`` moved out of
``router/calibrate.py`` so the runner could leave the router package (the boundary test forbids
a job-side module an import under ``localagents.router``, and the router's MCP tool imports the
runner). The build's one body change is ``_default_set_path``: the sets stayed under
``router/sets/``, so from the new home the path reaches down into ``router`` — this pins it."""
from pathlib import Path

from localagents import probeset


def test_the_default_set_path_exists_and_loads():
    """The default set is still the shipped ``router/sets/core.yaml`` — it exists from the new
    module's place — and the argument-less load the fleet and the runner make reads it."""
    p = probeset._default_set_path()
    assert p == Path(probeset.__file__).resolve().parent / "router" / "sets" / "core.yaml"
    assert p.is_file()
    s = probeset.load_set()
    assert s.path.resolve() == p.resolve()
    assert s.version and s.probes
