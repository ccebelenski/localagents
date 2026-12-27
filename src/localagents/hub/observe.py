"""The hub's view of a session's requests, read through the relay (story 7.8a, spec design
review 17: "the relay's observer is the hub's").

``install`` is called wherever ``wait_turn`` builds a grant (hub/turn.py): a new observer for
the job's harness, nothing for a harness that has none. The relay calls the installed observer
for each parsed request body it forwards, and stops once the job is done (shim.py) — the job
ends the observer, where the harness used to remove it with its process. The count and its
``[compact]`` line are then written on the hub side, and an OpenCode session never sends
``compactions`` (7.8b).

``CompactionCounter`` and ``CHECKPOINT`` moved here from harnesses/opencode.py (Epic 6.7),
unchanged."""

from __future__ import annotations

import hashlib
from typing import Any

from ..harnesses import opencode
from ..jobs import Job

CHECKPOINT = "<conversation-checkpoint>"


class CompactionCounter:
    """The shim's request hook (6.6 ``Job._on_request``): each NEW checkpoint the session sends is
    one compaction (OpenCode opens every request after a compaction with the same
    ``<conversation-checkpoint>`` until the next one replaces it; tests/fixtures/opencode/wire/
    compaction-signature.json)."""

    def __init__(self, job: Job):
        self.job = job
        self.last: str | None = None

    def __call__(self, path: str, body: dict[str, Any]) -> None:
        for m in body.get("messages") or []:
            if not isinstance(m, dict) or m.get("role") != "user":
                continue
            content = m.get("content")
            text = content if isinstance(content, str) else "".join(
                b.get("text", "") for b in content or [] if isinstance(b, dict))
            if text.startswith(CHECKPOINT):
                digest = hashlib.sha256(text.encode()).hexdigest()
                if digest != self.last:
                    self.last = digest
                    self.job.compactions += 1
                    self.job.log_text(f"[compact] #{self.job.compactions} (a new conversation checkpoint)")
            return  # only the first user message can open with the checkpoint


# harness name -> the observer the hub installs for it. The OpenCode name is the module's own
# constant (harnesses/opencode.py NAME), never a retyped string.
OBSERVERS = {opencode.NAME: CompactionCounter}


def install(job: Job) -> None:
    """Put the job's request observer on the live record: a new one for a harness that has an
    observer, None for one that does not (the state the field starts in, said here so a
    re-install replaces the old observer rather than keeping it). Called by ``wait_turn`` on
    both granted paths, where the grant is built."""
    factory = OBSERVERS.get(job.harness)
    job._on_request = factory(job) if factory is not None else None
