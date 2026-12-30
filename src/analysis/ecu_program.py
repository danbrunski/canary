"""Which ECM program a whole image holds, and how its decode applies to it (W12.E4).

The profile's files (``ecu_application_model.yaml``, ``rom_map.yaml``) describe the
UpRev-patched program. CANary's own ROM is Nissan's code without that patch: every RAM
variable and every function the model traces is where it was, and only the tuning tables
sit elsewhere (their factory flash addresses, copied to CANary's RAM window at start-up).
So its decode is the file's, less the patch. :func:`program_view` makes it, for an image
whose program :func:`~src.analysis.canary_program.factory_program` has just checked
against the recorded hash. A caller reads the image through the view and never asks which
ROM it is.

Any other image gets the profile's own files unchanged, and
:func:`~src.analysis.ecu_application.check_image` says what is wrong with it.

The tables CANary's ROM runs can differ from the ones in its flash. What a session records
about that (``ram_tables.jsonl``) is a whole RAM window, and :func:`with_ram_tables` puts
one back where the program reads its tables from flash, so an analysis can read "the
image the ECM was running" as it reads any other.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from src.analysis.canary_program import (
    CanaryProgram,
    ProgramBuildError,
    factory_program,
    maps_of,
    programs_under,
)
from src.analysis.ecu_application import ApplicationModel, Node, program_sha256
from src.analysis.ram_tables import table_id
from src.analysis.rom_image import read_calibration_id
from src.analysis.rom_map import RomMap
from src.refusal import ReasonedRefusal
from src.storage.ram_table_record import RanTables, ran_with_the_engine

#: Why a session on this program has no known tables, or not the flashed ones.
RAM_TABLES_CHANGED = "ram_tables_changed"
RAM_TABLES_UNKNOWN = "ram_tables_unknown"
RAM_TABLES_UNRECORDED = "ram_tables_unrecorded"
_NOBODY_KNOWS = "what the ECM ran then is not known: it stopped, or a change to it broke off"
FLASHED_TABLES_DIFFER = "flashed_tables_differ"


class RanTablesError(ReasonedRefusal, ValueError):
    """What tables a session ran is not known, or is not what the image holds."""


@dataclass(frozen=True)
class ProgramView:
    """The decode of one image: which model and map describe it."""

    model: ApplicationModel
    rom_map: RomMap
    #: The recipe, when the image is CANary's own ROM; ``None`` for the profile's program.
    canary: CanaryProgram | None = None

    def slot(self, slot: int | None) -> int | None:
        """The map slot the ECM reads, given the one the profile declares: none, in a
        program that has no map slots."""
        return None if self.rom_map.map_slots is None else slot


def _own_rom(
    image: bytes, rom_map: RomMap, programs: Sequence[CanaryProgram]
) -> tuple[RomMap, CanaryProgram] | None:
    """The map and recipe of the CANary ROM ``image`` is; ``None`` for any other image,
    and for one that reports our calibration id over code that is not ours."""
    for program in programs:
        value = program.calibration.calibration_id.value
        for own in maps_of(rom_map, [program])[1:]:
            if read_calibration_id(image, own) != value:
                continue
            try:
                factory_program(image, program)
            except ProgramBuildError:
                return None
            return own, program
    return None


def map_in(image: bytes, rom_map: RomMap, programs: Sequence[CanaryProgram]) -> RomMap:
    """The map that reads ``image``: ``rom_map`` (the profile's), or that of the CANary ROM
    it is. A map says which images it is for, so the caller's own check refuses the rest."""
    own = _own_rom(image, rom_map, programs)
    return rom_map if own is None else own[0]


def program_view(
    image: bytes, rom_map: RomMap, model: ApplicationModel, programs: Sequence[CanaryProgram]
) -> ProgramView:
    """How ``rom_map`` and ``model`` (the profile's) apply to ``image``. Unknown code gets
    them as they are, and is refused by them."""
    own = _own_rom(image, rom_map, programs)
    if own is None:
        return ProgramView(model, rom_map)
    return ProgramView(without_the_patch(image, model, rom_map, own[1]), own[0], own[1])


def profile_program_view(
    image: bytes, profile_dir: Path, rom_map: RomMap, model: ApplicationModel
) -> ProgramView:
    """:func:`program_view` with the CANary programs the profile's platforms carry."""
    return program_view(image, rom_map, model, programs_under(Path(profile_dir).parent))


def running_identity(image: bytes, model: ApplicationModel) -> ApplicationModel:
    """``model`` identified by the program ``image`` holds. Only for an image whose
    program :func:`~src.analysis.canary_program.factory_program` has just checked: the
    model was decoded from the tuned ROM, whose program differs from it only in that
    tuner's patch."""
    program = model.program
    markers = [
        m.model_copy(
            update={"bytes": image[m.offset : m.offset + len(bytes.fromhex(m.bytes))].hex()}
        )
        for m in program.patch.markers
    ]
    identity = program.identity.model_copy(update={"sha256": program_sha256(image, model)})
    patch = program.patch.model_copy(update={"markers": markers})
    return model.model_copy(
        update={"program": program.model_copy(update={"identity": identity, "patch": patch})}
    )


def without_the_patch(
    image: bytes, model: ApplicationModel, rom_map: RomMap, program: CanaryProgram
) -> ApplicationModel:
    """``model`` for CANary's own ROM: the patch's state machine is not in it, and its
    table copy is CANary's receiver, run once at every start."""
    patched = [r for r in rom_map.regions if r.added_by_uprev]

    def of_the_patch(node: Node) -> bool:
        return any(r.start <= node.function <= r.end for r in patched)

    gone = {n.id for n in model.nodes if of_the_patch(n) and n.kind != "copy"}
    nodes = []
    for node in model.nodes:
        if node.id in gone:
            continue
        update: dict[str, object] = {"depends_on": [d for d in node.depends_on if d not in gone]}
        if of_the_patch(node):
            update |= {
                "function": program.receiver.code,
                "reads": [],
                "outside_schedule": "CANary's receiver, once at every start.",
                "assumption": (
                    "The live RAM tables are the ones in flash, or the ones the session "
                    "records CANary put there."
                ),
            }
        nodes.append(node.model_copy(update=update))
    ran = running_identity(image, model)
    ids = program.calibration.calibration_id
    own = ran.program.model_copy(
        update={
            "id": f"nissan-{ids.value}",
            "calibration_id": ids.value,
            "patch": ran.program.patch.model_copy(update={"name": "canary_receiver"}),
            "images": [],
        }
    )
    return ran.model_copy(update={"program": own, "nodes": nodes})


# ------------------------------------------------------------ the tables that ran


def _homes(view: ProgramView) -> list[tuple[int, int, int]]:
    """``(offset in the live window, flash address, size)`` of each live table."""
    assert view.canary is not None
    homes = view.canary.homes
    sizes = {t.offset: t.size for t in view.rom_map.tables if t.offset is not None}
    return [(t.offset, homes[t.id][0], sizes[homes[t.id][0]]) for t in view.canary.receiver.tables]


def flashed_window(image: bytes, view: ProgramView) -> bytes:
    """The live window as the ECM fills it from ``image`` at a start."""
    assert view.canary is not None
    window = bytearray(b"\xff" * view.canary.receiver.size)
    for offset, home, size in _homes(view):
        window[offset : offset + size] = image[home : home + size]
    return bytes(window)


def with_ram_tables(image: bytes, view: ProgramView, window: bytes) -> bytes:
    """``image`` with the tables of a live ``window`` where the program loads them from: in
    memory, for reading. It is not a ROM (its checksums are stale), and no caller stores,
    exports or returns it."""
    out = bytearray(image)
    for offset, home, size in _homes(view):
        out[home : home + size] = window[offset : offset + size]
    return bytes(out)


def image_that_ran(image: bytes, view: ProgramView, ran: RanTables | None) -> bytes:
    """``image`` with the tables the ECM ran over ``ran``, or a refusal: never the flashed
    tables in place of ones that are different or not known.

    Only CANary's ROM is recorded in every session, so only there is a missing record a
    refusal. On the profile's own program a table changed in RAM is refused, and so is a
    change that broke off; no record is what every drive before RAM changes has."""
    if view.canary is None:
        if ran is not None and not ran.known:
            raise RanTablesError(RAM_TABLES_UNKNOWN, _NOBODY_KNOWS)
        if ran is not None and ran.changed:
            raise RanTablesError(
                RAM_TABLES_CHANGED,
                f"the ECM ran {ran.table_id}, not the flashed {ran.flashed_table_id}, and the "
                "image holds the flashed tables",
            )
        return image
    if ran is None:
        raise RanTablesError(
            RAM_TABLES_UNRECORDED,
            "the session does not say which tables this ECM ran, and CANary can change them "
            "without a flash",
        )
    if ran.window is None or ran.flashed_table_id is None:
        raise RanTablesError(RAM_TABLES_UNKNOWN, _NOBODY_KNOWS)
    flashed = table_id(flashed_window(image, view))
    if ran.flashed_table_id != flashed or len(ran.window) != view.canary.receiver.size:
        raise RanTablesError(
            FLASHED_TABLES_DIFFER,
            f"the ECM had {ran.flashed_table_id} in flash and this image holds {flashed}: it "
            "is not the image that ran",
        )
    return with_ram_tables(image, view, ran.window) if ran.changed else image


def session_image(image: bytes, view: ProgramView, session: Path) -> bytes:
    """The one image a whole session ran (:func:`image_that_ran`); refused when its tables
    changed on the way, for an analysis that reads one set of tables."""
    flash_is_all = view.canary is None  # of a stopped ECM: only CANary's ROM is read again
    ran = ran_with_the_engine(session, restart_loads_flash=lambda _at: flash_is_all)
    if not ran:
        return image_that_ran(image, view, None)
    images = {image_that_ran(image, view, r) for r in ran}
    if len(images) > 1:
        raise RanTablesError(
            RAM_TABLES_CHANGED,
            "the tables changed during the session: "
            + ", ".join(dict.fromkeys(str(r.table_id) for r in ran)),
        )
    return images.pop()


__all__ = [
    "FLASHED_TABLES_DIFFER",
    "RAM_TABLES_CHANGED",
    "RAM_TABLES_UNKNOWN",
    "RAM_TABLES_UNRECORDED",
    "ProgramView",
    "RanTablesError",
    "flashed_window",
    "image_that_ran",
    "map_in",
    "profile_program_view",
    "program_view",
    "running_identity",
    "session_image",
    "with_ram_tables",
    "without_the_patch",
]
