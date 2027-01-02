"""Build CANary's own ROM: Nissan's factory program with the truck's calibration (W12).

The truck runs an image whose program carries another tuner's patch. This makes one
that doesn't: the program comes from a read of an unpatched ECM, the calibration
sector from the image the truck runs, and the tables that image keeps in a map slot go
back to the addresses the factory program reads them from. The slot sector is blank.

A tune in the factory format (its program is Nissan's own) keeps its tables at those
addresses already, so its calibration is taken as it is, with one table in place of two
where CANary's receiver has room for one (:class:`OneCopy`).

:func:`build_image` is the only way to make one, and it refuses rather than guesses:

* a factory image whose boot blocks or program are not byte for byte the recorded ones
  (nothing else of it is used: what lies above the program is written from the recipe);
* a tuned image whose program has a moved table pointer the recipe does not cover, so a
  forgotten table cannot quietly fall back to a stale factory copy;
* one whose program still reads such a table from flash, or whose map slot is blank there:
  the slot is then not what its engine runs;
* a tuned image that reads its tables from flash and whose program is not the recorded one;
* a factory-format image with a table in the map slot, which its program never reads;
* a calibration that is another kind of vehicle's (``required_bytes``).

Pure: bytes in, bytes out. Nothing here is a flash; that is W10, with its own rules.
"""

from __future__ import annotations

import functools
import hashlib
import itertools
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Discriminator, Field, RootModel, Tag, ValidationError, model_validator

from src.analysis.ecm_receiver import (
    EMPTY_ENTRY,
    LiveTable,
    ReceiverCode,
    ReceiverSpec,
    add_receiver,
)
from src.analysis.ram_tables import RamTables
from src.analysis.rom_image import read_calibration_id
from src.analysis.rom_map import RomMap, Table, load_rom_map
from src.analysis.rom_targets import Checksums, ProgramChecksum
from src.refusal import ReasonedRefusal
from src.strict_model import FrozenStrictModel
from src.vehicle.measurement_feed import FRAME_FILE, FeedFrame
from src.vehicle.platforms import CANARY_PROGRAM_FILE, CANARY_PROGRAM_FILES
from src.yaml_load import YamlModelError, load_yaml_model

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
    #: The same as the ROM map's. Taking a receiver out again needs it, and has no map.
    checksum: ProgramChecksum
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


class OneCopy(FrozenStrictModel):
    """Which of a table's two factory copies the single table in RAM starts from."""

    keep: int
    #: What sets the other one apart, for its name in the ROM Editor.
    other_name: str = Field(min_length=1)
    #: What the driver gives up, in a sentence the ROM Editor shows.
    why: str = Field(min_length=1)


class SlotTable(FrozenStrictModel):
    id: str = Field(min_length=1)
    slot_offset: int = Field(ge=0)
    size: int = Field(gt=0)
    #: Every address the factory program reads this table from.
    factory: list[int] = Field(min_length=1)
    #: Only for a table the receiver keeps in RAM that has two factory copies.
    one_copy: OneCopy | None = None

    @property
    def other_copy(self) -> int | None:
        """The factory copy :attr:`one_copy` does not keep."""
        keep = None if self.one_copy is None else self.one_copy.keep
        return None if keep is None else next(at for at in self.factory if at != keep)


class CanaryProgram(FrozenStrictModel):
    schema_version: Literal[1]
    factory_program: FactoryProgram
    calibration: Calibration
    slot: int
    slot_ram: int
    #: The words above the program that are not blank, by address.
    end_words: dict[int, int]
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
        in_ram = {t.id for t in self.receiver.tables}
        for block in self.tables:
            merged = block.id in in_ram and len(block.factory) > 1
            if merged != (block.one_copy is not None):
                raise ValueError(
                    f"{block.id}: one_copy says which of several factory copies goes in RAM, so "
                    "a table has it exactly when the receiver keeps one table for several"
                )
            if block.one_copy is not None and (
                len(block.factory) != 2 or block.one_copy.keep not in block.factory
            ):
                raise ValueError(f"{block.id}: one_copy.keep is not one of its two factory copies")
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
        self._check_flow()
        if slots[-1][1] > SLOT_SIZE:
            raise ValueError("a table runs past the end of the slot")
        for at, word in self.end_words.items():
            if at % 4 or not self.slot + SLOT_SIZE <= at <= IMAGE_SIZE - 4 or word >> 32:
                raise ValueError(f"end word 0x{at:06X} is not a word above the map slot")
        return self

    def _check_flow(self) -> None:
        flow = self.receiver.flow
        if flow is None:
            return
        edited = {edit.address: edit.value for edit in self.calibration.edits}
        at, entry = flow.slot_entry
        if [edited.get(at + k) for k in range(len(entry))] != list(entry):
            raise ValueError(
                f"the calibration edits do not put the pressure message in at 0x{at:06X}"
            )
        home = next(t.factory for t in self.receiver.tables if t.id == flow.gain_table)
        assert home is not None
        if edited.get(home) != 0 or edited.get(home + 1) != 0:
            raise ValueError("the gain in flash has to be edited to 0: blank is not a gain")

    @property
    def above_program(self) -> bytes:
        """Everything from the end of the program to the end of the image."""
        out = bytearray(b"\xff" * (IMAGE_SIZE - PROGRAM.stop))
        for at, word in self.end_words.items():
            struct.pack_into(">I", out, at - PROGRAM.stop, word)
        return bytes(out)

    @property
    def homes(self) -> dict[str, list[int]]:
        """Every flash address the factory program reads each table from."""
        single = {t.id: [t.factory] for t in self.receiver.tables if t.factory is not None}
        return {t.id: t.factory for t in self.tables} | single


class _OtherId(FrozenStrictModel):
    value: str


class _OtherCalibration(FrozenStrictModel):
    calibration_id: _OtherId
    edits: list[CalibrationEdit]


class _OtherReceiver(FrozenStrictModel):
    version: int
    firmware: str
    tables: list[LiveTable]
    #: A :class:`~src.analysis.flow_correction.FlowCorrection` but for its ``message``.
    flow: dict[str, Any]


class _OtherVersion(FrozenStrictModel):
    """A recipe that is another one with a later receiver: what it changes and adds."""

    schema_version: Literal[1]
    based_on: str = Field(pattern=r"^canary_program[a-z0-9_]*\.yaml$")
    calibration: _OtherCalibration
    receiver: _OtherReceiver


def _kind(held: Any) -> str:
    based_on = held.get("based_on") if isinstance(held, dict) else getattr(held, "based_on", None)
    return "whole" if based_on is None else "other"


class _RecipeFile(
    RootModel[
        Annotated[
            Annotated[CanaryProgram, Tag("whole")] | Annotated[_OtherVersion, Tag("other")],
            Discriminator(_kind),
        ]
    ]
):
    """Either kind of recipe, so that a file is parsed once to find out which it is."""


def load_canary_program(path: Path) -> CanaryProgram:
    """The recipe at ``path``. One that is ``based_on`` another has everything of that one,
    a receiver of its own, and the message beside it in ``measurement_feed.yaml``."""
    loaded = load_yaml_model(path, _RecipeFile)
    recipe = loaded.model.root
    if isinstance(recipe, CanaryProgram):
        return recipe
    base = load_yaml_model(path.parent / recipe.based_on, _RecipeFile)
    frame = load_yaml_model(path.parent / FRAME_FILE, FeedFrame)
    return _other_version(path, loaded.sha256, base.sha256, frame.sha256)


@functools.lru_cache(maxsize=8)
def _other_version(path: Path, *_shas: str) -> CanaryProgram:
    """Kept for as long as all three files stay the same, which ``_shas`` says."""
    other = load_yaml_model(path, _RecipeFile).model.root
    assert isinstance(other, _OtherVersion)
    base = load_yaml_model(path.parent / other.based_on, _RecipeFile).model.root
    if not isinstance(base, CanaryProgram):
        raise YamlModelError(f"{path}: {other.based_on} is itself based on another recipe")
    fields = base.model_dump()
    calibration, receiver = fields["calibration"], fields["receiver"]
    calibration["calibration_id"]["value"] = other.calibration.calibration_id.value
    calibration["edits"] += [edit.model_dump() for edit in other.calibration.edits]
    receiver["version"] = other.receiver.version
    receiver["firmware"] = other.receiver.firmware
    receiver["tables"] += [table.model_dump() for table in other.receiver.tables]
    message = load_yaml_model(path.parent / FRAME_FILE, FeedFrame).model
    receiver["flow"] = other.receiver.flow | {"message": message.model_dump()}
    try:
        return CanaryProgram.model_validate(fields)
    except ValidationError as exc:
        raise YamlModelError(f"{path}: {exc}") from exc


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
    #: What a factory-format tune loses, where one table now does the work of two.
    notes: tuple[str, ...] = ()

    def summary(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "changed_program_bytes": self.changed_program_bytes,
            "restored": self.restored,
            "pointers_checked": self.pointers_checked,
            "notes": list(self.notes),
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


def _check_same_checksum(spec: CanaryProgram, checksums: Checksums) -> None:
    """A map without the program's own checksum would build a ROM that sets P0605."""
    if checksums.program != spec.factory_program.checksum:
        raise ProgramBuildError(
            "program_checksum", "the ROM map and the recipe disagree on the program's checksum"
        )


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
    if receiver.flow is not None:
        struct.pack_into(">I", out, receiver.flow.hook.address, receiver.flow.hook.was)
    out[receiver.service.map_byte] = 0xFF
    out[receiver.service.entry : receiver.service.entry + len(EMPTY_ENTRY)] = EMPTY_ENTRY
    # A table with two factory copies: which one a word named is not recorded, so the
    # hash says.
    pointers = [(at, homes[table.id]) for table in receiver.tables for at in table.pointers]
    own_sum = spec.factory_program.checksum
    for choice in itertools.product(*(where for _, where in pointers)):
        for (at, _), home in zip(pointers, choice, strict=True):
            struct.pack_into(">I", out, at, home)
        total, xor = own_sum.values(out)
        struct.pack_into(">I", out, own_sum.sum_offset, total)
        struct.pack_into(">I", out, own_sum.xor_offset, xor)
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


def _check_covered(
    pointers: list[MovedPointer], factory: bytes, tuned: bytes, spec: CanaryProgram
) -> None:
    if not pointers:
        raise ProgramBuildError(
            "not_the_factory_program",
            "the tuned image reads its tables from flash, as a factory ROM does, but its "
            "program is not the one this recipe was written for",
        )
    homes = {(at, t.slot_offset) for t in spec.tables for at in t.factory}
    for pointer in pointers:
        if (pointer.factory, pointer.slot_offset) not in homes:
            raise ProgramBuildError(
                "uncovered_table",
                f"the word at 0x{pointer.at:06X} moved from 0x{pointer.factory:06X} to slot "
                f"offset 0x{pointer.slot_offset:03X}, which the recipe does not list",
            )
    # And the other way round: all of them moved, or the slot is not what this engine reads.
    moved = {pointer.at for pointer in pointers}
    owner = {at: t.id for t in spec.tables for at in t.factory}
    for at in range(PROGRAM.start, PROGRAM.stop, 4):
        home = struct.unpack_from(">I", factory, at)[0]
        if home in owner and at not in moved:
            raise ProgramBuildError(
                "table_not_from_slot",
                f"the word at 0x{at:06X} does not point into the map slot, so what this "
                f"image's engine reads for {owner[home]} is not the table in Map 1",
            )
    for table in spec.tables:
        start = spec.slot + table.slot_offset
        if tuned[start : start + table.size] == b"\xff" * table.size:
            raise ProgramBuildError("blank_slot", f"Map 1 of the tuned image has no {table.id}")


def _check_slot_unused(tuned: bytes, spec: CanaryProgram) -> None:
    """An edit there (made before the ROM Editor read such an image by its own layout, or with
    another tool) would be left behind without a word."""
    if tuned[spec.slot : spec.slot + SLOT_SIZE] != b"\xff" * SLOT_SIZE:
        raise ProgramBuildError(
            "edits_not_read",
            "this image has Nissan's own program, which does not read Map 1, but Map 1 holds "
            "values. Make the CANary ROM from the tune without those edits, then edit that ROM",
        )


def is_factory_format(image: bytes, spec: CanaryProgram) -> bool:
    """Whether ``image`` is a tune for Nissan's own program: the same calibration id as one for
    the other tuner's, but its engine reads the tables in the calibration."""
    cal_id = spec.calibration.calibration_id
    return (
        len(image) == IMAGE_SIZE
        and all(
            image[at : at + len(cal_id.was)] == cal_id.was.encode("ascii")
            for at in cal_id.addresses
        )
        and _digest(image, PROGRAM) == spec.factory_program.program_sha256
    )


def _live_copy(table: SlotTable, home: int, spec: CanaryProgram, *, factory_format: bool) -> int:
    """Where the tuned image keeps what its engine reads for the table at ``home``."""
    if not factory_format:
        return spec.slot + table.slot_offset
    return home if table.one_copy is None else table.one_copy.keep


def _notes(tuned: bytes, spec: CanaryProgram) -> tuple[str, ...]:
    """One for each table whose factory copies differ and which this ROM has once."""
    notes = []
    for table in spec.tables:
        if table.one_copy is None:
            continue
        copies = (tuned[at : at + table.size] for at in table.factory)
        cells = sum(len(set(cell)) > 1 for cell in zip(*copies, strict=True))
        if cells:
            notes.append(f"{table.one_copy.why} Cells that differ: {cells}.")
    return tuple(notes)


def build_image(
    factory: bytes, tuned: bytes, spec: CanaryProgram, checksums: Checksums
) -> BuiltImage:
    """The factory program running the tuned image's calibration and the tables its engine
    reads: from the map slot, or from the calibration when its program is the factory's."""
    _check_same_checksum(spec, checksums)
    _check_factory(factory, spec)
    _check_tuned(factory, tuned, spec, checksums)
    factory_format = is_factory_format(tuned, spec)
    pointers = moved_pointers(factory, tuned, spec)
    if factory_format:
        _check_slot_unused(tuned, spec)
    else:
        _check_covered(pointers, factory, tuned, spec)

    # Of the factory image, the boot blocks and the program, both checked above. The
    # calibration is the tune's and the rest the recipe's, whatever that image holds there.
    image = bytearray(factory)
    image[PROGRAM.stop :] = spec.above_program
    cal = slice(spec.calibration.start, spec.calibration.end + 1)
    image[cal] = tuned[cal]
    restored = {}
    for table in spec.tables:
        restored[table.id] = 0
        for at in table.factory:
            start = _live_copy(table, at, spec, factory_format=factory_format)
            live = tuned[start : start + table.size]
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
        notes=_notes(tuned, spec) if factory_format else (),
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
    _check_same_checksum(spec, checksums)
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

    A table in RAM with two factory copies is read from the first alone, so an edit reached
    only that one; the other follows it here. One that stays in flash is read from every copy.
    Above the program the recipe decides, as in :func:`build_image`.
    """
    base = _without_receiver(image, spec)
    return with_receiver(bytes(base), spec, checksums, limits=limits, rom_map=rom_map, code=code)


def _without_receiver(image: bytes, spec: CanaryProgram) -> bytearray:
    base = bytearray(factory_program(image, spec))
    base[PROGRAM.stop :] = spec.above_program
    for table in (t for t in spec.tables if t.one_copy is not None):
        first = base[table.factory[0] : table.factory[0] + table.size]
        for at in table.factory[1:]:
            base[at : at + table.size] = first
    return base


def as_factory_tune(image: bytes, spec: CanaryProgram, checksums: Checksums) -> bytes:
    """The tune in a CANary ROM that ``spec`` made, for Nissan's own program: what
    :func:`build_image` makes a ROM of another version from.

    The recipe's own edits are taken back: the other recipe has its own, and a pressure
    message taken in by a program that never looks at it would set a trouble code."""
    cal_id = spec.calibration.calibration_id
    if any(
        image[at : at + len(cal_id.value)] != cal_id.value.encode("ascii")
        for at in cal_id.addresses
    ):
        raise ProgramBuildError("wrong_calibration", f"this image is not {cal_id.value}")
    base = _without_receiver(image, spec)
    for edit in spec.calibration.edits:
        base[edit.address] = edit.was
    for at in cal_id.addresses:
        base[at : at + len(cal_id.was)] = cal_id.was.encode("ascii")
    return checksums.write(bytes(base)).rom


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
    fields = _without_the_patch(tuned)
    fields["calibration_ids"] = [spec.calibration.calibration_id.value]
    fields["regions"] = fields["regions"] + [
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
    own = [t.own.table.model_dump() for t in spec.receiver.tables if t.own is not None]
    fields["tables"] = _tables_at_home(tuned, spec) + own
    return RomMap.model_validate(fields)


def factory_rom_map(tuned: RomMap, spec: CanaryProgram) -> RomMap:
    """The map of a tune in the factory format (:func:`is_factory_format`), from the map of
    the vehicle's patched ROM: the same calibration id and the same tables, each at the
    address Nissan's program reads it from, and no map slots, which that program never reads.
    """
    fields = _without_the_patch(tuned)
    fields["tables"] = _tables_at_home(tuned, spec, factory_format=True)
    return RomMap.model_validate(fields)


def _without_the_patch(tuned: RomMap) -> dict[str, Any]:
    fields = tuned.model_dump()
    fields["map_slots"] = None
    fields["regions"] = [r for r in fields["regions"] if not r["added_by_uprev"]]
    return fields


def map_for_layout(image: bytes, rom_map: RomMap, profiles_root: Path) -> RomMap:
    """``rom_map``, which names ``image``'s calibration id, as it applies to its program. One id
    covers two layouts: the patched ROM's, which the profile's map describes, and the
    factory's."""
    selector = rom_map.map_selector
    if selector is None or rom_map.map_slots is None:
        return rom_map
    # One word tells most images apart without hashing the program or loading a recipe.
    pointer = int.from_bytes(image[selector.offset : selector.offset + 4], "big")
    if selector.layout(pointer) != "stock":
        return rom_map
    for spec in programs_under(profiles_root):
        was = spec.calibration.calibration_id.was
        if was in rom_map.calibration_ids and is_factory_format(image, spec):
            return factory_rom_map(rom_map, spec)
    return rom_map


def program_files_under(profiles_root: Path) -> list[tuple[Path, CanaryProgram]]:
    """Every recipe for a ROM of CANary's own, among the platforms' shared files. Each
    platform's first is the one a tune is built with unless another is asked for."""
    paths = profiles_root.glob(f"platforms/*/{CANARY_PROGRAM_FILES}")
    in_order = sorted(paths, key=lambda p: (p.parent, p.name != CANARY_PROGRAM_FILE, p.name))
    return [(path, load_canary_program(path)) for path in in_order]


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
    """Which of a vehicle's maps reads ``image`` (:func:`map_for_layout` included); its own when
    none names the image's calibration, so the caller's own check says what is wrong with it.
    """
    own, *others = maps_of(load_rom_map(profile_dir), programs_under(profile_dir.parent))
    found = next((m for m in others if read_calibration_id(image, m) in m.calibration_ids), own)
    return map_for_layout(image, found, profile_dir.parent)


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


def _tables_at_home(
    tuned: RomMap, spec: CanaryProgram, *, factory_format: bool = False
) -> list[dict[str, Any]]:
    """Every absolute table, and each slot table at its factory address in place of the
    entry that described the unused calibration copy there.

    With ``factory_format``, for Nissan's program: a table with a copy CANary's ROM does not
    keep is at the kept address, and the other copy, which that program does read, is a
    table too."""
    moved: dict[int, dict[str, Any]] = {}

    def place(table: Table, home: int, **named: Any) -> None:
        moved[home] = table.model_dump() | {"offset": home, "slot_offset": None, "slots": None}
        moved[home]["evidence"] = (
            f"At 0x{home:06X}, where the factory program reads it (canary_program.yaml). "
            f"Layout and decode from the tuned ROM's map: {table.evidence}"
        )
        moved[home] |= named

    for table in tuned.tables:
        # Maps 2-5 are copies of slot 1, which is the slot the recipe restores from.
        if table.slot_offset is None or 1 not in (table.slots or [1]):
            continue
        block = _block_of(table.slot_offset, table.size, spec)
        if block is None:
            continue
        inside = table.slot_offset - block.slot_offset
        if not factory_format or block.one_copy is None:
            place(table, block.factory[0] + inside)
            continue
        place(table, block.one_copy.keep + inside)
        assert block.other_copy is not None
        place(
            table,
            block.other_copy + inside,
            id=f"{table.id}_other",
            name=f"{table.tree_label}, {block.one_copy.other_name}",
            short_name=None,
        )
    # The receiver fills RAM from the first address alone, so an edit to another would do
    # nothing: such a copy is not listed as a table of this ROM.
    live = {t.id for t in spec.receiver.tables}
    unread = (
        set()
        if factory_format
        else {at for block in spec.tables if block.id in live for at in block.factory}
    )
    kept = [
        t.model_dump()
        for t in tuned.tables
        if t.offset is not None and t.offset not in unread | moved.keys()
    ]
    return [*moved.values(), *kept]


def _block_of(slot_offset: int, size: int, spec: CanaryProgram) -> SlotTable | None:
    for block in spec.tables:
        inside = slot_offset - block.slot_offset
        if 0 <= inside and inside + size <= block.size:
            return block
    return None
