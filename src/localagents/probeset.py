"""The probe set itself: the manifest's required fields, the ``Probe`` and ``ProbeSet`` shapes
and the loader that validates a manifest (calibration-set spec §8, §11 "Loader").

Story 7.10e build 3 moved these out of ``router/calibrate.py`` so the runner could leave the
router package: the boundary test forbids a job-side module an import under
``localagents.router``, and the router's own MCP tool imports the runner. Standard library and
yaml only, like tree.py, brief.py and shared.py: both sides may read it, and it imports nothing
of the package. The sets still ship under ``router/sets/``; ``_default_set_path`` is the one
line that reaches into ``router`` from here, pinned by tests/test_probeset.py."""

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# calibration-set spec §8: every field a probe entry must carry. ``nominal_source`` and ``kind``
# are the manifest's optional fields; the rest are the spec's required ones.
MANIFEST_FIELDS = ("id", "tier", "source", "language", "labels", "source_difficulty", "brief",
                   "checker", "checker_proof", "nominal_s", "spread", "needs", "variant")
PROBE_KINDS = ("probe", "facts")


@dataclass
class Probe:
    """One manifest entry. ``brief_path`` and ``fixture_dir`` are resolved at load time;
    ``labels`` stays the manifest's mapping (``ProbeSet.labels`` merges the language)."""

    id: str
    tier: str
    brief_path: Path
    checker: str
    nominal_s: float
    labels: dict
    needs: list[str]
    source: dict
    licence: str
    language: str
    fixture_dir: Path
    kind: str = "probe"
    nominal_source: str = "measured"
    variant: object = None
    spread: dict = field(default_factory=dict)

    def brief_text(self) -> str:
        return self.brief_path.read_text()


@dataclass
class ProbeSet:
    """One tier's validated manifest. ``labels()`` is what ``scorecard.run_pass`` takes; a facts
    probe rides in it with empty labels and its nominal_s (final review, layout): it is a known
    probe whose output is the row's facts rather than a cell, so it earns no observations, and
    naming it keeps it out of the unlabelled count and lets its timing speak."""

    version: str
    reference_tps: float | None
    probes: list[Probe]
    path: Path

    def labels(self) -> dict:
        out = {}
        for probe in self.probes:
            if probe.kind == "facts":
                # no labels to merge: the language of a reading of the levers is not a cell
                out[probe.id] = {"labels": {}, "nominal_s": float(probe.nominal_s)}
                continue
            labels = dict(probe.labels)
            labels["language"] = probe.language
            out[probe.id] = {"labels": labels, "nominal_s": float(probe.nominal_s)}
        return out


# --- the loader (spec §8; spec §11 "Loader") ------------------------------------------------------


def _default_set_path() -> Path:
    return Path(__file__).resolve().parent / "router" / "sets" / "core.yaml"


def load_set(path=None) -> ProbeSet:
    """The manifest at ``path``, ``LOCALAGENTS_PROBE_SET`` or the package's ``sets/core.yaml``.
    ``brief`` and the fixture directory resolve against the manifest's own directory. A bad
    manifest is a ``ValueError`` naming the probe and the field it refuses."""
    p = Path(path) if path is not None else Path(
        os.environ.get("LOCALAGENTS_PROBE_SET") or _default_set_path())
    # resolve now so every derived path (brief, fixture directory, the ProbeSet's own path) is
    # absolute: the run dispatches with cwd inside the attempt directory, and a relative
    # manifest -- from --set or the env var -- would otherwise stop resolving mid-run
    p = p.expanduser().resolve()
    data = yaml.safe_load(p.read_text()) or {}
    for field_name in ("version", "probes"):
        if field_name not in data:
            raise ValueError(f"{p}: missing field {field_name!r}")
    version = str(data["version"])
    reference_tps = data.get("reference_tps")
    if reference_tps is not None:
        try:
            reference_tps = float(reference_tps)
        except (TypeError, ValueError):
            raise ValueError(f"{p}: reference_tps must be a number or null")
    probes: list[Probe] = []
    seen: set[str] = set()
    base = p.parent
    for entry in data.get("probes") or []:
        if not isinstance(entry, dict):
            raise ValueError(f"{p}: every probe entry must be a mapping")
        pid = entry.get("id") or "?"
        for field_name in MANIFEST_FIELDS:
            if field_name not in entry:
                raise ValueError(f"probe {pid!r}: missing field {field_name!r}")
        pid = str(entry["id"])
        if pid in seen:
            raise ValueError(f"probe {pid!r}: duplicate id")
        seen.add(pid)
        proof = entry["checker_proof"]
        if not (isinstance(proof, dict) and set(proof) == {"stub", "reference"}
                and proof.get("stub") == "fail" and proof.get("reference") == "pass"):
            raise ValueError(f"probe {pid!r}: checker_proof must be "
                             "{stub: fail, reference: pass}")
        kind = str(entry.get("kind") or "probe")
        if kind not in PROBE_KINDS:
            raise ValueError(f"probe {pid!r}: kind must be one of {', '.join(PROBE_KINDS)}")
        fixture_dir = base / "fixtures" / pid
        if not fixture_dir.is_dir():
            raise ValueError(f"probe {pid!r}: fixture directory {fixture_dir} does not exist")
        source = dict(entry["source"] or {})
        probes.append(Probe(
            id=pid,
            tier=str(entry["tier"]),
            brief_path=base / str(entry["brief"]),
            checker=str(entry["checker"]),
            nominal_s=float(entry["nominal_s"]),
            labels=dict(entry["labels"] or {}),
            needs=list(entry["needs"] or []),
            source=source,
            licence=str(source.get("licence", "")),
            language=str(entry["language"]),
            fixture_dir=fixture_dir,
            kind=kind,
            nominal_source=str(entry.get("nominal_source") or "measured"),
            variant=entry["variant"],
            spread=dict(entry["spread"] or {}),
        ))
    return ProbeSet(version, reference_tps, probes, p)
