"""The tree (Epic 7, story 7.9a; spec design review 18, "The tree is the job side's"): every
git call a job's worktree is made, read and finished with, and the two limits the diff's
record keeps. Reading a tree is git work in the builder's repository, so it belongs to the job
side: the runner makes the tree, reads its facts and finishes it; the hub's gates (and the
record) judge and carry what the job side hands them, never a tree of their own.

Standard library only, importing nothing from the package, so both sides may import it: the
runner does so directly, and `derive` re-exports ``DIFF_FILES_MAX`` for the callers that still
name it there."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import uuid
from pathlib import Path
from typing import Any

GIT_TIMEOUT_S = 60.0

# the most names a worktree's recorded file list keeps (runner.finish_worktree writes it,
# diff_files reads it); ``worktree.files_n`` counts them all. A story touches tens of files; a
# tree that grew a vendored directory would otherwise put thousands into every list_jobs row.
DIFF_FILES_MAX = 100

# over this many characters of diff text the runner hands the gates the names and the size
# only (spec design review 18, "The diff's size"): the text is not sent and the gates that
# read it are null. Diff text this big is a vendored drop or a lockfile, not a story's edits;
# read at call time so a test can shorten it.
DIFF_TEXT_MAX = 4 * 1024 * 1024


def git(cwd: str, *args: str, env: dict[str, str] | None = None,
        bounded: bool = True) -> subprocess.CompletedProcess:
    """Every git call a job's reads and its worktree make and finish run (runner._git is this).
    Output is decoded as UTF-8 with ``errors="replace"`` (``-z`` prints names unquoted: a
    non-UTF-8 name never raises), stdin is closed, and the call is bounded by GIT_TIMEOUT_S, read
    at call time. Past the bound git and everything it started are killed (its own process
    group: a hook or filter child holds the output pipes, so killing git alone leaves the read
    blocked) and subprocess.TimeoutExpired is raised for the caller to name. ``bounded=False`` is
    for a step whose time grows with the repository (a checkout)."""
    with subprocess.Popen(["git", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                          errors="replace", start_new_session=True) as p:
        try:
            out, err = p.communicate(timeout=GIT_TIMEOUT_S if bounded else None)
        except BaseException as e:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if isinstance(e, subprocess.TimeoutExpired):
                try:  # reap; a child that left the group keeps a pipe open: stop waiting on it
                    p.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            raise
    return subprocess.CompletedProcess(p.args, p.returncode, out, err)


class DiffUnread(Exception):
    """A git step of ``tree_diff`` exited non-zero; the message names the step and git's error."""


def tree_diff(root: str, base: str, scratch_dir: str, *reads: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """The one reader of a worktree's changes against ``base``, committed and not, untracked
    files included (files git ignores are not: ``add -A`` leaves them out). Returns the changed
    paths (``--no-renames``: a rename is both paths; the record's diff_files and the gates'
    files_n) and the output of ``git diff --cached <read> <base>`` for each further read. The
    tree's own index is never touched: ``git add -A`` runs against a copy of it in
    ``scratch_dir``, so what the agent staged stays staged and a killed git leaves no lock in
    the tree. Raises DiffUnread, subprocess.TimeoutExpired (a step hung past GIT_TIMEOUT_S) or
    OSError; the caller names it."""
    index = Path(scratch_dir) / f"feedback-{uuid.uuid4()}.index"
    env = dict(os.environ, GIT_INDEX_FILE=str(index))

    def step(*args: str, env: dict[str, str] | None = None) -> str:
        r = git(root, *args, env=env)
        if r.returncode != 0:
            raise DiffUnread(f"git {' '.join(args)} failed ({' '.join(r.stderr.split()) or f'exit {r.returncode}'})")
        return r.stdout

    try:
        src = Path(root) / step("rev-parse", "--git-path", "index").strip()
        if src.is_file():
            shutil.copyfile(src, index)   # the copy keeps the stat cache: add -A rehashes less
        else:
            step("read-tree", "HEAD", env=env)
        step("add", "-A", env=env)
        names = step("diff", "--cached", "--no-renames", "--name-only", "-z", base, env=env)
        return [n for n in names.split("\0") if n], [step("diff", "--cached", *r, base, env=env) for r in reads]
    finally:
        for p in (index, Path(f"{index}.lock")):
            p.unlink(missing_ok=True)


def read_diff(worktree: dict[str, Any], scratch_dir: str) -> tuple[list[str], str] | None:
    """``tree_diff``'s names and unified diff for the gates, or None when they cannot be read."""
    root, base = worktree.get("root"), worktree.get("base")
    if not root or not base or not Path(root).is_dir():
        return None
    try:
        names, (text,) = tree_diff(root, base, scratch_dir, ("--no-renames", "--no-color", "--no-ext-diff"))
    except (DiffUnread, OSError, subprocess.SubprocessError):
        return None
    return names, text


def diff_facts(worktree: dict[str, Any], scratch_dir: str) -> dict[str, Any]:
    """The worktree's diff as the gates receive it (spec design review 18's four shapes):
    ``{"unread": True}`` when it cannot be read, ``{"names": [...], "text": "<the diff>"}``,
    or ``{"names": [...], "size": <len of the text>}`` when the text is over DIFF_TEXT_MAX.
    The thread's own half of the runner's read: guarding it and the no-tree shape belong to
    the runner, which knows the Job; this is plain data in, plain data out."""
    got = read_diff(worktree, scratch_dir)
    if got is None:
        return {"unread": True}
    names, text = got
    if len(text) > DIFF_TEXT_MAX:
        return {"names": names, "size": len(text)}
    return {"names": names, "text": text}
