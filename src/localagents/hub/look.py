"""The look-before-dispatch rule (story R2): what a fleet listing showed, and the short form
derived from it. The hub's state and its check live here, on the hub side; the front passes
plain data and holds no look of its own."""

from __future__ import annotations

import math
from dataclasses import dataclass

# How long a listing stays good for `run_agent` (15 minutes).
LOOK_VALID_S = 900


def real_and_down(view: dict) -> tuple[list[tuple[str, dict]], list[str]]:
    """The real endpoints that are up (with their entries, in config order) and the names of the
    real endpoints that are not, in one walk. Both the short listing and the remembered look
    start here, so they cannot disagree about what 'real and up' means."""
    up: list[tuple[str, dict]] = []
    down: list[str] = []
    for name, entry in (view.get("endpoints") or {}).items():
        if not isinstance(entry, dict) or entry.get("router"):
            continue
        if entry.get("up"):
            up.append((name, entry))
        else:
            down.append(name)
    return up, down


@dataclass
class Look:
    """The hub's last fleet listing: when it happened and the `[endpoint, served id]` pairs it
    showed up. Only a successful view replaces it."""

    at: float
    seen: list[list[str]]


def seen_in(view: dict) -> list[list[str]]:
    """The `[endpoint, served id]` pairs of a full view's real endpoints that are up, in config
    and served-id order — the same walk as the short listing's models."""
    up, _ = real_and_down(view)
    return [[name, served] for name, entry in up for served in (entry.get("models") or [])]


def covers(look: Look | None, endpoint: str, served_id: str, now: float) -> bool:
    """Whether `look` is a valid, fresh look (at most ``LOOK_VALID_S`` old, never from the
    future) containing the pair. Anything else — no look, a malformed look, a backwards clock —
    is false: a look that cannot be checked is no look."""
    if not isinstance(look, Look):
        return False
    try:
        at, seen = look.at, look.seen
        if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
            return False
        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
            return False
        if now < at or now - at > LOOK_VALID_S:
            return False
        return [endpoint, served_id] in seen
    except (AttributeError, TypeError, ValueError):
        return False
