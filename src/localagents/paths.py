"""The state directory, for every side of the hub boundary (moved out of db.py by story 7.8a).

Its own module because both sides derive paths from the same directory and neither may reach
across for it: the job side (the runner's worktrees, the OpenCode harness's shared data and
state directories, the server's status directory) and the store (``db_path``, the version-9
rename ``_v9``). ``db.state_dir`` and ``jobs.state_dir`` re-export the name, so every long-
standing caller reads the same object it always read.

Imports nothing from the package: standard library only, as db.py is, so the statusline path
that reads db and derive stays light."""

from __future__ import annotations

import os
from pathlib import Path

# story 1.15 (the 2026-10-30 22:44 incident: a lane's worktree code migrated the REAL database and
# renamed 78 real job directories — the conftests' redirect is a convention a subprocess can drop):
# the file this module runs from. A checkout under a `worktrees` directory — a lane's
# `~/.local/state/localagents/worktrees/<repo>/<id>` or an Agent's `.claude/worktrees/agent-*` —
# never opens the default state directory; it must be redirected. The operator's install (the main
# checkout, or a wheel) has no such component and is unaffected. Module-level so a test can point it.
PACKAGE_FILE = Path(__file__).resolve()
WORKTREE_MARK = "worktrees"


def _running_from_a_worktree() -> bool:
    return WORKTREE_MARK in PACKAGE_FILE.parts


def state_dir() -> Path:
    """``$XDG_STATE_HOME/localagents`` (or ``~/.local/state/localagents``), created on first use.
    Own module since story 7.8a, because both sides of the boundary derive from it; ``db`` reads
    it for its own path and for the version-9 migration step (``_v9``), and ``db.state_dir`` and
    ``jobs.state_dir`` re-export the name. Story 1.15: with no ``XDG_STATE_HOME`` set, a package
    running from a worktree checkout refuses rather than touch the real state directory — the one
    database and the real job directories belong to the operator's install alone."""
    base = os.environ.get("XDG_STATE_HOME")
    if not base:
        if _running_from_a_worktree():
            raise RuntimeError(
                "refusing to use the default state directory from a worktree checkout "
                f"({PACKAGE_FILE}): a lane never opens the real database or job directories — "
                "set XDG_STATE_HOME (and LOCALAGENTS_DB) to a directory of its own"
            )
        base = str(Path.home() / ".local" / "state")
    d = Path(base) / "localagents"
    d.mkdir(parents=True, exist_ok=True)
    return d
