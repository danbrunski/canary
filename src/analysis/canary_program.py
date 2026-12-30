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
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from src.analysis.ecm_receiver import ReceiverCode, ReceiverSpec, add_receiver
from src.analysis.ram_tables import RamTables
from src.analysis.rom_map import RomMap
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
        if unknown := {t.id for t in self.receiver.tables} - {t.id for t in self.tables}:
            raise ValueError(f"the receiver names tables the recipe does not: {sorted(unknown)}")
        if slots[-1][1] > SLOT_SIZE:
            raise ValueError("a table runs past the end of the slot")
        return self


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


def _digest(image: bytes, span: range) -> str:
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
    homes = {t.id: t.factory for t in spec.tables}
    return checksums.write(add_receiver(base, spec.receiver, homes, limits, rom_map, code)).rom
