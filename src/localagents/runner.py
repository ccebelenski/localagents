"""Run a job: everything around its session that every harness shares (Epic 6.3) — the worktree,
the session's clock, the status, the cancel and the finish. The session itself is the harness's
(harnesses/). Since story 7.9b this side holds nothing of the store: the grant and four acts
(``begin``, ``finish``, ``close``, ``report`` — spec design review 18) are the only way in, and
what the hub does with them is ``hub/run.py`` and ``hub/report.py``. The ending keeps its shape
(the shielded stretch from ``end`` to ``close``) because a tail that stops early strands a job
for good."""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from . import harnesses, tree
from .tree import DIFF_FILES_MAX
from .harnesses import SessionSpec
from .harnesses.lines import background_tasks_named
from .harnesses.session import Session
from .paths import state_dir

# ---------------- worktree isolation ----------------

def _git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    """tree.git, the one git runner (it owns the bound, GIT_TIMEOUT_S, and the decoding): a
    hung call raises subprocess.TimeoutExpired, which finish_worktree names. ``worktree add`` is
    a checkout, whose time grows with the repository: the one call left unbounded."""
    return tree.git(cwd, *args, bounded=args[:2] != ("worktree", "add"))


def make_worktree(job_id: str, cwd: str, earlier: dict | None) -> dict[str, Any]:
    """The job's tree: ``earlier`` (a resume's dict) is restored as now, else a new tree for
    ``job_id`` is added at ``cwd``. Plain data in, plain data out (story 7.9a): the worktree
    helpers take what a tree actually needs, not the live record."""
    if earlier:
        return _restore_worktree(earlier)
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise RuntimeError(f"isolation=worktree requires a git repo at {cwd}: {top.stderr.strip()}")
    repo = top.stdout.strip()
    branch = f"local-agent/{job_id}"
    wt = state_dir() / "worktrees" / Path(repo).name / job_id
    wt.parent.mkdir(parents=True, exist_ok=True)
    r = _git(repo, "worktree", "add", "-b", branch, str(wt), "HEAD")
    if r.returncode != 0:
        # git creates the branch before it checks the target, so a failed add (the target
        # directory already exists, say) leaves the branch behind. Delete what this attempt
        # created, and name the branch in the error either way, never silently
        # (story 1.9a row 4).
        err = f"git worktree add failed: {r.stderr.strip()}"
        if _git(repo, "branch", "--list", branch).stdout.strip():
            br = _git(repo, "branch", "-D", branch)
            if br.returncode == 0:
                err += f"; branch {branch} removed"
            else:
                err += f"; branch {branch} left behind: {br.stderr.strip()}"
        raise RuntimeError(err)
    try:
        base = _git(repo, "rev-parse", "HEAD").stdout.strip()
        # keep the relative position inside the repo
        rel = Path(cwd).resolve().relative_to(Path(repo).resolve())
        return {"repo": repo, "path": str(wt / rel), "root": str(wt), "branch": branch, "base": base}
    except BaseException as e:
        # the tree and branch exist but job.worktree will never name them, so nothing else
        # would remove them: this does, then re-raises (DeepSeek review of 6005f94). A cleanup
        # step that itself fails is named in the raised error, never silent (story 1.9 item 5).
        rm = _git(repo, "worktree", "remove", "--force", str(wt))
        br = _git(repo, "branch", "-D", branch)
        fails = []
        if rm.returncode != 0:
            fails.append(f"removing the tree also failed ({rm.stderr.strip()}): it is left at {wt}")
        if br.returncode != 0:
            fails.append(f"removing the branch also failed ({br.stderr.strip()}): branch {branch} is left in {repo}")
        if fails:
            raise RuntimeError(
                f"worktree setup failed after git worktree add ({type(e).__name__}: {e}); " + "; ".join(fails)
            ) from e
        raise


def _restore_worktree(wt: dict[str, Any]) -> dict[str, Any]:
    """A resumed job's tree: reuse it if it is still there, else recreate it at the same path.

    finish_worktree removes the tree and branch of a job that changed nothing, so a follow-up to
    a read-only job would otherwise start in a directory that no longer exists. The tree comes
    back at the base commit the session saw (not the repo's current HEAD), on the same branch if
    it still exists, so the paths and contents the session remembers are what it finds.
    """
    repo, root, branch = wt["repo"], wt["root"], wt["branch"]
    if Path(root).is_dir():
        return dict(wt)
    _git(repo, "worktree", "prune")
    if _git(repo, "rev-parse", "--verify", "--quiet", branch).returncode == 0:
        r = _git(repo, "worktree", "add", root, branch)
    else:
        r = _git(repo, "worktree", "add", "-b", branch, root, wt["base"])
    if r.returncode != 0:
        raise RuntimeError(f"git worktree add (restore) failed: {r.stderr.strip()}")
    return {**wt, "recreated": True}


# What an agent's tools create as a side effect and recreate on their next run: package
# environments (uv run's .venv, npm's node_modules) and interpreter, test-runner and linter
# caches. A path git ignores is something a removal would lose unless one of its components is
# named here (or ends in a suffix here). Build outputs (build/, dist/, target/) are not listed:
# a job may have been asked for them, and keeping a tree is the fail-closed direction.
REGENERATED = frozenset({".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
                         ".ruff_cache", ".tox", ".nox", ".hypothesis", ".cache"})
_REGENERATED_SUFFIXES = (".pyc", ".pyo", ".egg-info")
IGNORED_NAMED = 10  # the most ignored paths a note names; it counts them all


def _status(out: str) -> tuple[bool, list[str]]:
    """``git status --porcelain -z --ignored=matching``: whether it lists a change (tracked or
    untracked), and the ignored paths that a removal would lose (a directory ends in "/")."""
    changes, lost = False, []
    entries = iter(out.split("\0"))
    for e in entries:
        if not e:
            continue
        xy, path = e[:2], e[3:]
        if xy != "!!":
            changes = True
            if "R" in xy or "C" in xy:
                next(entries, None)  # -z puts a rename's source path in the next entry
        elif not any(p in REGENERATED or p.endswith(_REGENERATED_SUFFIXES) for p in path.split("/")):
            lost.append(path)
    return changes, lost


def _named(paths: list[str]) -> str:
    shown = ", ".join(paths[:IGNORED_NAMED])
    more = len(paths) - IGNORED_NAMED
    return f"{len(paths)} path{'s' if len(paths) != 1 else ''} ({shown}" + (f" and {more} more)" if more > 0 else ")")


def _set_files(wt: dict[str, Any], names: list[str] | None) -> None:
    """Record the diff's file list on the worktree dict: ``files`` (the first DIFF_FILES_MAX
    names, git's path order) and ``files_n`` (all of them). None removes both: a list that
    could not be read is absent, never empty (derive.diff_files reads absent as null)."""
    if names is None:
        wt.pop("files", None)
        wt.pop("files_n", None)
        return
    wt["files"] = names[:DIFF_FILES_MAX]
    wt["files_n"] = len(names)


def _stopped(e: BaseException) -> str:
    """A git step that hung past the bound, or a step that could not run, as the note names it."""
    if isinstance(e, subprocess.TimeoutExpired):
        cmd = e.cmd if isinstance(e.cmd, (list, tuple)) else [e.cmd]
        return f"{' '.join(map(str, cmd))} timed out after {e.timeout:g}s"
    return f"a step could not run ({type(e).__name__}: {e})"


def finish_worktree(wt: dict | None, scratch_dir: str, log: Callable[[str], None]) -> None:
    """Finish the tree ``wt``: its read records mutate that dict in place, and the lines go
    through ``log`` (story 7.9a: plain data, not the live record). None finishes nothing."""
    if not wt:
        return
    try:
        _finish_tree(wt, scratch_dir, log)
    except (subprocess.TimeoutExpired, OSError) as e:
        # every git call here is bounded (D2): a hung one is named, the tree is left as that
        # step left it (a read that could not see never says unchanged) and the job settles
        what, root = _stopped(e), wt["root"]
        kept = Path(root).is_dir()
        wt.update(kept=kept, note=(
            f"{what}; the finish stopped at that step and nothing after it ran: the worktree is "
            f"{'left at' if kept else 'not on disk at'} {root} and branch {wt['branch']} is left in {wt['repo']}"))
        log(f"[worktree-error] {what}")


def _finish_tree(wt: dict[str, Any], scratch_dir: str, log: Callable[[str], None]) -> None:
    root, repo = wt["root"], wt["repo"]
    # a previous finish's diffstat and file list (a resumed job's tree) are not this tree's
    # truth: each branch below records what it read, and a list it could not read stays absent
    wt.pop("diffstat", None)
    _set_files(wt, None)
    if not Path(root).is_dir():
        # the directory is gone (deleted out from under the job): record what was found instead
        # of raising. git is told to forget the tree; the branch may hold commits the user
        # wants, so removing it stays the user's call (review of 3.9B, finding B2)
        _git(repo, "worktree", "prune")
        wt.update(kept=False, note=f"the worktree directory was removed while the job ran; "
                                   f"it is left out of git (worktree prune); "
                                   f"branch {wt['branch']} is left in {repo}")
        log(f"[worktree-error] worktree directory missing at {root}")
        return
    # --ignored=matching: a file git ignores is listed too (a review's t/REVIEW.md where t/* is
    # ignored), an ignored directory as one entry (.venv/), never walked
    st = _git(root, "status", "--porcelain", "-z", "--ignored=matching")
    hd = _git(root, "rev-parse", "HEAD")
    if st.returncode != 0 or hd.returncode != 0:
        # git cannot read the tree (a corrupted .git pointer, a broken mount): both calls
        # print nothing, so "" != base would call it changed and the note would send the user
        # to two commands that fail. The tree exists and nothing is removed; record only that
        # (review 3.9D, F2).
        failed = st if st.returncode != 0 else hd
        err = " ".join(failed.stderr.split()) or f"exit {failed.returncode}"  # one line
        wt.update(
            kept=True,
            note=(f"git could not read the worktree at {root} ({err}); it is left in place "
                  f"on branch {wt['branch']} in {repo}; nothing was removed"),
        )
        log(f"[worktree-error] git could not read the worktree: {err}")
        return
    changes, lost = _status(st.stdout)
    head = hd.stdout.strip()
    changed = changes or head != wt["base"]
    if not changed:
        # a clean status at the base commit: the diff against the base is empty, so the file
        # list is known to be empty whatever the removal below does
        _set_files(wt, [])
        if lost:
            # the tree is removed only when nothing in it would be lost: files git ignores are
            # outside the diff, so they keep the tree and the note is the only place naming them
            wt.update(kept=True, note=(
                f"no changes git tracks, but the worktree is kept: it holds {_named(lost)} that git "
                f"ignores and removing it would lose. It is left at {root} on branch {wt['branch']}; "
                f"when done: `git worktree remove --force {root}` and `git -C {repo} branch -D {wt['branch']}`."))
            return
        # each step's return code is read: "removed" is said only when git removed it
        rm = _git(repo, "worktree", "remove", "--force", root)
        if rm.returncode != 0:
            # the branch is checked out in the tree that is still there: it stays too
            failed = f"git worktree remove failed: {rm.stderr.strip()}"
            wt.update(kept=True, note=f"no changes, but the worktree was not removed ({failed}); "
                                      f"it is left at {root} on branch {wt['branch']}")
            log(f"[worktree-error] {failed}")
            return
        br = _git(repo, "branch", "-D", wt["branch"])
        if br.returncode != 0:
            failed = f"git branch -D failed: {br.stderr.strip()}"
            wt.update(kept=True, note=f"no changes; the worktree was removed but its branch was not "
                                      f"({failed}): branch {wt['branch']} is left in {repo}")
            log(f"[worktree-error] {failed}")
            return
        wt.update(kept=False, note="no changes; worktree removed")
        return
    # the diffstat and the file list (what the record's diff_files shows: every path the job
    # changed against the base, shell writes included; the diffstat cuts long paths to ".../")
    # come from tree's one copy-index reader, so the tree's own index is never touched.
    # A read that failed or hung is named in the note and a line; the tree is kept either way.
    problem = None
    try:
        names, (stat,) = tree.tree_diff(root, wt["base"], scratch_dir, ("--stat",))
    except (tree.DiffUnread, subprocess.TimeoutExpired, OSError) as e:
        problem = f"{e if isinstance(e, tree.DiffUnread) else _stopped(e)}: no diffstat or file list was taken"
        log(f"[worktree-error] {problem}")
    else:
        _set_files(wt, names)
        wt["diffstat"] = stat.strip()
    wt.update(
        kept=True,
        note=(
            f"Changes left in worktree {root} on branch {wt['branch']}. "
            f"Review with: git -C {root} status --short && git -C {root} diff {wt['base']}  "
            "(uncommitted work; status also lists files git has not tracked yet) — "
            f"then merge/cherry-pick or `git worktree remove --force {root}`."
            + (f" It also holds {_named(lost)} that git ignores, which status and the diff do not show."
               if lost else "")
            + (f" {problem}." if problem else "")
        ),
    )


# ---------------- main entry ----------------

def _ended_after_result(session: Session, started_at: float | None, what: str) -> str | None:
    """The error a timeout or cancel writes when the session had already reported a result:
    one sentence keeping what happened (when, its error if the result was one, what held it
    open), so the record never reads as work that did not finish. None with no result. The
    session's own fields, read directly since 7.9b (they were the live record's, reached by
    the flush; the session holds them from the harness's assignments)."""
    if session._result_at is None:
        return None
    at = round(session._result_at - (started_at or session._result_at))
    err = f" ({session.error[:200].rstrip(': ')})" if session.error else ""  # "error_max_turns:" reads as the subtype
    held = (f"was still held open by {background_tasks_named(list(session._tasks.values()))}"
            if session._tasks else "was still running")
    return f"the session reported a result at {at} s{err} and {held} when {what} ended it"


async def _make_worktree_shielded(session: Session, cwd: str) -> dict[str, Any]:
    """make_worktree in a thread, safe against a cancel (review of 1.7, finding 2).

    A cancel cannot stop the thread: git goes on to create the tree and branch. So the thread's
    future is shielded, and on a cancel this waits for it (absorbing further cancels; the wait is
    bounded by the git calls), records the tree on the session so the ending removes it, and
    then re-raises the cancel. Every cancel that arrived during the step is counted (the task's
    cancelling() delta, as _to_the_end counts the finish step's) and named in a [cancel] line
    before the re-raise: the [worktree] line is written only after the shield returns, so without
    it a job cancelled during worktree creation had an empty transcript (story 1.9a row 3).

    The cancel path assigns ``session.worktree`` and ``session.run_cwd`` WITHOUT a changed():
    today's shape — the ending's ``end`` carries them to the live record (7.9b), and the tree
    must not reach a row before it is finished. ``cwd`` is the grant's job fact: the tree is
    made from the job's directory, wherever the run moves afterwards."""
    task = asyncio.current_task()
    started = task.cancelling() if task is not None else 0
    made = asyncio.ensure_future(asyncio.to_thread(make_worktree, session.id, cwd, session.worktree))
    try:
        return await asyncio.shield(made)
    except asyncio.CancelledError:
        while not made.done():
            try:
                await asyncio.wait([made])
            except asyncio.CancelledError:
                pass
        absorbed = (task.cancelling() if task is not None else 0) - started
        if absorbed:
            session.log_safe(
                f"[cancel] {absorbed} cancel(s) arrived during the job's worktree step; "
                "the tree was finished and removed",
            )
        if not made.cancelled() and made.exception() is None:
            session.worktree = made.result()
            # the in-process record must answer run_cwd the way the row does: derive reads
            # worktree.path, so leaving run_cwd at the original cwd made the same job
            # report two different values depending on the reader (review of 3.9B, finding B3)
            session.run_cwd = session.worktree["path"]
        elif not made.cancelled():
            # the cancel wins (the job is `cancelled`), but the thread's own error is not
            # dropped without a word (DeepSeek review of 6005f94)
            e = made.exception()
            session.log_safe(f"[worktree-error] {type(e).__name__}: {e}")
        raise


async def run_job(grant: dict[str, Any], acts: Any) -> None:
    """Run one job's session and everything around it, given the grant and the hub's acts.

    ``acts`` is any object with ``report(events)``, ``async begin()``, ``async finish(diff)``
    and ``close(ending)``, already aimed at the job (server.py builds the four one-liners over
    ``Hub``; ``tests/sessions.py`` and ``monitor/smoke.py`` compose them from the hub bodies
    directly). Nothing here names a ``Job``, the store, the registry or the router (the
    boundary test holds the line): the start is ``begin``, the session's writes ride
    ``report``, the ending is ``end``/``finish``/``close`` in that order (spec design
    review 18).

    The ending never strands a job: whatever is cancelled, raises or fails between the end of
    the session and the last line here, the job reaches its done event and its terminal row.
    Today's shape is kept for that: the tail's awaits absorb cancels until their work is done
    (a second cancel_job lands here: both calls pass `if job.done` before either cancel is
    processed — DeepSeek review of 6005f94), and an exception from them is a transcript line,
    never propagated past the tail. ``close`` sets the done event and writes the row whatever
    the finish step did or failed to do (``hub/run.py``)."""
    spec = SessionSpec.from_grant(grant)
    background = grant["policy"]["background"]
    # the session's wall clock and timeout, resolved at submit (the background value rode to
    # submit with them; run_job resolved them against the config and set job._background_tasks
    # here until 7.7c)
    session_timeout = grant["timeout_s"]
    # the harness works on this Session, not on the live record: it is built from the grant
    # alone (7.9b — the run directory and any earlier tree arrive in the grant's job entry)
    session = Session.from_grant(grant, report=acts.report)
    status = "failed"
    started_at = None
    try:
        # the first statement inside the try, so a cancel landing in begin's metrics read
        # still runs the finally, or the job stays `running` for good (review of 1.7,
        # finding 3); begin writes the status and answers the started_at this wording reads
        started_at = (await acts.begin())["started_at"]
        # Epic 6.4: the job's own harness, recorded at its creation. Inside the try (the
        # 6.3+6.4 review): a row naming a harness this install lacks fails here and still
        # settles (and, since 7.9b, costs one metrics read first — design review 18)
        harness = harnesses.get(grant["job"]["harness"])
        if grant["job"]["isolation"] == "worktree":
            # to_thread: these are blocking git calls (story 1.7 item 7). subprocess.run would
            # stall the event loop that carries this server's heartbeat and the shim's serving;
            # the git calls touch no thread-bound connection.
            session.worktree = await _make_worktree_shielded(session, grant["job"]["cwd"])
            session.run_cwd = session.worktree["path"]
            # the tree and the run directory to the live record and the row, as the runner's
            # own changed() did: another server's job_status sees the tree before the first
            # message (review of 1.5b, finding 5)
            session.changed()
            session.log_text(
                f"[worktree] {session.worktree['root']} branch={session.worktree['branch']}"
                + (" (recreated at base; the previous tree had been removed)" if session.worktree.get("recreated") else "")
            )

        # the [start] line, from the grant's facts (7.7c): same text as the resolution and the
        # run set used to print — endpoint, url, relay, model, window and its source, the
        # background the job runs with, the caller's effort, the sampler label submit computed
        session.log_text(
            f"[start] endpoint={grant['endpoint']} ({grant['endpoint_url']}) via shim {grant['relay_url']} "
            f"model={grant['served_model']} context={grant['context'] or '?'} ({grant['context_source'] or 'unknown'}) cwd={session.run_cwd}"
            f" background_tasks={'on' if background else 'off'}"
            + (f" effort={grant['policy']['effort']}" if grant["policy"]["effort"] is not None else "")
            + (f" sampling={grant['sampling_label']}" if grant["sampling_label"] else "")
        )
        # the session's own clock, for the blocking waits' cap rule (jobs.held_at_cap): armed
        # here, after the preamble, so it starts later than a run_agent wait's clock does; the
        # hub computes the deadline on its clock when the event arrives (design review 9, 18)
        session.clock(session_timeout)
        # Epic 6.3: the session itself is the harness's (harnesses/); everything around it
        # (the worktree, the clock, the status, the finish) is every harness's.
        await asyncio.wait_for(harness.run(session, spec), timeout=session_timeout)
        # the status follows what the session left behind, read directly (7.9b): the ending
        # call below carries both to the live record, where the flush used to
        status = "failed" if session.error else "succeeded"
        if status == "succeeded" and session.result is None:
            session.error = "session ended without a result message"
            status = "failed"
    except asyncio.TimeoutError:
        status = "timeout"
        session.error = (_ended_after_result(session, started_at, f"the timeout of {session_timeout} s")
                         or f"exceeded timeout of {session_timeout}s")
    except asyncio.CancelledError:
        status = "cancelled"
        session.error = _ended_after_result(session, started_at, "a cancel") or "cancelled"
    except Exception as e:  # noqa: BLE001
        status = "failed"
        session.error = f"{type(e).__name__}: {e}"
        session.log_text(f"[error] {session.error}")
    finally:
        # The tail ALWAYS runs: a job whose finally stops early stays `running` in its row,
        # its worktree unfinished, and every waiter runs to its timeout. So the finally's
        # awaits absorb cancels until their work is done, and an exception from them is a
        # transcript line, never propagated past the tail.
        # The ending's call first, before anything suspends (design review 18): the assigned
        # state (OpenCode's finish above all) and the runner's decision — status, the
        # session's error, finished_at — to the live record's memory. Not the row: the row
        # turns terminal at close, and hub/waits.py reads that order.
        # close carries the decision again (race review of 7.9b, D1): the last act alone
        # ends the job, so a lost ending call costs the state that rode beside it and no more.
        finished_at = time.time()
        try:
            session.end(status, finished_at)
        except Exception as e:  # noqa: BLE001 -- a failed ending send is a line, never a second failure
            session.log_safe(f"[end-error] {type(e).__name__}: {e}")
        await _to_the_end(session, _finish(session, grant, acts), "finish")
        # close: the worktree's final record, then the transcript row, the done event and the
        # row write, in the order named at the top. It never raises; the guard here is the
        # same belt the end's is (design review 18: the done event is set whatever fails).
        try:
            acts.close({"worktree": session.worktree, "status": status,
                        "error": session.error, "finished_at": finished_at})
        except Exception as e:  # noqa: BLE001
            session.log_safe(f"[close-error] {type(e).__name__}: {e}")
        # retention prune: moved out of run_job with 7.7c (it read the config, which the job
        # side may not); the hub's tick does it now (hub/tick.py, spec design review 5)


async def _to_the_end(session: Session, aw: Any, what: str) -> None:
    """Await `aw` to completion whatever happens to the caller: a cancel is absorbed (the work
    goes on in its task or thread and is waited for, like _make_worktree_shielded), and any
    exception or absorbed cancel is a transcript line. Never raises."""
    fut = asyncio.ensure_future(aw)
    # Count the task's cancel requests (cancelling(), 3.11+), not the CancelledErrors this loop
    # sees: two back-to-back Task.cancel() calls fold into one delivery, so the except-based
    # count under-reported — two concurrent cancel_job calls during a step printed 1 (and with
    # both deliveries landing before the step, 0) (story 1.9 item 4, DeepSeek probe).
    task = asyncio.current_task()
    started = task.cancelling() if task is not None else 0
    while not fut.done():
        try:
            await asyncio.wait([fut])  # wait() never cancels fut, unlike await fut
        except asyncio.CancelledError:
            pass
    absorbed = (task.cancelling() if task is not None else 0) - started
    if absorbed:
        session.log_safe(f"[cancel] {absorbed} cancel(s) arrived during the job's {what} step; it ran to the end")
    if fut.cancelled():
        session.log_safe(f"[{what}-error] cancelled")
    elif fut.exception() is not None:
        e = fut.exception()
        session.log_safe(f"[{what}-error] {type(e).__name__}: {e}")


async def _diff_for_gates(session: Session, grant: dict[str, Any]) -> dict[str, Any] | None:
    """The job's diff facts for the gates: one of the four shapes design review 18 names for
    ``finish(job_id, diff)`` — None when the job has no tree, otherwise ``tree.diff_facts``
    (unread, names with the text, or names with the size alone). In a thread as the read
    always was (blocking git, story 1.7 item 7) and guarded like the other steps of _finish:
    an exception is a transcript line and unread facts, never a failed finish. The read moved
    ahead of the metrics one (design review 18's named consequence): the counters are the
    server's, and the diff is a few git calls on the tree the session just left."""
    if not (grant["job"]["isolation"] == "worktree" and session.worktree):
        return None
    try:
        return await asyncio.to_thread(tree.diff_facts, session.worktree, session.log_dir)
    except Exception as e:  # noqa: BLE001 -- evidence never fails the job (design §9)
        session.log_safe(f"[feedback-error] diff: {type(e).__name__}: {e}")
        return {"unread": True}


async def _finish(session: Session, grant: dict[str, Any], acts: Any) -> None:
    """The finally's work before the tail: the diff facts to the hub's finish (its half: the
    metrics delta, the gates and their lines), then the worktree — so the tree's lines follow
    the gates' lines as they always did, and the tree is finished only after the diff that
    judges it was read. Each step is guarded on its own so one failure never skips the next:
    the hub's ``finish`` never raises, and the guard here is for the call that carries it."""
    diff = await _diff_for_gates(session, grant)
    try:
        await acts.finish(diff)
    except Exception as e:  # noqa: BLE001 -- the tree is still finished (race review of 7.9b, N4)
        session.log_safe(f"[finish-error] {type(e).__name__}: {e}")
    try:
        await asyncio.to_thread(finish_worktree, session.worktree, session.log_dir, session.log_text)
    except Exception as e:  # noqa: BLE001
        session.log_safe(f"[worktree-error] {e}")
