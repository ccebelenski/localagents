"""Epic 7, story 7.0: the hub boundary (docs/superpowers/specs/2026-12-26-hub-boundary-design.md,
"The boundary test", part 1).

A job-side module reaches the store, the config, the queue and the router only through
``localagents.hub``. Until every story of the epic has landed the old imports still exist; they
are listed in ``KNOWN`` and the list can only shrink: a new forbidden import fails the first
test, an entry that no longer occurs fails the second, so a story that clears a module deletes
its entries in the same commit.
"""
import ast
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "src" / "localagents"

# The job side by the spec's "The two sides": files, and every file of a directory.
JOB_SIDE = ("server.py", "runner.py", "status.py", "harnesses", "clients")

# What a job-side module may not import: the store, the readers over it, the config and probes,
# the queue and router, the monitor, the relay. ``localagents.hub`` is the way in.
FORBIDDEN = ("sqlite3", "localagents.db", "localagents.derive", "localagents.jobs",
             "localagents.registry", "localagents.router", "localagents.monitor",
             "localagents.shim", "localagents.shim_anthropic", "localagents.shim_openai",
             "localagents.shim_wire")

# Today's violations, by file. Delete an entry when its import goes; never add one.
KNOWN: dict[str, set[str]] = {
    "harnesses/__init__.py": {"localagents.registry"},
    "harnesses/claude_code.py": {"localagents.derive", "localagents.jobs", "localagents.registry"},
    "harnesses/opencode.py": {"localagents.derive", "localagents.jobs", "localagents.registry"},
    "runner.py": {"localagents.derive", "localagents.jobs", "localagents.registry",
                  "localagents.router.feedback"},
    "server.py": {"localagents.db", "localagents.derive", "localagents.jobs", "localagents.registry",
                  "localagents.router.calibrate", "localagents.router.capacity",
                  "localagents.router.decision", "localagents.router.dispatch",
                  "localagents.router.queue", "localagents.router.scorecard", "localagents.shim",
                  "sqlite3"},
    "status.py": {"localagents.db", "localagents.derive", "sqlite3"},
}


def _files() -> list[Path]:
    out: list[Path] = []
    for name in JOB_SIDE:
        p = PKG / name
        out.extend(sorted(p.rglob("*.py")) if p.is_dir() else [p])
    return out


def _module_name(path: Path) -> str:
    parts = ("localagents", *path.relative_to(PKG).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imports(path: Path) -> set[str]:
    """Every module the file imports, anywhere in it (a function's own import counts), as an
    absolute dotted name. ``from . import db`` is ``localagents.db``; ``from .router import
    dispatch`` is ``localagents.router.dispatch``."""
    here = _module_name(path)
    package = here if path.name == "__init__.py" else here.rsplit(".", 1)[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                up = package.split(".")
                up = up[: len(up) - (node.level - 1)]
                base = ".".join([*up, base] if base else up)
            found.add(base)
            # ``from pkg import name`` may name a submodule: count both readings
            found.update(f"{base}.{a.name}" for a in node.names)
    return found


def _forbidden(name: str) -> str | None:
    for f in FORBIDDEN:
        if name == f or name.startswith(f + "."):
            return f
    return None


def violations() -> dict[str, set[str]]:
    """file (relative to the package) -> the forbidden modules it imports, each named at the
    depth it is imported (``localagents.router.dispatch``, not ``localagents.router``)."""
    out: dict[str, set[str]] = {}
    for path in _files():
        names = {n for n in _imports(path) if _forbidden(n)}
        # ``from .router import dispatch`` yields the package and the module: keep the deepest
        # name that is itself a module of the package, so one import is one entry
        mods = {n for n in names if (PKG.parent / Path(*n.split("."))).with_suffix(".py").exists()
                or (PKG.parent / Path(*n.split(".")) / "__init__.py").exists() or n == "sqlite3"}
        deepest = {n for n in mods if not any(m != n and m.startswith(n + ".") for m in mods)}
        if deepest:
            out[str(path.relative_to(PKG))] = deepest
    return out


def test_no_job_side_module_gains_a_store_import():
    now = violations()
    new = {f: sorted(v - KNOWN.get(f, set())) for f, v in now.items() if v - KNOWN.get(f, set())}
    assert not new, f"job-side modules must reach the hub side through localagents.hub only: {new}"


def test_the_known_list_only_shrinks():
    now = violations()
    gone = {f: sorted(v - now.get(f, set())) for f, v in KNOWN.items() if v - now.get(f, set())}
    assert not gone, f"these imports are gone: delete them from KNOWN in this commit: {gone}"


def test_the_hub_package_imports_nothing_at_load():
    """The status line loads a light module of the hub every few seconds (spec, Views)."""
    tree = ast.parse((PKG / "hub" / "__init__.py").read_text())
    assert not [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
