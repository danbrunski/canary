"""Hash-bound offline Fuel Targets edits; vehicle facts belong in profile data."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import ConfigDict, Field, model_validator

from src.analysis.osiris import Container
from src.signals.afr import TargetAfrMap, load_afr_calibration
from src.strict_model import StrictModel
from src.yaml_load import load_yaml


class Strict(StrictModel):
    # Kept: ``strict=True`` refuses coercion ("1" is not an int), which the ROM
    # target files rely on and the shared base does not.
    model_config = ConfigDict(strict=True)


@dataclass(frozen=True)
class WrittenChecksums:
    """What :meth:`Checksums.write` produced."""

    rom: bytes
    #: The words written, as the ROM stores them (BE32).
    total: int
    xor: int
    #: The (sum, xor) words the input stored: stale ones are what was replaced.
    stored: tuple[int, int]


class ProgramChecksum(Strict):
    """Two words of the program over part of it, which the ECM adds up while it runs.

    A mismatch sets P0605 and drives a port pin low, with the calibration's own checksum
    right. A hook put inside it did that on the bench, 2027-01-01."""

    start: int
    #: The first byte after it.
    end: int
    sum_offset: int
    xor_offset: int

    @model_validator(mode="after")
    def _words(self) -> ProgramChecksum:
        edges = (self.start, self.end, self.sum_offset, self.xor_offset)
        if any(o < 0 or o % 4 for o in edges) or self.start >= self.end:
            raise ValueError("Invalid program checksum range")
        if self.sum_offset == self.xor_offset or any(
            self.start <= o < self.end for o in (self.sum_offset, self.xor_offset)
        ):
            raise ValueError("The program checksum's words must be distinct and outside it")
        return self

    def values(self, rom: bytes | bytearray) -> tuple[int, int]:
        if max(self.end, self.sum_offset + 4, self.xor_offset + 4) > len(rom):
            raise ValueError("The program checksum is past the end of the image")
        total = xor = 0
        for (word,) in struct.iter_unpack(">I", rom[self.start : self.end]):
            total = (total + word) & 0xFFFFFFFF
            xor ^= word
        return total, xor

    def stored(self, rom: bytes) -> tuple[int, int]:
        at = struct.unpack_from
        return at(">I", rom, self.sum_offset)[0], at(">I", rom, self.xor_offset)[0]

    def verify(self, rom: bytes) -> None:
        if self.values(rom) != self.stored(rom):
            raise ValueError(
                f"Program checksum mismatch over 0x{self.start:06X}-0x{self.end - 1:06X}: "
                "the ECM would set P0605"
            )


class Checksums(Strict):
    algorithm: Literal["be32_sum_xor"]
    start: int
    excluded: list[int]
    sum_offset: int
    xor_offset: int
    markers: dict[int, int]
    #: Left out where no image of the program has been checked against it.
    program: ProgramChecksum | None = None

    def values(self, rom: bytes) -> tuple[int, int]:
        offsets = [self.start, self.sum_offset, self.xor_offset, *self.excluded, *self.markers]
        if len(rom) % 4 or any(o < 0 or o % 4 or o + 4 > len(rom) for o in offsets):
            raise ValueError("Invalid checksum word offsets")
        if self.sum_offset == self.xor_offset or not {self.sum_offset, self.xor_offset}.issubset(
            self.excluded
        ):
            raise ValueError("Checksum words must be distinct and excluded")
        for offset, expected in self.markers.items():
            if struct.unpack_from(">I", rom, offset)[0] != expected:
                raise ValueError("Unsupported ROM checksum style")
        total = xor = 0
        for offset in range(self.start, len(rom), 4):
            if offset not in self.excluded:
                value = struct.unpack_from(">I", rom, offset)[0]
                total = (total + value) & 0xFFFFFFFF
                xor ^= value
        return total, xor

    def verify(self, rom: bytes) -> None:
        total, xor = self.values(rom)
        if self.program is not None:
            self.program.verify(rom)
        if (total, xor) != (
            struct.unpack_from(">I", rom, self.sum_offset)[0],
            struct.unpack_from(">I", rom, self.xor_offset)[0],
        ):
            raise ValueError("Internal ROM checksum mismatch")

    def stored(self, rom: bytes) -> tuple[int, int]:
        """The (sum, xor) words ``rom`` stores."""
        return (
            struct.unpack_from(">I", rom, self.sum_offset)[0],
            struct.unpack_from(">I", rom, self.xor_offset)[0],
        )

    def write(self, rom: bytes) -> WrittenChecksums:
        """``rom`` with both checksum words recomputed and written, then
        re-verified, after the program's own two, which these cover. Every other
        byte is the input's: the words are excluded from their own sum, so
        writing them cannot move it. Refuses what
        :meth:`values` refuses (bad offsets, another checksum style by its
        markers) and raises if the written image does not verify, so no caller
        can keep an image with stale or misplaced words."""
        stored = self.stored(rom)
        out = bytearray(rom)
        if self.program is not None:
            program_sum, program_xor = self.program.values(rom)
            struct.pack_into(">I", out, self.program.sum_offset, program_sum)
            struct.pack_into(">I", out, self.program.xor_offset, program_xor)
        total, xor = self.values(bytes(out))
        struct.pack_into(">I", out, self.sum_offset, total)
        struct.pack_into(">I", out, self.xor_offset, xor)
        written = bytes(out)
        self.verify(written)
        if self.stored(written) != (total, xor):
            raise ValueError("Checksum words did not land where they are read")
        return WrittenChecksums(rom=written, total=total, xor=xor, stored=stored)


class Definition(Strict):
    schema_version: Literal[1]
    table: Literal["fuel_targets"]
    map_slot: int = Field(ge=1)
    image_size: int = Field(gt=0)
    table_offset: int = Field(ge=0)
    rpm_axis_offset: int = Field(ge=0)
    load_axis_offset: int = Field(ge=0)
    afr_numerator: float = Field(gt=0)
    calibration_file: str
    checksums: Checksums


class CellEdit(Strict):
    row: int = Field(ge=0)
    column: int = Field(ge=0)
    rpm: float
    bfs_ms: float
    old_raw: int = Field(ge=1, le=255)
    new_raw: int = Field(ge=1, le=255)
    rationale: str = Field(min_length=1)


class Patch(Strict):
    schema_version: Literal[1]
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    table: Literal["fuel_targets"]
    map_slot: int = Field(ge=1)
    changes: list[CellEdit] = Field(min_length=1)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TargetEditor:
    def __init__(self, source: bytes, definition: Definition, target: TargetAfrMap):
        self.source = source
        self.definition = definition
        self.target = target
        provenance = target.provenance
        if provenance is None or provenance.rom_sha256 != sha256(source):
            raise ValueError("Unrecognized source hash; independently verified provenance required")
        if provenance.map_slot != definition.map_slot:
            raise ValueError("Map slot mismatch")
        self.container = Container.parse(source)
        self.rom = self.container.decoded()
        if len(self.rom) != definition.image_size:
            raise ValueError("Unsupported ROM size")
        definition.checksums.verify(self.rom)
        if target.raw_values is None or any(
            not 1 <= x <= 255 for r in target.raw_values for x in r
        ):
            raise ValueError("Complete nonzero raw target table required")
        sequences = [
            (definition.table_offset, [v for row in target.raw_values for v in row]),
            (definition.rpm_axis_offset, target.raw_rpm_breakpoints),
            (definition.load_axis_offset, target.raw_load_breakpoints),
        ]
        spans = []
        for offset, sequence in sequences:
            if sequence is None:
                raise ValueError("Raw axes required")
            expected = bytes(sequence)
            if self.rom[offset : offset + len(expected)] != expected:
                raise ValueError(f"Table/axis bytes differ from verified reference at {offset:#x}")
            spans.append(set(range(offset, offset + len(expected))))
        checksum_bytes = {
            o + i
            for o in (definition.checksums.sum_offset, definition.checksums.xor_offset)
            for i in range(4)
        }
        if any(spans[i] & spans[j] for i in range(3) for j in range(i)) or any(
            span & checksum_bytes for span in spans
        ):
            raise ValueError("Table, axes and checksum spans must not overlap")
        for raw_row, afr_row in zip(target.raw_values, target.afr, strict=True):
            for raw, afr in zip(raw_row, afr_row, strict=True):
                if abs(definition.afr_numerator / raw - afr) > 0.000001:
                    raise ValueError("AFR scaling disagrees with verified reference")

    @classmethod
    def load(cls, source: Path, definition_path: Path) -> TargetEditor:
        return cls.from_bytes(source.read_bytes(), definition_path)

    @classmethod
    def from_bytes(cls, data: bytes, definition_path: Path) -> TargetEditor:
        """Inspect an upload without persisting proprietary ROM bytes."""
        definition = Definition.model_validate(load_yaml(definition_path.read_text()))
        calibration = load_afr_calibration(definition_path.parent / definition.calibration_file)
        matches = [
            t
            for t in calibration.target_maps
            if t.provenance
            and t.provenance.rom_sha256 == sha256(data)
            and t.provenance.map_slot == definition.map_slot
        ]
        if len(matches) != 1:
            raise ValueError("Source hash/map slot must match exactly one verified calibration")
        return cls(data, definition, matches[0])

    def export(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "source_sha256": sha256(self.source),
            "revision": self.target.revision,
            "table": self.definition.table,
            "map_slot": self.definition.map_slot,
            "row_axis": "rpm",
            "column_axis": "bfs_ms",
            "rpm": self.target.rpm_breakpoints,
            "bfs_ms": self.target.load_breakpoints,
            # The axis bytes as the ROM stores them, verified against the
            # image in __init__; what a raw trace mapping lands on (W05.1).
            "rpm_raw": self.target.raw_rpm_breakpoints,
            "bfs_raw": self.target.raw_load_breakpoints,
            "raw": self.target.raw_values,
            "afr": self.target.afr,
            "afr_formula": f"{self.definition.afr_numerator} / raw",
        }

    def apply(self, patch: Patch) -> tuple[bytes, dict[str, Any]]:
        if patch.source_sha256 != sha256(self.source):
            raise ValueError("Patch source hash mismatch")
        if patch.table != self.definition.table or patch.map_slot != self.definition.map_slot:
            raise ValueError("Patch table/map slot mismatch")
        rom = bytearray(self.rom)
        seen: set[int] = set()
        changes = []
        for edit in patch.changes:
            if edit.row >= len(self.target.rpm_breakpoints) or edit.column >= len(
                self.target.load_breakpoints
            ):
                raise ValueError("Cell index outside table")
            if (edit.rpm, edit.bfs_ms) != (
                self.target.rpm_breakpoints[edit.row],
                self.target.load_breakpoints[edit.column],
            ):
                raise ValueError("Cell axis labels do not match row/column")
            offset = (
                self.definition.table_offset
                + edit.row * len(self.target.load_breakpoints)
                + edit.column
            )
            if offset in seen:
                raise ValueError("Duplicate cell edit")
            seen.add(offset)
            if rom[offset] != edit.old_raw:
                raise ValueError("Expected old cell value mismatch")
            if edit.old_raw == edit.new_raw:
                raise ValueError("No-op cell edit")
            rom[offset] = edit.new_raw
            changes.append(
                {
                    **edit.model_dump(),
                    "decoded_offset": hex(offset),
                    "old_afr": self.definition.afr_numerator / edit.old_raw,
                    "new_afr": self.definition.afr_numerator / edit.new_raw,
                }
            )
        checksums = self.definition.checksums
        written = checksums.write(bytes(rom))
        rom = bytearray(written.rom)
        total, xor = written.total, written.xor
        allowed = seen | {
            o + i for o in (checksums.sum_offset, checksums.xor_offset) for i in range(4)
        }
        differences = [i for i, (a, b) in enumerate(zip(self.rom, rom, strict=True)) if a != b]
        if not set(differences) <= allowed:
            raise ValueError("Unexpected decoded ROM changes")
        candidate = self.container.with_rom(bytes(rom)).serialize()
        reparsed = Container.parse(candidate)
        if reparsed.decoded() != bytes(rom) or reparsed.serialize() != candidate:
            raise ValueError("Candidate verification failed")
        if reparsed.prefix != self.container.prefix or [
            s for s in reparsed.sections if s.label != b"ROMData "
        ] != [s for s in self.container.sections if s.label != b"ROMData "]:
            raise ValueError("Unexpected non-ROM container change")
        return candidate, {
            "schema_version": 1,
            "source_sha256": sha256(self.source),
            "candidate_sha256": sha256(candidate),
            "table": patch.table,
            "map_slot": patch.map_slot,
            "changes": changes,
            "decoded_changed_offsets": [hex(i) for i in differences],
            "checksums": {"sum": f"{total:08x}", "xor": f"{xor:08x}"},
            "validation": "CRC, internal checksums, roundtrip, permitted-byte diff passed",
            "review": "Offline candidate only; reopen in UpRev and review before any use",
        }
