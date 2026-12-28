"""The brief's pointer read (Epic 7, story 7.10a; spec design review 19, "Small moves"): a
pointer brief ("cat `<path>` and follow it") replaced by the file's text, and the refusal when
that file cannot be read. The read happens with the job's cwd — the hub never touches the file
system with one — so it belongs to the front and to the router's tools alike, in one shared
module; ``router/decision.py`` re-exports both names for the importers that still name them
there.

Standard library only, importing nothing from the package, so both sides may import it, as
``tree.py`` is."""

import os
import pathlib
import re

# a pointer brief ("cat <path> and follow it"): the path is the run of non-space after cat
_POINTER = re.compile(r"^\s*cat\s+(\S+)")


class BriefUnresolved(Exception):
    """A pointer brief whose file is missing or unreadable: router-design §14 refuses the job
    entirely."""

    def __init__(self, path, message: str):
        super().__init__(message)
        self.path = str(path)

    def to_dict(self) -> dict:
        return {"error": "brief_unresolved", "message": str(self), "path": self.path}


def _clean_pointer_path(raw: str) -> str:
    """The path out of a pointer line, as people actually type it: wrapped in backticks or
    quotes, trailed by the punctuation of the sentence it was written in ("cat `briefs/
    job.md`, and follow it"), and ``~/`` for home. The quote strip and the punctuation strip
    feed each other (a comma sits outside the closing backtick), so they run together until
    the text stops shrinking; home is expanded last, on what is left."""
    path = raw
    while True:
        trimmed = path.rstrip(",.;:")
        if len(trimmed) >= 2 and trimmed[0] == trimmed[-1] and trimmed[0] in "`\"'":
            trimmed = trimmed[1:-1]
        if trimmed == path:
            break
        path = trimmed
    return os.path.expanduser(path)


def resolve_brief(task: str, cwd: str) -> str:
    """A pointer brief ("cat `<path>` and follow it", the pointer on its first non-empty line,
    at most three non-empty lines total) is replaced by the file's text — the spike: pointer
    text as stored drops d3 from 85% to 65%. The record keeps the pointer itself as ``task``.
    The path survives being wrapped in backticks or quotes, trailed by sentence punctuation,
    and being written with ``~/`` (``_clean_pointer_path``). Relative paths read against
    ``cwd``; a missing, unreadable or undecodable file is BriefUnresolved.
    Any other brief is returned unchanged (a long brief that happens to open with "cat " is
    prose, not a pointer)."""
    lines = [line for line in task.splitlines() if line.strip()]
    if lines and len(lines) <= 3:
        match = _POINTER.match(lines[0])
        if match:
            path = pathlib.Path(_clean_pointer_path(match.group(1)))
            if not path.is_absolute():
                path = pathlib.Path(cwd) / path
            try:
                return path.read_text()
            except (OSError, UnicodeDecodeError) as e:  # not text is as unreadable as not there
                raise BriefUnresolved(
                    path,
                    f"the pointer brief names {path}, which cannot be read "
                    f"({getattr(e, 'strerror', None) or type(e).__name__})",
                ) from e
    return task
