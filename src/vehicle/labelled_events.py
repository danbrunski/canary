"""Real events on the vehicle, labelled as intervals with provenance (A02.7).

A detector's recall on *real* events needs the events written down as data a
harness can score against, not as prose in a drive log. Each entry is an
interval with the evidence that places it, and a ``kind`` that says what a
detector firing inside it means:

* ``fault`` — something was wrong with the vehicle. A detection here is a
  catch; the only kind that counts toward fault recall.
* ``novelty`` — the vehicle was fine but outside what the models learned
  (an altitude trip, a cleared fuel-trim table relearning). Firing here is
  expected and is reported separately; it is never counted as a fault catch.
* ``intervention`` — the vehicle itself changed (a flash, a hardware mod).
  ``corpus_boundary`` intervals split evaluation folds so no fold mixes sides.

Flashes are not duplicated here: :func:`load_labelled_events` derives one
``intervention`` per revision in the vehicle's ``tune_revisions.yaml`` (the
first entry is the factory floor, not a flash), so the flash registry stays
the single source of truth for flash times.

**Corpus boundaries.** The hand-written ``corpus_boundary`` entries of the
file are what :func:`labelled_boundaries` returns, dated: the points where the
vehicle's "normal" changed. No model may be trained across one
(:func:`src.models.evaluation_corpus.refuse_corpus_across_boundary`).
:func:`latest_corpus_boundary` adds the vehicle ledger's boundaries, for the
``--since-boundary`` flag. Flashes are not among the labelled ones: a flash
changes a calibration, and each trainer has its own rule for that.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator

from src.config import CanaryConfig
from src.strict_model import StrictModel
from src.timefmt import as_utc
from src.vehicle.profiles import profile_dir, scoped_config_for_tooling
from src.vehicle.tune_revisions import TuneRevisionRegistry
from src.vehicle.vehicle_ledger import VehicleLedgerStore
from src.yaml_load import load_yaml

LabelKind = Literal["fault", "novelty", "intervention"]

#: How the interval's end was placed. ``measured``: the data shows the state
#: ending there. ``last_observation``: the state was still present in the last
#: session available; the true end is later. ``approximate``: dated from a
#: record without a time of day.
EndBasis = Literal["measured", "last_observation", "approximate"]

#: Label file name inside a vehicle's data directory (``data/<profile>/``).
LABELLED_EVENTS_FILENAME = "labelled_events.yaml"


class LabelledEvent(StrictModel):
    """One real event as a closed interval ``[start, end]`` in UTC."""

    id: str = Field(min_length=1)
    kind: LabelKind
    title: str = Field(min_length=1)
    start: datetime
    end: datetime
    end_basis: EndBasis
    #: Where the interval comes from — a file, a measurement, a ledger entry.
    #: Required: an unsourced label is a claim nobody can re-check.
    provenance: str = Field(min_length=1)
    #: Does "normal" change here? Folds never mix drives across a boundary.
    corpus_boundary: bool = False
    affected_channels: list[str] = Field(default_factory=list)
    notes: str = ""

    @field_validator("start", "end")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        return as_utc(value)

    @model_validator(mode="after")
    def _ordered(self) -> LabelledEvent:
        if self.end < self.start:
            raise ValueError(f"event {self.id!r}: end {self.end} precedes start {self.start}")
        return self


class LabelledEventRegistry(StrictModel):
    schema_version: Literal[1] = 1
    events: list[LabelledEvent] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> LabelledEventRegistry:
        ids = [event.id for event in self.events]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"duplicate labelled event ids: {duplicates}")
        return self

    def of_kind(self, kind: LabelKind) -> list[LabelledEvent]:
        return [event for event in self.events if event.kind == kind]

    def boundaries(self) -> list[datetime]:
        """Start times of every corpus boundary, oldest first."""
        return sorted(event.start for event in self.events if event.corpus_boundary)


def flash_events(registry: TuneRevisionRegistry, *, sources: Sequence[Path]) -> list[LabelledEvent]:
    """One ``intervention`` per flashed revision (all but the factory floor).

    ``sources`` are the registry files the history was read from (the tracked
    and operational ones, merged — R05.17), cited in each event's provenance.
    """
    source = " + ".join(str(path) for path in sources) or "tune revision registry"
    events: list[LabelledEvent] = []
    for revision in registry.revisions[1:]:
        events.append(
            LabelledEvent(
                id=f"flash-{revision.revision}",
                kind="intervention",
                title=f"ECU flash: {revision.revision}",
                start=revision.flashed_at,
                end=revision.flashed_at,
                end_basis="measured",
                provenance=f"{source} (revision {revision.revision})",
                corpus_boundary=True,
                notes=revision.notes.strip(),
            )
        )
    return events


def load_labelled_events(
    path: Path,
    *,
    tune_registry: TuneRevisionRegistry | None = None,
    tune_sources: Sequence[Path] = (),
) -> LabelledEventRegistry:
    """Labels from ``path`` plus a flash per tune revision, oldest first.

    ``tune_registry`` is the flash history already read — normally
    :func:`src.vehicle.profiles.active_registry`, which merges the tracked and
    operational registries (R05.17); taking a single path let a caller read
    only one of them. ``tune_sources`` names the files it came from.

    A missing label file yields only the derived flashes (an empty registry
    when there is no tune registry either) — "no labels recorded" is a fact
    about the vehicle, not an error.
    """
    events: list[LabelledEvent] = []
    if path.exists():
        events.extend(LabelledEventRegistry.model_validate(load_yaml(path.read_text())).events)
    if tune_registry is not None:
        events.extend(flash_events(tune_registry, sources=tune_sources))
    return LabelledEventRegistry(events=sorted(events, key=lambda event: event.start))


@dataclass(frozen=True)
class CorpusBoundary:
    """A moment the vehicle's "normal" changed, and the record that says so."""

    id: str
    title: str
    #: Sessions from this moment on are on the new side.
    at: datetime
    #: The file it is recorded in.
    source: Path

    def __str__(self) -> str:
        return f"{self.id} ({self.at.date().isoformat()}, {self.source.name}: {self.title})"


def labelled_events_path(config: CanaryConfig) -> Path:
    """The label file of the vehicle ``config`` serves. An unscoped config is
    scoped to its default profile first, so it can never read as "no labels"."""
    return profile_dir(scoped_config_for_tooling(config, None)) / LABELLED_EVENTS_FILENAME


def labelled_boundaries(config: CanaryConfig) -> list[CorpusBoundary]:
    """The vehicle's labelled corpus boundaries, oldest first.

    Empty when the vehicle has no label file or marks no boundary in it. The
    derived flashes are not included (see the module docstring).
    """
    path = labelled_events_path(config)
    return [
        CorpusBoundary(event.id, event.title, event.start, path)
        for event in load_labelled_events(path).events
        if event.corpus_boundary
    ]


def latest_corpus_boundary(
    config: CanaryConfig, *, ledger: VehicleLedgerStore | None = None
) -> CorpusBoundary | None:
    """The latest boundary in the labelled events *or* the vehicle ledger.

    Reading only the ledger made ``--since-boundary`` do nothing on a laptop,
    whose ledger has no boundary, and keep two engines on the Pi, whose latest
    ledger boundary is older than the engine's. A ledger event has a date and no
    time: it counts from the start of that day, UTC. ``ledger`` defaults to the
    one ``config`` names. ``None``: neither records a boundary.
    """
    scoped = scoped_config_for_tooling(config, None)
    found = labelled_boundaries(scoped)
    store = ledger if ledger is not None else VehicleLedgerStore(scoped.daemon.vehicle_ledger)
    event = store.latest_boundary()
    if event is not None:
        start_of_day = datetime.combine(event.occurred_at, time.min, tzinfo=UTC)
        found.append(CorpusBoundary(event.id, event.title, start_of_day, store.path))
    return max(found, key=lambda boundary: boundary.at, default=None)


__all__ = [
    "LABELLED_EVENTS_FILENAME",
    "CorpusBoundary",
    "EndBasis",
    "LabelKind",
    "LabelledEvent",
    "LabelledEventRegistry",
    "flash_events",
    "labelled_boundaries",
    "labelled_events_path",
    "latest_corpus_boundary",
    "load_labelled_events",
]
