"""Which bytes of the ECM's live RAM tables a change may write (W11).

An UpRev-patched ECM runs its switchable tables from a 2 KiB RAM copy of one map
slot, and UpRev's patch has a K-line service that writes memory. That makes a
tuning change possible without a flash. The service checks nothing: not the
address, not the value, not whether the vehicle is moving. So the limits live
here, and they are enforced by construction rather than by the caller's care:

* :func:`plan_table_change` is the only way to get a :class:`TableChangePlan`,
  and :mod:`src.control.ram_table_writer` sends nothing but a plan;
* a plan is the difference between two whole tables, never an address somebody
  typed, so it cannot name a byte outside the window;
* every differing byte must fall in a table the vehicle's ``ram_tables.yaml``
  lists, inside its limits, and close enough to the **flashed** cell. Anything
  undecoded is refused.

Pure: no transport, no clock. The file's facts belong to one ECM program, so
:func:`load_ram_tables` checks them against that program's ROM map.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import Field, field_validator, model_validator

from src.analysis.rom_image import read_calibration_id
from src.analysis.rom_map import DTYPE_BYTES, RomMap, Table
from src.refusal import ReasonedRefusal
from src.strict_model import FrozenStrictModel
from src.yaml_load import load_yaml_model

RAM_TABLES_FILE = "ram_tables.yaml"

#: The SH7058's on-chip RAM. A window outside it would be flash or a peripheral
#: register, neither of which a tuning table can be.
RAM_START = 0xFFFF0000
RAM_END = 0xFFFFBFFF

#: The one-byte length field counts the service, function and four address bytes.
_WRITE_OVERHEAD = 6
_MAX_PAYLOAD = 0x3F


class RamTableRefusalError(ReasonedRefusal, ValueError):
    """The change is not one this vehicle's limits allow, or cannot be planned."""


class RamWindow(FrozenStrictModel):
    """Where the live copy of a map slot sits in RAM."""

    address: int = Field(ge=RAM_START, le=RAM_END)
    size: int = Field(ge=1)
    #: The map slot start-up copies here.
    slot: int = Field(ge=1)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _inside_ram(self) -> RamWindow:
        if self.address % 4 or self.size % 4:
            raise ValueError("the RAM window must start and end on a 4-byte boundary")
        if self.end > RAM_END:
            raise ValueError(f"the RAM window ends at 0x{self.end:08X}, past the end of RAM")
        return self

    @property
    def end(self) -> int:
        """Inclusive last byte."""
        return self.address + self.size - 1


class RestartMarker(FrozenStrictModel):
    """The word that makes start-up keep the RAM table instead of reloading it."""

    address: int = Field(ge=RAM_START, le=RAM_END - 3)
    loaded_value: int = Field(ge=1, le=0xFFFFFFFF)
    evidence: str = Field(min_length=1)

    @field_validator("address")
    @classmethod
    def _aligned(cls, value: int) -> int:
        if value % 4:
            raise ValueError("the restart marker is a 32-bit word and must be aligned")
        return value


class MemoryService(FrozenStrictModel):
    """The patch's memory service: how it is asked and how it proves itself."""

    sid: int = Field(ge=0, le=0xBF)
    read_function: int = Field(ge=0, le=0xFF)
    write_function: int = Field(ge=0, le=0xFF)
    identify_function: int = Field(ge=0, le=0xFF)
    read_size: int = Field(ge=1, le=0xFF)
    max_write_bytes: int = Field(ge=1, le=_MAX_PAYLOAD - _WRITE_OVERHEAD)
    #: The whole reply to the identify function, as hex.
    identity: str
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> MemoryService:
        if len({self.read_function, self.write_function, self.identify_function}) != 3:
            raise ValueError("read, write and identify must be three different functions")
        if len(self.identity_bytes) != self.read_size:
            raise ValueError(
                f"identity is {len(self.identity_bytes)} bytes; the service returns "
                f"{self.read_size}, and a partial match would accept another patch"
            )
        return self

    @property
    def identity_bytes(self) -> bytes:
        return bytes.fromhex(self.identity)


class TableLimits(FrozenStrictModel):
    """How far one table's cells may go. Raw counts, inside the decode mask."""

    table: str = Field(min_length=1)
    minimum: int = Field(ge=0)
    maximum: int = Field(ge=0)
    #: The most a cell may sit above or below the flashed table, however many
    #: changes led there. Two numbers, because one direction is always the
    #: dangerous one: leaner, or more advance.
    max_increase: int = Field(ge=0)
    max_decrease: int = Field(ge=0)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self) -> TableLimits:
        if self.minimum > self.maximum:
            raise ValueError(f"{self.table}: minimum {self.minimum} exceeds {self.maximum}")
        return self


class RefusedTable(FrozenStrictModel):
    table: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class RamTables(FrozenStrictModel):
    """``ram_tables.yaml``: one ECM program's live tables and their limits."""

    schema_version: Literal[1]
    calibration_ids: list[str] = Field(min_length=1)
    window: RamWindow
    restart_marker: RestartMarker
    service: MemoryService
    tables: list[TableLimits] = Field(min_length=1)
    refused: list[RefusedTable] = Field(default_factory=list)

    @model_validator(mode="after")
    def _one_verdict_per_table(self) -> RamTables:
        names = [entry.table for entry in self.tables] + [entry.table for entry in self.refused]
        twice = sorted({name for name in names if names.count(name) > 1})
        if twice:
            raise ValueError(f"listed more than once: {', '.join(twice)}")
        marker = self.restart_marker.address
        if self.window.address - 3 <= marker <= self.window.end:
            raise ValueError("the restart marker overlaps the table window")
        return self


def check_against_rom_map(spec: RamTables, rom_map: RomMap) -> None:
    """Refuse a file that does not describe the program ``rom_map`` describes."""
    foreign = sorted(set(spec.calibration_ids) - set(rom_map.calibration_ids))
    if foreign:
        raise ValueError(
            f"{RAM_TABLES_FILE} is for {', '.join(foreign)}, which this ROM map does not describe"
        )
    slots, selector = rom_map.map_slots, rom_map.map_selector
    if slots is None or selector is None:
        raise ValueError(
            f"{RAM_TABLES_FILE}: the ROM map has no map slots or no map selector, so this "
            "program is not known to run its tables from RAM"
        )
    if spec.window.size != slots.stride or not 1 <= spec.window.slot <= slots.count:
        raise ValueError(f"{RAM_TABLES_FILE}: the RAM window is not one whole map slot")
    targets = rom_map.table("fuel_targets")
    # A known answer: the pointer the patch wrote over Nissan's is this table's
    # RAM address, so a wrong window address cannot load.
    if targets.slot_offset is None or (
        spec.window.address + targets.slot_offset != selector.patched_pointer
    ):
        raise ValueError(
            f"{RAM_TABLES_FILE}: fuel_targets would sit at a different RAM address than the "
            f"map selector's 0x{selector.patched_pointer:08X}"
        )
    for limits in spec.tables:
        table = rom_map.table(limits.table)
        if table.slot_offset is None:
            raise ValueError(f"{limits.table} is not in a map slot, so it has no RAM copy")
        if table.slots is not None and spec.window.slot not in table.slots:
            raise ValueError(f"{limits.table} does not describe slot {spec.window.slot}")
        if table.confidence != "verified" or not table.editable:
            raise ValueError(
                f"{limits.table} is not a verified, editable table in the ROM map; a live "
                "write needs at least what an exported ROM needs"
            )
        if limits.maximum > value_mask(table):
            raise ValueError(f"{limits.table}: maximum {limits.maximum} does not fit a cell")
    for refusal in spec.refused:
        rom_map.table(refusal.table)


def load_ram_tables(path: Path, rom_map: RomMap) -> RamTables:
    """The file at ``path``, checked against the program's own ROM map."""
    spec = load_yaml_model(path, RamTables).model
    check_against_rom_map(spec, rom_map)
    return spec


# ------------------------------------------------------------------- the plan


def table_id(table: bytes) -> str:
    """The name a drive's tune goes by while it exists only in RAM."""
    return f"ram-{hashlib.sha256(table).hexdigest()[:12]}"


def flashed_table(image: bytes, spec: RamTables, rom_map: RomMap) -> bytes:
    """The slot start-up would load, out of a whole flash image."""
    if len(image) != rom_map.image_size:
        raise RamTableRefusalError(
            "image_size", f"the image is {len(image):,} bytes, not {rom_map.image_size:,}"
        )
    assert rom_map.map_slots is not None  # check_against_rom_map
    base = rom_map.map_slots.slot_base(spec.window.slot)
    return image[base : base + spec.window.size]


@dataclass(frozen=True)
class CellChange:
    """One cell the operator is asked to approve."""

    table: str
    row: int
    col: int
    #: Within the map slot.
    offset: int
    width: int
    flashed: int
    live: int
    target: int
    #: In the table's own unit, where its decode is known.
    live_value: float | None
    target_value: float | None
    unit: str | None


@dataclass(frozen=True)
class RamWrite:
    address: int
    before: bytes
    after: bytes


_PLAN_TOKEN = object()


@dataclass(frozen=True)
class TableChangePlan:
    """A change that passed every limit. Only :func:`plan_table_change` makes one."""

    spec: RamTables
    live: bytes
    target: bytes
    cells: tuple[CellChange, ...]
    writes: tuple[RamWrite, ...]
    #: The target is the flashed table: this undoes every earlier change.
    restores_flashed: bool
    _token: object

    def __post_init__(self) -> None:
        if self._token is not _PLAN_TOKEN:
            raise TypeError("a TableChangePlan comes only from plan_table_change")

    @property
    def live_id(self) -> str:
        return table_id(self.live)

    @property
    def target_id(self) -> str:
        return table_id(self.target)

    def summary(self) -> dict[str, Any]:
        per_table: dict[str, int] = {}
        for cell in self.cells:
            per_table[cell.table] = per_table.get(cell.table, 0) + 1
        return {
            "live_id": self.live_id,
            "target_id": self.target_id,
            "restores_flashed": self.restores_flashed,
            "cells": len(self.cells),
            "cells_by_table": per_table,
            "bytes": sum(len(write.after) for write in self.writes),
            "requests": len(self.writes),
        }


def value_mask(table: Table) -> int:
    """The bits of a cell that are its value; the rest are flags."""
    full = (1 << (8 * DTYPE_BYTES[table.dtype])) - 1
    mask = table.decode.mask if table.decode is not None else None
    return full if mask is None else mask


def _owner(offset: int, spec: RamTables, rom_map: RomMap) -> tuple[TableLimits, Table]:
    for limits in spec.tables:
        table = rom_map.table(limits.table)
        assert table.slot_offset is not None  # check_against_rom_map
        if table.slot_offset <= offset < table.slot_offset + table.size:
            return limits, table
    for refusal in spec.refused:
        table = rom_map.table(refusal.table)
        if table.slot_offset is not None and (
            table.slot_offset <= offset < table.slot_offset + table.size
        ):
            raise RamTableRefusalError(
                "refused_table", f"{refusal.table} may not be changed in RAM. {refusal.reason}"
            )
    raise RamTableRefusalError(
        "outside_tables",
        f"byte +0x{offset:03X} of the map slot differs, and it is in no table "
        f"{RAM_TABLES_FILE} allows a change to",
    )


def _cell(
    offset: int, limits: TableLimits, table: Table, flashed: bytes, live: bytes, target: bytes
) -> CellChange:
    assert table.slot_offset is not None
    width = DTYPE_BYTES[table.dtype]
    index = (offset - table.slot_offset) // width
    start = table.slot_offset + index * width
    was, now, then = (
        int.from_bytes(raw[start : start + width], "big") for raw in (flashed, live, target)
    )
    row, col = divmod(index, table.cols)
    if then != was:  # going back to the flashed cell is always allowed
        _check_limits(f"{table.id} row {row}, column {col}", limits, value_mask(table), was, then)
    decode = table.decode
    return CellChange(
        table=table.id,
        row=row,
        col=col,
        offset=start,
        width=width,
        flashed=was,
        live=now,
        target=then,
        live_value=decode.apply(now) if decode is not None else None,
        target_value=decode.apply(then) if decode is not None else None,
        unit=decode.unit if decode is not None else None,
    )


def _check_limits(where: str, limits: TableLimits, mask: int, was: int, then: int) -> None:
    if then & ~mask != was & ~mask:
        raise RamTableRefusalError(
            "flag_bits", f"{where}: the change alters flag bits that are not part of the value"
        )
    value, flashed = then & mask, was & mask
    if not limits.minimum <= value <= limits.maximum:
        raise RamTableRefusalError(
            "outside_limits", f"{where}: {value} is outside {limits.minimum}..{limits.maximum}"
        )
    if not flashed - limits.max_decrease <= value <= flashed + limits.max_increase:
        raise RamTableRefusalError(
            "too_far",
            f"{where}: {value} is {value - flashed:+d} from the flashed {flashed}; the most "
            f"allowed is -{limits.max_decrease} to +{limits.max_increase}",
        )


def _changed_cells(
    spec: RamTables, rom_map: RomMap, *, flashed: bytes, live: bytes, target: bytes
) -> list[CellChange]:
    """Every cell where ``live`` and ``target`` differ, each checked against ``flashed``."""
    cells: list[CellChange] = []
    for offset, (now, then) in enumerate(zip(live, target, strict=True)):
        if now == then or (cells and offset < cells[-1].offset + cells[-1].width):
            continue
        limits, table = _owner(offset, spec, rom_map)
        cells.append(_cell(offset, limits, table, flashed, live, target))
    return cells


def _writes(
    spec: RamTables, live: bytes, target: bytes, cells: list[CellChange]
) -> tuple[RamWrite, ...]:
    """The changed cells as requests: whole cells, joined where adjacent."""
    spans: list[tuple[int, int]] = []
    for cell in cells:
        start, end = cell.offset, cell.offset + cell.width
        if spans and spans[-1][1] == start and end - spans[-1][0] <= spec.service.max_write_bytes:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
    return tuple(
        RamWrite(spec.window.address + start, live[start:end], target[start:end])
        for start, end in spans
    )


def plan_table_change(
    *, spec: RamTables, rom_map: RomMap, flashed: bytes, live: bytes, target: bytes
) -> TableChangePlan:
    """The writes that turn ``live`` into ``target``, or a refusal naming the cell.

    ``flashed`` is the slot in flash (:func:`flashed_table`), ``live`` the table
    just read from the ECM, ``target`` the whole table wanted. A live table that
    is itself outside the limits is refused first: CANary did not put it there,
    so what the ECM is running is not understood.
    """
    check_against_rom_map(spec, rom_map)
    for name, table in (("flashed", flashed), ("live", live), ("target", target)):
        if len(table) != spec.window.size:
            raise RamTableRefusalError(
                "table_size", f"the {name} table is {len(table)} bytes, not {spec.window.size}"
            )
    try:
        _changed_cells(spec, rom_map, flashed=flashed, live=flashed, target=live)
    except RamTableRefusalError as exc:
        raise RamTableRefusalError(
            "live_not_understood",
            "the ECM is running neither the flashed table nor an allowed change to it "
            f"({exc.detail})",
        ) from exc
    if target == live:
        raise RamTableRefusalError("nothing_to_change", "the ECM already runs this table")
    # A cell the change leaves alone is inside the limits because the live table is.
    cells = _changed_cells(spec, rom_map, flashed=flashed, live=live, target=target)
    return TableChangePlan(
        spec=spec,
        live=live,
        target=target,
        cells=tuple(cells),
        writes=_writes(spec, live, target, cells),
        restores_flashed=target == flashed,
        _token=_PLAN_TOKEN,
    )


def changes_from_flashed(
    *, spec: RamTables, rom_map: RomMap, flashed: bytes, live: bytes
) -> list[CellChange]:
    """Every cell ``live`` differs from the flashed table in, or a refusal when
    CANary could not have written it."""
    return _changed_cells(spec, rom_map, flashed=flashed, live=flashed, target=live)


def table_from_image(
    *, spec: RamTables, rom_map: RomMap, image: bytes, flashed_image: bytes | None
) -> bytes:
    """The table ``image`` would run, for sending it to RAM instead of flashing it.

    RAM carries one map slot. An image that also changes something outside the
    slots (an injector constant, the torque cap) would be driven without that
    change and then flashed with it, so it is refused and the changes are named.
    ``None`` for ``flashed_image`` means the flashed image is not on hand and this
    was not checked; the caller says so.
    """
    calibration = read_calibration_id(image, rom_map)
    if calibration not in spec.calibration_ids:
        raise RamTableRefusalError(
            "other_program",
            f"the image is calibration {calibration}, not {', '.join(spec.calibration_ids)}",
        )
    table = flashed_table(image, spec, rom_map)
    if flashed_image is not None:
        outside = _outside_the_slots(rom_map, image, flashed_image)
        if outside:
            more = f" and {len(outside) - 4} more" if len(outside) > 4 else ""
            raise RamTableRefusalError(
                "needs_a_flash",
                "the image also changes what RAM cannot carry, so driving its table would not "
                f"be driving this image: {', '.join(outside[:4])}{more}",
            )
    return table


def _outside_the_slots(rom_map: RomMap, image: bytes, flashed: bytes) -> list[str]:
    """What differs outside the map slots and the checksum words, by table or address."""
    slots, sums = rom_map.map_slots, rom_map.checksums
    assert slots is not None  # check_against_rom_map
    if len(image) != len(flashed):
        return ["the image's size"]
    ignored = [
        range(slots.base, slots.base + slots.stride * slots.count),
        range(sums.sum_offset, sums.sum_offset + 4),
        range(sums.xor_offset, sums.xor_offset + 4),
    ]
    differs = np.flatnonzero(
        np.frombuffer(image, dtype=np.uint8) != np.frombuffer(flashed, dtype=np.uint8)
    )
    tables = [
        (table.offset, table.offset + table.size, table.id)
        for table in rom_map.tables
        if table.offset is not None
    ]
    named: dict[str, None] = {}
    for offset in differs.tolist():
        if any(offset in span for span in ignored):
            continue
        owner = next((name for start, end, name in tables if start <= offset < end), None)
        named[owner or f"0x{offset & ~0xF:06X}"] = None
    return list(named)


def flash_edits(
    *, spec: RamTables, rom_map: RomMap, flashed: bytes, winner: bytes
) -> list[dict[str, Any]]:
    """The winning RAM table as ROM Editor edits against the flashed image.

    :func:`src.analysis.rom_editor.export_edits` turns them into a checksummed
    image, so what is flashed is what was driven and nothing is typed in again.
    Compare :func:`flashed_table` of that image with ``winner`` before flashing.
    """
    groups: dict[tuple[str, int], list[list[int]]] = {}
    for cell in changes_from_flashed(spec=spec, rom_map=rom_map, flashed=flashed, live=winner):
        groups.setdefault((cell.table, cell.target), []).append([cell.row, cell.col])
    return [
        {"table": table, "slot": spec.window.slot, "cells": cells, "set_raw": raw}
        for (table, raw), cells in groups.items()
    ]


__all__ = [
    "RAM_TABLES_FILE",
    "CellChange",
    "MemoryService",
    "RamTableRefusalError",
    "RamTables",
    "RamWindow",
    "RamWrite",
    "RestartMarker",
    "TableChangePlan",
    "TableLimits",
    "changes_from_flashed",
    "check_against_rom_map",
    "flash_edits",
    "flashed_table",
    "load_ram_tables",
    "plan_table_change",
    "table_from_image",
    "table_id",
]
