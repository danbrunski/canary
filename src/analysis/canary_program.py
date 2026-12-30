"""Build CANary's own ROM: Nissan's factory program with the truck's calibration (W12).

The truck runs an image whose program carries another tuner's patch. This makes one
that doesn't: the program comes from a read of an unpatched ECM, the calibration
sector from the image the truck runs, and the tables that image keeps in a map slot go
back to the addresses the factory program reads them from. The slot sector is blank.

:func:`build_image` is the only way to make one, and it refuses rather than guesses:

* a factory image whose boot blocks or program are not byte for byte the recorded ones;
* a tuned image whose program has a moved table pointer the recipe does not cover, so a
  forgotten table cannot quietly fall back to a stale factory copy;
* a calibration that is another kind of vehicle's (``required_bytes``).

Pure: bytes in, bytes out. Nothing here is a flash; that is W10, with its own rules.
"""

from __future__ import annotations

import hashlib
import itertools
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from src.analysis.ecm_receiver import EMPTY_ENTRY, ReceiverCode, ReceiverSpec, add_receiver
from src.analysis.ram_tables import RamTables
from src.analysis.rom_image import read_calibration_id
from src.analysis.rom_map import RomMap, load_rom_map
from src.analysis.rom_targets import Checksums
from src.refusal import ReasonedRefusal
from src.strict_model import FrozenStrictModel
from src.yaml_load import load_yaml_model

CANARY_PROGRAM_FILE = "canary_program.yaml"

IMAGE_SIZE = 0x100000
#: The boot blocks, and the program: everything between the calibration sector and
#: the map-slot sector.
BOOT = range(0x000000, 0x008000)
PROGRAM = range(0x020000, 0x0E0000)
SLOT_SIZE = 0x800
_BLANK = 0xFFFFFFFF


class ProgramBuildError(ReasonedRefusal, ValueError):
    """An image that will not be built, and why."""


class FactoryProgram(FrozenStrictModel):
    boot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    program_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence: str = Field(min_length=1)


class RequiredByte(FrozenStrictModel):
    address: int
    value: int = Field(ge=0, le=0xFF)
    why: str = Field(min_length=1)


class CalibrationEdit(FrozenStrictModel):
    """One factory calibration byte changed on purpose. ``was`` is checked first."""

    address: int
    was: int = Field(ge=0, le=0xFF)
    value: int = Field(ge=0, le=0xFF)
    why: str = Field(min_length=1)


class CalibrationId(FrozenStrictModel):
    """The id the image reports: every stored copy, and what each held before."""

    addresses: list[int] = Field(min_length=1)
    was: str = Field(pattern=r"^[0-9A-Z]{11}$")
    value: str = Field(pattern=r"^[0-9A-Z]{11}$")

    @model_validator(mode="after")
    def _is_new(self) -> CalibrationId:
        if self.value == self.was:
            raise ValueError("the image needs an id of its own: its tables are elsewhere")
        return self


class Calibration(FrozenStrictModel):
    start: int
    end: int
    calibration_id: CalibrationId
    required_bytes: list[RequiredByte] = Field(min_length=1)
    edits: list[CalibrationEdit] = Field(default_factory=list)

    @model_validator(mode="after")
    def _between_boot_and_program(self) -> Calibration:
        if self.start != BOOT.stop or self.end != PROGRAM.start - 1:
            raise ValueError("the calibration is the whole sector between boot and program")
        named = [b.address for b in self.required_bytes] + [e.address for e in self.edits]
        named += self.calibration_id.addresses
        for address in named:
            if not self.start <= address <= self.end:
                raise ValueError(f"0x{address:06X} is outside the calibration")
        return self


class SlotTable(FrozenStrictModel):
    id: str = Field(min_length=1)
    slot_offset: int = Field(ge=0)
    size: int = Field(gt=0)
    #: Every address the factory program reads this table from.
    factory: list[int] = Field(min_length=1)


class CanaryProgram(FrozenStrictModel):
    schema_version: Literal[1]
    factory_program: FactoryProgram
    calibration: Calibration
    slot: int
    slot_ram: int
    tables: list[SlotTable] = Field(min_length=1)
    receiver: ReceiverSpec

    @model_validator(mode="after")
    def _tables_do_not_collide(self) -> CanaryProgram:
        if self.slot < PROGRAM.stop:
            raise ValueError("the slot must be above the program")
        homes = sorted((at, at + t.size, t.id) for t in self.tables for at in t.factory)
        slots = sorted((t.slot_offset, t.slot_offset + t.size, t.id) for t in self.tables)
        for kind, spans in (("factory", homes), ("slot", slots)):
            for (_, end, first), (start, _, second) in zip(spans, spans[1:], strict=False):
                if start < end:
                    raise ValueError(f"{kind} copies of {first} and {second} overlap")
        if homes[0][0] < self.calibration.start or homes[-1][1] - 1 > self.calibration.end:
            raise ValueError("a factory table lies outside the calibration")
        for edit in self.calibration.edits:
            if any(start <= edit.address < end for start, end, _ in homes):
                raise ValueError(f"0x{edit.address:06X} belongs to a restored table")
        listed = {t.id for t in self.tables}
        for table in self.receiver.tables:
            if (table.id in listed) == (table.factory is not None):
                raise ValueError(
                    f"{table.id} needs its flash address in one place: the recipe's tables, or "
                    "the receiver's own entry when no map slot holds it"
                )
            if table.factory is not None and not (
                self.calibration.start <= table.factory <= self.calibration.end
            ):
                raise ValueError(f"{table.id} lies outside the calibration")
        if slots[-1][1] > SLOT_SIZE:
            raise ValueError("a table runs past the end of the slot")
        return self

    @property
    def homes(self) -> dict[str, list[int]]:
        """Every flash address the factory program reads each table from."""
        single = {t.id: [t.factory] for t in self.receiver.tables if t.factory is not None}
        return {t.id: t.factory for t in self.tables} | single


def load_canary_program(path: Path) -> CanaryProgram:
    return load_yaml_model(path, CanaryProgram).model


@dataclass(frozen=True)
class MovedPointer:
    """One program word that reads a table in flash in the factory program and from
    RAM in the tuned one."""

    at: int
    factory: int
    slot_offset: int


@dataclass(frozen=True)
class BuiltImage:
    image: bytes
    sha256: str
    #: Program bytes that differ from the tuned image: the other tuner's patch, gone.
    changed_program_bytes: int
    #: Table id -> bytes its factory copies changed by when the live table went back.
    restored: dict[str, int]
    pointers_checked: int

    def summary(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "changed_program_bytes": self.changed_program_bytes,
            "restored": self.restored,
            "pointers_checked": self.pointers_checked,
        }


def _digest(image: bytes | bytearray, span: range) -> str:
    return hashlib.sha256(image[span.start : span.stop]).hexdigest()


def moved_pointers(factory: bytes, tuned: bytes, spec: CanaryProgram) -> list[MovedPointer]:
    """Every factory program word the tuned image points into its RAM slot, with where
    it pointed before. Words the factory left blank are the patch's own code, which
    this image does not carry."""
    window = range(spec.slot_ram, spec.slot_ram + SLOT_SIZE)
    found = []
    for at in range(PROGRAM.start, PROGRAM.stop, 4):
        was, now = (struct.unpack_from(">I", image, at)[0] for image in (factory, tuned))
        if was not in (now, _BLANK) and now in window:
            found.append(MovedPointer(at, was, now - spec.slot_ram))
    return found


def _check_factory(factory: bytes, spec: CanaryProgram) -> None:
    if len(factory) != IMAGE_SIZE:
        raise ProgramBuildError("wrong_size", f"the factory image is {len(factory)} bytes")
    for what, span, expected in (
        ("boot blocks", BOOT, spec.factory_program.boot_sha256),
        ("program", PROGRAM, spec.factory_program.program_sha256),
    ):
        if _digest(factory, span) != expected:
            raise ProgramBuildError(
                "not_the_factory_program",
                f"its {what} are not the ones this recipe was written for",
            )


def factory_program(image: bytes, spec: CanaryProgram) -> bytes:
    """An image with Nissan's unpatched program, from ``image``: itself, or a ROM of
    CANary's own with the receiver taken out again. Either way the program is checked
    against the recorded hashes, so a wrong guess here is a refusal and never a build."""
    cal_id = spec.calibration.calibration_id
    ours = len(image) == IMAGE_SIZE and all(
        image[at : at + len(cal_id.value)] == cal_id.value.encode("ascii")
        for at in cal_id.addresses
    )
    if not ours:
        _check_factory(image, spec)
        return image
    receiver, homes = spec.receiver, spec.homes
    out = bytearray(image)
    out[receiver.config : PROGRAM.stop] = b"\xff" * (PROGRAM.stop - receiver.config)
    struct.pack_into(">I", out, receiver.start_up_hook.address, receiver.start_up_hook.was)
    out[receiver.service.map_byte] = 0xFF
    out[receiver.service.entry : receiver.service.entry + len(EMPTY_ENTRY)] = EMPTY_ENTRY
    # A table with two factory copies: which one a word named is not recorded, so the
    # hash says.
    pointers = [(at, homes[table.id]) for table in receiver.tables for at in table.pointers]
    for choice in itertools.product(*(where for _, where in pointers)):
        for (at, _), home in zip(pointers, choice, strict=True):
            struct.pack_into(">I", out, at, home)
        if _digest(out, PROGRAM) == spec.factory_program.program_sha256:
            break
    _check_factory(bytes(out), spec)
    return bytes(out)


def _check_tuned(factory: bytes, tuned: bytes, spec: CanaryProgram, checksums: Checksums) -> None:
    if len(tuned) != IMAGE_SIZE:
        raise ProgramBuildError("wrong_size", f"the tuned image is {len(tuned)} bytes")
    try:
        checksums.verify(tuned)
    except ValueError as exc:
        raise ProgramBuildError("tuned_checksum", str(exc)) from exc
    if tuned[: BOOT.stop] != factory[: BOOT.stop]:
        raise ProgramBuildError("different_boot", "the two images' boot blocks differ")
    for byte in spec.calibration.required_bytes:
        if tuned[byte.address] != byte.value:
            raise ProgramBuildError(
                "wrong_calibration",
                f"0x{byte.address:06X} is 0x{tuned[byte.address]:02X}, not "
                f"0x{byte.value:02X}: {byte.why}",
            )
    cal_id = spec.calibration.calibration_id
    for at in cal_id.addresses:
        if tuned[at : at + len(cal_id.was)] != cal_id.was.encode("ascii"):
            raise ProgramBuildError(
                "wrong_calibration", f"0x{at:06X} does not hold the id {cal_id.was}"
            )
    for edit in spec.calibration.edits:
        if tuned[edit.address] not in (edit.was, edit.value):
            raise ProgramBuildError(
                "unexpected_value",
                f"0x{edit.address:06X} is {tuned[edit.address]}, not {edit.was}: {edit.why}",
            )


def _check_covered(pointers: list[MovedPointer], spec: CanaryProgram) -> None:
    if not pointers:
        raise ProgramBuildError(
            "no_slot_tables", "the tuned image's program reads no table from its map slot"
        )
    homes = {(at, t.slot_offset) for t in spec.tables for at in t.factory}
    for pointer in pointers:
        if (pointer.factory, pointer.slot_offset) not in homes:
            raise ProgramBuildError(
                "uncovered_table",
                f"the word at 0x{pointer.at:06X} moved from 0x{pointer.factory:06X} to slot "
                f"offset 0x{pointer.slot_offset:03X}, which the recipe does not list",
            )


def build_image(
    factory: bytes, tuned: bytes, spec: CanaryProgram, checksums: Checksums
) -> BuiltImage:
    """The factory program running the tuned image's calibration and slot tables."""
    _check_factory(factory, spec)
    _check_tuned(factory, tuned, spec, checksums)
    pointers = moved_pointers(factory, tuned, spec)
    _check_covered(pointers, spec)

    image = bytearray(factory)
    cal = slice(spec.calibration.start, spec.calibration.end + 1)
    image[cal] = tuned[cal]
    restored = {}
    for table in spec.tables:
        start = spec.slot + table.slot_offset
        live = tuned[start : start + table.size]
        restored[table.id] = 0
        for at in table.factory:
            old = image[at : at + table.size]
            restored[table.id] += sum(a != b for a, b in zip(old, live, strict=True))
            image[at : at + table.size] = live
    for edit in spec.calibration.edits:
        image[edit.address] = edit.value
    cal_id = spec.calibration.calibration_id
    for at in cal_id.addresses:
        image[at : at + len(cal_id.value)] = cal_id.value.encode("ascii")
    built = checksums.write(bytes(image)).rom
    return BuiltImage(
        image=built,
        sha256=hashlib.sha256(built).hexdigest(),
        changed_program_bytes=sum(built[a] != tuned[a] for a in PROGRAM),
        restored=restored,
        pointers_checked=len(pointers),
    )


def with_receiver(  # noqa: PLR0913
    base: bytes,
    spec: CanaryProgram,
    checksums: Checksums,
    *,
    limits: RamTables,
    rom_map: RomMap,
    code: ReceiverCode,
) -> bytes:
    """A :func:`build_image` result with CANary's RAM-table receiver in it."""
    return checksums.write(add_receiver(base, spec.receiver, spec.homes, limits, rom_map, code)).rom


def with_current_receiver(  # noqa: PLR0913
    image: bytes,
    spec: CanaryProgram,
    checksums: Checksums,
    *,
    limits: RamTables,
    rom_map: RomMap,
    code: ReceiverCode,
) -> bytes:
    """A CANary ROM with the receiver this CANary has, and its own calibration.

    A table with two factory copies is read from the first alone, so an edit reached only
    that one; the others follow it here.
    """
    base = bytearray(factory_program(image, spec))
    for table in spec.tables:
        first = base[table.factory[0] : table.factory[0] + table.size]
        for at in table.factory[1:]:
            base[at : at + table.size] = first
    return with_receiver(bytes(base), spec, checksums, limits=limits, rom_map=rom_map, code=code)


def canary_rom_map(tuned: RomMap, spec: CanaryProgram) -> RomMap:
    """The map of CANary's ROM, from the map of the tuned ROM it is built from.

    The two images differ only where :func:`build_image` and :func:`with_receiver` say, so
    the map does too: each slot table moves to the calibration address the program reads
    it from, the slots and UpRev's own regions go, and the receiver is a region. A slot
    table the recipe has no factory address for is left out rather than guessed at.
    """
    if spec.calibration.calibration_id.was not in tuned.calibration_ids:
        raise ProgramBuildError(
            "wrong_calibration",
            f"the map describes {tuned.calibration_ids}, not {spec.calibration.calibration_id.was}",
        )
    selector = tuned.map_selector
    live = {
        at: spec.receiver.live + table.offset
        for table in spec.receiver.tables
        for at in table.pointers
    }
    if selector is None or live.get(selector.offset) != selector.canary_pointer:
        raise ProgramBuildError(
            "selector_disagrees",
            "the map's canary_pointer is not where the receiver puts the table the map "
            "selector names, so an ECM running this ROM could not be recognized",
        )
    fields = tuned.model_dump()
    fields["calibration_ids"] = [spec.calibration.calibration_id.value]
    fields["map_slots"] = None
    fields["regions"] = [r for r in fields["regions"] if not r["added_by_uprev"]] + [
        {
            "name": "CANary's RAM-table receiver",
            "start": spec.receiver.config,
            "end": PROGRAM.stop - 1,
            "kind": "application",
            "confidence": "verified",
            "added_by_uprev": False,
            "evidence": "firmware/ecm-ram-tables, placed by canary_program.yaml.",
        }
    ]
    fields["regions"] = _without_covered(fields["regions"])
    fields["tables"] = _tables_at_home(tuned, spec)
    return RomMap.model_validate(fields)


def program_files_under(profiles_root: Path) -> list[tuple[Path, CanaryProgram]]:
    """Every recipe for a ROM of CANary's own, among the platforms' shared files."""
    return [
        (path, load_canary_program(path))
        for path in sorted(profiles_root.glob(f"platforms/*/{CANARY_PROGRAM_FILE}"))
    ]


def programs_under(profiles_root: Path) -> list[CanaryProgram]:
    return [program for _, program in program_files_under(profiles_root)]


def maps_of(rom_map: RomMap, programs: Sequence[CanaryProgram]) -> list[RomMap]:
    """A vehicle's own map, then the map of each CANary ROM built from its tune: the same
    vehicle with other code in it, reporting another calibration id."""
    return [
        rom_map,
        *(
            canary_rom_map(rom_map, program)
            for program in programs
            if program.calibration.calibration_id.was in rom_map.calibration_ids
        ),
    ]


def map_of_image(image: bytes, profile_dir: Path) -> RomMap:
    """Which of a vehicle's maps reads ``image``; its own when none names the image's
    calibration, so the caller's own check says what is wrong with it."""
    own, *others = maps_of(load_rom_map(profile_dir), programs_under(profile_dir.parent))
    return next(
        (m for m in others if read_calibration_id(image, m) in m.calibration_ids),
        own,
    )


def _without_covered(regions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Without a region the receiver's own (the last one) covers or cuts."""
    ours = regions[-1]
    return [
        r
        for r in regions[:-1]
        if r["end"] < ours["start"]
        or r["start"] > ours["end"]
        or (r["start"] <= ours["start"] and ours["end"] <= r["end"])
    ] + [ours]


def _tables_at_home(tuned: RomMap, spec: CanaryProgram) -> list[dict[str, Any]]:
    """Every absolute table, and each slot table at its factory address in place of the
    entry that described the unused calibration copy there."""
    moved: dict[int, dict[str, Any]] = {}
    for table in tuned.tables:
        # Maps 2-5 are copies of slot 1, which is the slot the recipe restores from.
        if table.slot_offset is None or 1 not in (table.slots or [1]):
            continue
        home = _home_of(table.slot_offset, table.size, spec)
        if home is None:
            continue
        moved[home] = table.model_dump() | {"offset": home, "slot_offset": None, "slots": None}
        moved[home]["evidence"] = (
            f"At 0x{home:06X}, where the factory program reads it (canary_program.yaml). "
            f"Layout and decode from the tuned ROM's map: {table.evidence}"
        )
    # The receiver fills RAM from the first address alone, so an edit to another would do
    # nothing: such a copy is not listed as a table of this ROM.
    live = {t.id for t in spec.receiver.tables}
    unread = {at for block in spec.tables if block.id in live for at in block.factory}
    kept = [
        t.model_dump()
        for t in tuned.tables
        if t.offset is not None and t.offset not in unread | moved.keys()
    ]
    return [*moved.values(), *kept]


def _home_of(slot_offset: int, size: int, spec: CanaryProgram) -> int | None:
    for block in spec.tables:
        inside = slot_offset - block.slot_offset
        if 0 <= inside and inside + size <= block.size:
            return block.factory[0] + inside
    return None
