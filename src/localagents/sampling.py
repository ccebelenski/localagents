"""Sampling parameters: the keys a caller or the config may set, the defaults table, the merge.

A job's sampler settings are written into every request its session sends (shim._apply_levers),
and a ``local_complete`` body gets them directly; the harnesses send none of their own beyond a
token cap, so without these the backend's defaults decide. Those are tuned on llama.cpp by its
launch flags, but Strata leaves them to the caller and greedy-decodes by default (live check
2026-11-23: three default calls, one sentence; ``temperature`` honoured).

Keys are an allow-list: llama.cpp, Strata and vLLM all accept an unknown key without a word
(live check, both APIs), so a misspelt one would silently do nothing. ``repetition_penalty`` is
vLLM's name and llama.cpp's is ``repeat_penalty``; the body carries both (``wire``), which every
backend takes, rather than a per-backend table.

Defaults live in a top-level ``sampling:`` block, keyed by endpoint name (or ``*``, every
endpoint) and then by served model (an exact id, an fnmatch glob, or ``*``)::

    sampling:
      ai1:
        "qwen3.8-*": {temperature: 0.6, top_p: 0.95, top_k: 20, min_p: 0.0}
      "*":
        "*": {temperature: 0.7}

models.yaml may carry one by hand; ``set_sampling`` writes models.local.yaml's, whose
(endpoint, model) entries replace the hand-written file's. For one job the entries that match
apply from the least specific to the most: by model first (``*``, then globs in file order,
then the exact id), the named endpoint over ``*`` at the same model rank; the call's own values
last. A call's ``None`` drops a default's key (the backend's own then).
"""

from __future__ import annotations

import fnmatch
import math
import sys
from typing import Any

# key: (low, high, whole number, low bound excluded); the bounds are each key's range on vLLM
# and llama.cpp, tight enough to catch a typo (70 for 0.7)
KEYS: dict[str, tuple[float, float, bool, bool]] = {
    "temperature": (0.0, 2.0, False, False),
    "top_p": (0.0, 1.0, False, True),  # vLLM refuses 0
    "top_k": (-1, 1_000_000, True, False),  # -1 or 0: off (vLLM -1, llama.cpp 0)
    "min_p": (0.0, 1.0, False, False),
    "presence_penalty": (-2.0, 2.0, False, False),
    "frequency_penalty": (-2.0, 2.0, False, False),
    "repetition_penalty": (0.0, 2.0, False, True),  # 1.0 is off; vLLM refuses 0
    "seed": (0, 2**63 - 1, True, False),
}
ALIASES = {"repetition_penalty": ("repeat_penalty",)}


def check(params: Any, *, allow_none: bool = False) -> list[str]:
    """The problems with a sampling dict, one sentence each; [] when it is good. ``allow_none``:
    a call's ``None`` (drop the default's key) is a value; a default's is not."""
    if not isinstance(params, dict):
        return ["sampling must be an object of sampler settings"]
    errors = []
    for k, v in params.items():
        if k not in KEYS:
            errors.append(f"sampling: unknown key {k!r} (one of {', '.join(KEYS)})")
            continue
        if v is None and allow_none:
            continue
        low, high, whole, open_low = KEYS[k]
        number = not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
        if (not number or (whole and not float(v).is_integer()) or not low <= v <= high
                or (open_low and v == low)):
            kind = "a whole number" if whole else "a number"
            span = f"above {low} up to {high}" if open_low else f"from {low} to {high}"
            errors.append(f"sampling: {k} must be {kind} {span}, got {v!r}")
    return errors


def wire(params: dict[str, Any]) -> dict[str, Any]:
    """The body keys for a resolved sampling dict: each key, plus its other backends' names."""
    out = {}
    for k, v in params.items():
        out[k] = v
        for alias in ALIASES.get(k, ()):
            out[alias] = v
    return out


def read_table(raw_block: Any, local_block: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """The defaults table from models.yaml's block and models.local.yaml's, the sidecar's
    (endpoint, model) entries replacing the file's. A malformed entry is named on stderr and
    left out, never raised (the config is re-read on every call; one bad entry must not take
    every job down)."""
    table: dict[str, dict[str, dict[str, Any]]] = {}
    for source, block in (("models.yaml", raw_block), ("models.local.yaml", local_block)):
        if block is None:
            continue
        if not isinstance(block, dict):
            print(f"localagents: {source}: sampling: must map endpoint names to models, ignoring it",
                  file=sys.stderr)
            continue
        for ep, models in block.items():
            if not isinstance(models, dict):
                print(f"localagents: {source}: sampling: '{ep}' must map models to settings, ignoring it",
                      file=sys.stderr)
                continue
            for model, params in models.items():
                errors = check(params if params is not None else {})
                if errors:
                    print(f"localagents: {source}: sampling '{ep}' / '{model}': {'; '.join(errors)}; "
                          "ignoring the entry", file=sys.stderr)
                    continue
                table.setdefault(str(ep), {})[str(model)] = dict(params or {})
    return table


def _model_rank(pattern: str, served_id: str) -> int | None:
    """0 for ``*``, 1 for a matching glob, 2 for the exact id; None when it does not apply."""
    if pattern == served_id:
        return 2
    if pattern == "*":
        return 0
    if any(c in pattern for c in "*?[") and fnmatch.fnmatchcase(served_id, pattern):
        return 1
    return None


def defaults_for(table: dict[str, dict[str, dict[str, Any]]], endpoint: str, served_id: str) -> dict[str, Any]:
    """The configured defaults for one served model on one endpoint (the order is the module's)."""
    matches = []
    for ep_rank, ep_key in enumerate(("*", endpoint) if endpoint != "*" else ("*",)):
        for order, (pattern, params) in enumerate((table.get(ep_key) or {}).items()):
            rank = _model_rank(pattern, served_id)
            if rank is not None:
                matches.append(((rank, ep_rank, order), params))
    out: dict[str, Any] = {}
    for _key, params in sorted(matches, key=lambda m: m[0]):
        out.update(params)
    return out


def resolve(table: dict[str, dict[str, dict[str, Any]]], endpoint: str, served_id: str,
            call: dict[str, Any] | None) -> dict[str, Any]:
    """What a job on this endpoint and model sends: the defaults, then the call's values, a
    call's None dropping the key."""
    out = defaults_for(table, endpoint, served_id)
    for k, v in (call or {}).items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = v
    return out


def describe(params: dict[str, Any]) -> str:
    """``temperature=0.6,top_p=0.95`` for a transcript line."""
    return ",".join(f"{k}={v}" for k, v in params.items())
