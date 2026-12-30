"""Which calibration, program and table the target-phi twin reads (E04.2).

One resolver for both of the twin's paths, so the stored evaluation of a
session (the brain job, :mod:`src.control.brain_jobs`) and the live stream of
the same reads (:mod:`src.daemon.twin_live`) cannot disagree about which bytes
the ECM was reading:

* **Calibration.** A capture manifest that names its tune revision wins for the
  whole session (``capture_manifest``; a disagreeing flash history is flagged
  ``conflict``). Otherwise the flash history decides by acquisition time
  (``registry``): the revision in force when the session's first sample was
  read (:func:`~src.vehicle.tune_revisions.session_dated_at`), and a new
  segment at every flash instant after it. A session that spans a flash is
  therefore two segments, each evaluated on its own calibration's table -- on
  the stored path as a windowed evaluation, on the live path as a stream rebuilt
  at the flash instant.
* **Program.** The image's program from the application model, hashing the
  library image only when the model does not list it -- once per image
  (:func:`~src.control.brain_state.image_program`). The table loader is the
  only refusal: an image of another or an unidentified program refuses there
  (``wrong_program`` / ``program_unverified``) on both paths alike.
* **Slots.** The profile's default slot and every committed slot the identity
  reads can name, each with its own table or its own named refusal. A ROM of
  CANary's own has no map slots, so one table and no identity reads.
* **RAM tables.** A table can be changed in the ECM's RAM without a flash. The
  session's ``ram_tables.jsonl`` says when, so a change starts a segment too, and
  what it ran is what the table is read from: never the flashed table in its place.

Blocking (manifest, registry and profile reads, possibly one ROM hash): call it
off the event loop.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from src.analysis.ecu_application import ApplicationModel, load_application_model
from src.analysis.ecu_program import (
    RAM_TABLES_CHANGED,
    RAM_TABLES_UNKNOWN,
    RanTablesError,
    image_that_ran,
    profile_program_view,
)
from src.analysis.rom_image import sha256_hex
from src.analysis.rom_trace import ViewerDefinition, load_viewer_definition
from src.analysis.target_phi import (
    ResolvedTable,
    TwinDefinition,
    TwinRefusalError,
    load_twin_definition,
    resolve_table,
    table_from_calibration,
)
from src.config import CanaryConfig
from src.control.brain_state import ImageProgram, image_program
from src.control.rom_library import RomLibrary, RomNotFoundError
from src.signals.afr import load_afr_calibration
from src.storage.capture_manifest import read_capture_manifest
from src.storage.ram_table_record import FLASHED, RanTables, ran_tables, with_ran
from src.storage.session_files import session_footer_span
from src.timefmt import assume_utc
from src.vehicle.profiles import active_registry, profile_dir
from src.vehicle.tune_revisions import TuneRevisionRegistry, session_dated_at

__all__ = [
    "IdentitySegment",
    "TwinIdentity",
    "TwinResolver",
    "candidate_slots",
    "segment_names",
    "session_last_read",
    "twin_tables",
]

CalibrationSource = Literal["capture_manifest", "registry", "unknown"]


@dataclass(frozen=True)
class TwinIdentity:
    """The calibration and program a stretch of data ran under."""

    calibration: str | None
    image_sha256: str | None
    source: CalibrationSource
    conflict: bool
    program_status: str
    program_id: str | None
    #: False for a program without map slots (CANary's own ROM).
    map_slots: bool = True
    #: What the session records the ECM ran. Kept when it bears on the table: always on
    #: CANary's ROM (``None``: nothing recorded), and on another once it was changed.
    ran: RanTables | None = field(default=None, repr=False)

    @property
    def tune(self) -> str | None:
        """The tune that ran, for a record of it: ``calibration`` (what was flashed), its
        name with tables changed in RAM, or ``None`` when nobody knows which ran."""
        if self.calibration is None or self.ran is None or self.ran.state == FLASHED:
            return self.calibration
        return with_ran(self.calibration, self.ran.state) if self.ran.known else None

    def key(self) -> tuple[str | None, str | None]:
        return (self.calibration, self.image_sha256)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "calibration": self.tune,
            "image_sha256": self.image_sha256,
            "source": self.source,
            "conflict": self.conflict,
            "program_status": self.program_status,
            "program_id": self.program_id,
        }
        if not self.map_slots or self.ran is not None:
            ran = self.ran
            out["ram_tables"] = {
                "table_id": None if ran is None else ran.table_id,
                "flashed_table_id": None if ran is None else ran.flashed_table_id,
            }
        return out


@dataclass(frozen=True)
class IdentitySegment:
    """``[start, end)`` acquisition seconds (``None``: open) under one identity."""

    start: float | None
    end: float | None
    identity: TwinIdentity

    def contains(self, t: float) -> bool:
        return (self.start is None or t >= self.start) and (self.end is None or t < self.end)

    def window(self) -> tuple[float | None, float | None] | None:
        return None if self.start is None and self.end is None else (self.start, self.end)

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.start, "end": self.end, **self.identity.to_dict()}


def candidate_slots(
    definition: TwinDefinition, identity: TwinIdentity | None = None
) -> list[int | None]:
    """The default slot first, then every committed slot; ``[None]`` when the
    ``identity``'s program has no map slots."""
    if identity is not None and not identity.map_slots:
        return [None]
    rules = definition.map_identity
    default = rules.default_slot.slot
    committed = range(rules.active_map.committed_min, rules.active_map.committed_max + 1)
    return [default, *(s for s in committed if s != default)]


def segment_names(segments: Sequence[IdentitySegment]) -> list[str | None]:
    """What tells a session's segments apart in their records: nothing when there is one,
    else each one's calibration and any RAM tables that replaced the flashed ones. A name
    used before in the session gets a number."""
    if len(segments) == 1:
        return [None]
    names: list[str | None] = []
    for segment in segments:
        ran = segment.identity.ran
        name = segment.identity.calibration or "unknown"
        if ran is not None and ran.state != FLASHED:
            name = with_ran(name, ran.table_id or "ram-unknown")
        again = sum(1 for n in names if n is not None and n.partition("#")[0] == name)
        names.append(f"{name}#{again + 1}" if again else name)
    return names


def twin_tables(
    config: CanaryConfig,
    *,
    revision: str | None,
    image_sha256: str | None,
    definition: TwinDefinition | None = None,
    viewer: ViewerDefinition | None = None,
    model: tuple[ApplicationModel, str] | None = None,
    ran: RanTables | None = None,
) -> Callable[[int | None], ResolvedTable]:
    """``slot -> table`` for one calibration: the W08 library image when held,
    else the transcribed table; refusals by name (:class:`TwinRefusalError`).
    ``ran`` is what the session records the ECM ran: tables changed in RAM are read in
    place of the image's, or refused (:func:`~src.analysis.ecu_program.image_that_ran`)."""
    pdir = profile_dir(config)
    if definition is None:
        definition, _sha = load_twin_definition(pdir)
    viewer = viewer if viewer is not None else load_viewer_definition(pdir)
    model = model if model is not None else load_application_model(pdir)
    library = RomLibrary(
        config.daemon.rom_library_dir, profile_dir=pdir, registry=lambda: active_registry(config)
    )
    chosen = definition

    def table_for_slot(slot: int | None) -> ResolvedTable:
        if revision is None:
            raise TwinRefusalError(
                "revision_unknown", "neither the capture manifest nor the flash history names it"
            )
        if image_sha256 is None:
            raise TwinRefusalError(
                "image_unknown", f"the flash history records no plain-image hash for {revision!r}"
            )
        try:
            image = library.image(image_sha256)
        except RomNotFoundError:
            image = None
        if image is not None:
            view = profile_program_view(image, pdir, library.rom_map(), model[0])
            as_flashed = resolve_table(
                image,
                view.rom_map,
                chosen,
                viewer=viewer,
                application_model=(view.model, model[1]),
                expected_sha256=image_sha256,
                slot=slot,
            )
            try:
                running = image_that_ran(image, view, ran)
            except RanTablesError as exc:
                raise TwinRefusalError(exc.reason, exc.message) from exc
            if running is image:
                return as_flashed
            assert ran is not None
            flashed = as_flashed.revision
            in_ram = resolve_table(
                running,
                view.rom_map,
                chosen,
                viewer=viewer,
                application_model=(view.model, model[1]),
                expected_sha256=sha256_hex(running),
                slot=slot,
            )
            return replace(
                in_ram,
                image_sha256=image_sha256,
                revision=None if flashed is None else with_ran(flashed, ran.state),
                ram_table_id=ran.table_id,
            )
        if ran is not None and not ran.known:
            raise TwinRefusalError(RAM_TABLES_UNKNOWN, "what the ECM ran then is not known")
        if ran is not None and ran.changed:
            raise TwinRefusalError(
                RAM_TABLES_CHANGED,
                f"the ECM ran {ran.table_id}, and the image it was changed from is not in "
                "the ROM library",
            )
        return table_from_calibration(
            load_afr_calibration(config.daemon.afr_calibration),
            chosen,
            viewer=viewer,
            application_model=model,
            revision=revision,
            image_sha256=image_sha256,
            slot=slot,
        )

    return table_for_slot


def _epoch(moment: datetime) -> float:
    return assume_utc(moment).timestamp()


class TwinResolver:
    """Identity segments and slot tables for one vehicle, cached per image
    (a ROM is hashed at most once per image) and per (identity, slot)."""

    def __init__(self, config: CanaryConfig) -> None:
        self.config = config
        pdir = profile_dir(config)
        self.definition, self.definition_sha256 = load_twin_definition(pdir)
        self._model = load_application_model(pdir)
        self._viewer = load_viewer_definition(pdir)
        self._programs: dict[str, ImageProgram] = {}
        self._dated_cache: dict[Path, datetime] = {}
        self._tables: dict[
            tuple[str | None, str | None, RanTables | None, int | None],
            ResolvedTable | TwinRefusalError,
        ] = {}

    # -- identity ------------------------------------------------------------

    def _identity(
        self,
        registry: TuneRevisionRegistry | None,
        revision: str | None,
        source: CalibrationSource,
        conflict: bool,
    ) -> TwinIdentity:
        entry = (
            next((r for r in registry.revisions if r.revision == revision), None)
            if registry is not None and revision is not None
            else None
        )
        image = entry.image_sha256 if entry is not None else None
        if image is None:
            program = ImageProgram("no_image" if revision else "no_revision")
        else:
            if image not in self._programs:
                self._programs[image] = image_program(self.config, self._model[0], image)
            program = self._programs[image]
        return TwinIdentity(
            revision,
            image,
            source,
            conflict,
            program.status,
            program.program_id,
            program.map_slots,
        )

    def segments(
        self,
        session: Path | None,
        *,
        first_read: float | None,
        until: float | None = None,
    ) -> list[IdentitySegment]:
        """The identity segments of ``session`` (a directory, or ``None`` for a
        stream with no session on disk), dated by its first stored sample, else
        by ``first_read`` (acquisition seconds). ``until`` drops segments that
        would start after it: a finished session's last sample (the stored
        path), so a flash after the session is no segment of it. A live
        stream leaves it open: a later flash instant is a bound it will cross.
        A change of the tables in RAM bounds a segment as a flash does."""
        registry = active_registry(self.config)
        manifest = read_capture_manifest(session) if session is not None else None
        named = None if manifest is None else manifest.tune_revision

        def restart_loads_flash(at: float) -> bool:
            return registry is not None and registry.restart_loads_flash(at, revision=named)

        ran = (
            []
            if session is None
            else ran_tables(session, restart_loads_flash=restart_loads_flash, live=until is None)
        )
        return [
            piece
            for segment in self._flashed(session, first_read=first_read, until=until)
            for piece in _by_tables(segment, ran, until)
        ]

    def _flashed(
        self, session: Path | None, *, first_read: float | None, until: float | None
    ) -> list[IdentitySegment]:
        """:meth:`segments` by the flash history alone."""
        registry = active_registry(self.config)
        manifest = read_capture_manifest(session) if session is not None else None
        dated = self._dated(session)
        if dated is None and first_read is not None:
            dated = datetime.fromtimestamp(first_read, UTC)
        found = registry.at(dated) if registry is not None and dated is not None else None
        inferred = None if found is None else found.revision
        explicit = None if manifest is None else manifest.tune_revision
        if explicit is not None:
            conflict = inferred is not None and inferred != explicit
            return [
                IdentitySegment(
                    None, None, self._identity(registry, explicit, "capture_manifest", conflict)
                )
            ]
        if registry is None or dated is None:
            return [IdentitySegment(None, None, self._identity(registry, None, "unknown", False))]
        instants = [
            _epoch(r.flashed_at)
            for r in registry.revisions
            if _epoch(r.flashed_at) > _epoch(dated)
            and (until is None or _epoch(r.flashed_at) <= until)
        ]
        bounds: list[float | None] = [None, *instants]
        out = []
        for i, start in enumerate(bounds):
            end = bounds[i + 1] if i + 1 < len(bounds) else None
            at = dated if start is None else datetime.fromtimestamp(start, UTC)
            revision = registry.at(at)
            name = None if revision is None else revision.revision
            out.append(
                IdentitySegment(
                    start,
                    end,
                    self._identity(registry, name, "registry" if name else "unknown", False),
                )
            )
        return out

    def _dated(self, session: Path | None) -> datetime | None:
        """The session's first stored sample, read once per session: it never
        changes, and a live recheck must not re-read Parquet every minute."""
        if session is None:
            return None
        if session not in self._dated_cache:
            found = session_dated_at(session) if session.is_dir() else None
            if found is None:
                return None  # a recording with no chunk yet: ask again next time
            self._dated_cache[session] = found
        return self._dated_cache[session]

    # -- tables ----------------------------------------------------------------

    def table(self, identity: TwinIdentity, slot: int | None) -> ResolvedTable:
        """The table the ECM reads in ``slot`` under ``identity``, or the named
        refusal (cached, so a refused slot is not re-resolved per segment)."""
        key = (identity.calibration, identity.image_sha256, identity.ran, slot)
        if key not in self._tables:
            tables = twin_tables(
                self.config,
                revision=identity.calibration,
                image_sha256=identity.image_sha256,
                definition=self.definition,
                viewer=self._viewer,
                model=self._model,
                ran=identity.ran,
            )
            try:
                self._tables[key] = tables(slot)
            except TwinRefusalError as exc:
                self._tables[key] = exc
        found = self._tables[key]
        if isinstance(found, TwinRefusalError):
            raise found
        return found


def _by_tables(
    segment: IdentitySegment, ran: Sequence[RanTables], until: float | None
) -> list[IdentitySegment]:
    """``segment`` cut where the tables the ECM ran changed. On a program whose tables
    come from flash, only a stretch that ran others is told apart."""
    identity = segment.identity
    out: list[IdentitySegment] = []
    for each in ran:
        start = max((t for t in (segment.start, each.start) if t is not None), default=None)
        end = min((t for t in (segment.end, each.end) if t is not None), default=None)
        if start is not None and (
            (end is not None and start >= end) or (until is not None and start > until)
        ):
            continue
        bears = each.changed or not each.known or not identity.map_slots
        found = replace(
            identity, ran=replace(each, start=None, end=None) if bears else identity.ran
        )
        if out and out[-1].identity == found:
            out[-1] = replace(out[-1], end=end)
        else:
            out.append(IdentitySegment(start, end, found))
    return out or [segment]


def session_last_read(session: Path) -> float | None:
    """A finished session's last stored sample (its parquet footers), seconds."""
    span = session_footer_span(session)
    if span.last is None:
        return None
    stamp = span.last if isinstance(span.last, datetime) else datetime.fromisoformat(str(span.last))
    return _epoch(stamp)
