"""Which bytes of the ECM's live RAM tables a change may write (W11).

Two programs run tuning tables from RAM, which makes a tuning change possible
without a flash. CANary's own ROM does (W12, :mod:`src.analysis.ecm_receiver`),
and checks each change itself. An UpRev-patched one runs a 2 KiB copy of one map
slot, and its memory service checks nothing: not the address, not the value, not
whether the vehicle is moving. A :class:`TableLayout` says where either keeps its
tables. The limits live here for both, enforced by construction rather than by the
caller's care:

* :func:`plan_table_change` is the only way to get a :class:`TableChangePlan`,
  and :mod:`src.control.ram_table_writer` sends nothing but a plan;
* a plan is the difference between two whole tables, never an address somebody
  typed, so it cannot name a byte outside the window;
* every differing byte must fall in a table the program's layout and ``ram_tables.yaml``
  list, inside its limits, and close enough to the **flashed** cell. Anything
  undecoded is refused;
* all of it together may not lean the engine past ``combined_lean`` at high load
  (:mod:`src.analysis.lean_limit`).

Pure: no transport, no clock. The file's facts belong to one ECM program, so
:func:`load_ram_tables` checks them against that program's ROM map.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import Field, field_validator, model_validator

from src.analysis.flow_correction import FlowCorrection
from src.analysis.lean_limit import (
    FlashSource,
    Leanest,
    LeanLimit,
    LeanLimitError,
    fuel_sources,
    leanest,
    read_sources,
)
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
#: A relative step of this much is the whole flashed cell.
STEP_WHOLE = 1024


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


class CellLimits(FrozenStrictModel):
    """How far a table's cells may go. Raw counts, inside the decode mask."""

    minimum: int = Field(ge=0)
    maximum: int = Field(ge=0)
    #: The most a cell may sit above or below the flashed table, however many
    #: changes led there. Two numbers, because one direction is always the
    #: dangerous one: leaner, or more advance.
    max_increase: int = Field(ge=0)
    max_decrease: int = Field(ge=0)


class TableLimits(CellLimits):
    """One table's limits: CANary's own, and in :attr:`ecm` the ones built into its ROM."""

    table: str = Field(min_length=1)
    #: What the receiver in the ECM checks by itself. Never narrower than CANary's, or a
    #: change CANary allows would be refused by the ECM. Changing these needs a flash.
    ecm: CellLimits
    #: What those two count: raw counts, or 1024ths of the flashed cell, for a table
    #: whose cells differ too much in size for one step to suit them all.
    step: Literal["count", "1024th"] = "count"
    #: A curve the ECM interpolates along: no cell may be below the one before it.
    must_rise: bool = False
    #: In RAM only in CANary's own program; another tuner's reads it from flash.
    canary_only: bool = False
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ordered(self) -> TableLimits:
        if self.minimum > self.maximum:
            raise ValueError(f"{self.table}: minimum {self.minimum} exceeds {self.maximum}")
        ecm = self.ecm
        narrower = [
            name
            for name, inside in (
                ("minimum", ecm.minimum <= self.minimum),
                ("maximum", ecm.maximum >= self.maximum),
                ("max_increase", ecm.max_increase >= self.max_increase),
                ("max_decrease", ecm.max_decrease >= self.max_decrease),
            )
            if not inside
        ]
        if narrower:
            raise ValueError(
                f"{self.table}: the ECM's {', '.join(narrower)} is narrower than CANary's, so the "
                "ECM would refuse what CANary allows"
            )
        if self.step == "1024th" and max(ecm.max_increase, ecm.max_decrease) > STEP_WHOLE:
            raise ValueError(f"{self.table}: a step is more than the whole cell")
        return self

    @property
    def in_ecm(self) -> TableLimits:
        """These limits with the ECM's numbers in place of CANary's."""
        return self.model_copy(update=self.ecm.model_dump())

    def reach(self, flashed: int) -> tuple[int, int]:
        """How far below and above ``flashed`` a cell may go, in counts. The receiver in
        the ECM works it out the same way, rounding down."""
        if self.step == "count":
            return self.max_decrease, self.max_increase
        return (
            flashed * self.max_decrease // STEP_WHOLE,
            flashed * self.max_increase // STEP_WHOLE,
        )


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
    combined_lean: LeanLimit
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


def check_limits_fit(limits: TableLimits, table: Table) -> None:
    """Refuse limits for a table the ROM map does not know well enough."""
    if table.confidence != "verified" or not table.editable:
        raise ValueError(
            f"{limits.table} is not a verified, editable table in the ROM map; a live "
            "write needs at least what an exported ROM needs"
        )
    if limits.ecm.maximum > value_mask(table):  # never below CANary's own
        raise ValueError(f"{limits.table}: maximum {limits.ecm.maximum} does not fit a cell")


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
        if limits.canary_only:
            if table.offset is None:
                raise ValueError(f"{limits.table} is in a map slot, so every program has it in RAM")
            check_limits_fit(limits, table)
            continue
        if table.slot_offset is None:
            raise ValueError(f"{limits.table} is not in a map slot, so it has no RAM copy")
        if table.slots is not None and spec.window.slot not in table.slots:
            raise ValueError(f"{limits.table} does not describe slot {spec.window.slot}")
        check_limits_fit(limits, table)
    for refusal in spec.refused:
        rom_map.table(refusal.table)


def load_ram_tables(path: Path, rom_map: RomMap) -> RamTables:
    """The file at ``path``, checked against the program's own ROM map."""
    spec = load_yaml_model(path, RamTables).model
    check_against_rom_map(spec, rom_map)
    return spec


# ----------------------------------------------------------------- the layout


@dataclass(frozen=True)
class PlacedTable:
    """A table a change may touch, and where the RAM window holds it."""

    limits: TableLimits
    table: Table
    offset: int

    @property
    def end(self) -> int:
        """One past its last byte."""
        return self.offset + self.table.size


@dataclass(frozen=True)
class RefusedSpan:
    """Bytes of the window a change may not touch, and why."""

    table: str
    reason: str
    offset: int
    size: int


@dataclass(frozen=True)
class CopiedSpan:
    """Flash that start-up copies into the window."""

    offset: int
    address: int
    size: int


@dataclass(frozen=True)
class TableLayout:
    """Where one ECM program keeps its live tables, and where it loads them from."""

    calibration_ids: tuple[str, ...]
    rom_map: RomMap
    address: int
    size: int
    #: The most table bytes one request carries.
    max_write_bytes: int
    placed: tuple[PlacedTable, ...]
    copied: tuple[CopiedSpan, ...]
    lean: LeanLimit
    #: Flash the lean limit depends on and the window does not hold.
    lean_sources: tuple[FlashSource, ...]
    refused: tuple[RefusedSpan, ...] = ()
    #: The map slot the window is a copy of, in a program that has map slots.
    slot: int | None = None
    #: The pressure correction of a program that has one. Its gain is a live table.
    flow: FlowCorrection | None = None

    def window(self, read: Callable[[int, int], bytes]) -> bytes:
        """The window as start-up fills it, with flash read by ``read(address, size)``.
        Bytes it copies nothing to are blank."""
        window = bytearray(b"\xff" * self.size)
        for span in self.copied:
            window[span.offset : span.offset + span.size] = read(span.address, span.size)
        return bytes(window)

    def read_lean_inputs(self, read: Callable[[int, int], bytes]) -> dict[str, bytes]:
        """What :func:`plan_table_change` needs from flash beside the window."""
        return read_sources(self.lean_sources, read)

    def owner(self, offset: int) -> PlacedTable:
        """The table the byte at ``offset`` belongs to, or a refusal."""
        for placed in self.placed:
            if placed.offset <= offset < placed.end:
                return placed
        for span in self.refused:
            if span.offset <= offset < span.offset + span.size:
                raise RamTableRefusalError(
                    "refused_table", f"{span.table} may not be changed in RAM. {span.reason}"
                )
        raise RamTableRefusalError(
            "outside_tables",
            f"byte +0x{offset:03X} of the live tables differs, and it is in no table "
            f"{RAM_TABLES_FILE} allows a change to",
        )


def slot_layout(spec: RamTables, rom_map: RomMap) -> TableLayout:
    """The layout of a program that copies a whole map slot (``spec``'s own)."""
    check_against_rom_map(spec, rom_map)
    slots = rom_map.map_slots
    assert slots is not None  # check_against_rom_map
    placed = []
    for limits in spec.tables:
        if limits.canary_only:
            continue
        table = rom_map.table(limits.table)
        assert table.slot_offset is not None  # check_against_rom_map
        placed.append(PlacedTable(limits, table, table.slot_offset))
    refused = []
    for refusal in spec.refused:
        table = rom_map.table(refusal.table)
        if table.slot_offset is not None:
            refused.append(
                RefusedSpan(refusal.table, refusal.reason, table.slot_offset, table.size)
            )
    return TableLayout(
        calibration_ids=tuple(spec.calibration_ids),
        rom_map=rom_map,
        address=spec.window.address,
        size=spec.window.size,
        max_write_bytes=spec.service.max_write_bytes,
        placed=tuple(placed),
        copied=(CopiedSpan(0, slots.slot_base(spec.window.slot), spec.window.size),),
        lean=spec.combined_lean,
        lean_sources=fuel_sources(rom_map, {p.table.id for p in placed}),
        refused=tuple(refused),
        slot=spec.window.slot,
    )


# ------------------------------------------------------------------- the plan


def table_id(table: bytes) -> str:
    """The name a drive's tune goes by while it exists only in RAM."""
    return f"ram-{hashlib.sha256(table).hexdigest()[:12]}"


def flashed_table(image: bytes, layout: TableLayout) -> bytes:
    """The table start-up would load, out of a whole flash image."""
    if len(image) != layout.rom_map.image_size:
        raise RamTableRefusalError(
            "image_size", f"the image is {len(image):,} bytes, not {layout.rom_map.image_size:,}"
        )
    return layout.window(lambda address, size: image[address : address + size])


@dataclass(frozen=True)
class CellChange:
    """One cell the operator is asked to approve."""

    table: str
    row: int
    col: int
    #: Within the live tables.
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
class LiveCell:
    """One cell the ECM runs with a value other than the flashed one."""

    table: str
    row: int
    col: int
    flashed: int
    live: int
    #: In the table's own unit, where its decode is known.
    flashed_value: float | None
    live_value: float | None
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

    layout: TableLayout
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


def _cell(
    offset: int, placed: PlacedTable, flashed: bytes, live: bytes, target: bytes
) -> CellChange:
    limits, table = placed.limits, placed.table
    width = DTYPE_BYTES[table.dtype]
    index = (offset - placed.offset) // width
    start = placed.offset + index * width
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
    down, up = limits.reach(flashed)
    if not flashed - down <= value <= flashed + up:
        raise RamTableRefusalError(
            "too_far",
            f"{where}: {value} is {value - flashed:+d} from the flashed {flashed}; the most "
            f"allowed is -{down} to +{up}",
        )


def _check_rising(placed: PlacedTable, flashed: bytes, target: bytes) -> None:
    """Refuse a curve that falls where the flashed one does not."""
    width = DTYPE_BYTES[placed.table.dtype]
    starts = range(placed.offset, placed.end, width)

    def pair(window: bytes, at: int) -> tuple[bytes, bytes]:
        return window[at - width : at], window[at : at + width]

    for number, at in enumerate(starts[1:], start=1):
        before, after = pair(target, at)
        if after < before and (before, after) != pair(flashed, at):
            row, col = divmod(number, placed.table.cols)
            raise RamTableRefusalError(
                "curve_falls",
                f"{placed.table.id} row {row}, column {col}: "
                f"{int.from_bytes(after, 'big')} is below the cell before it "
                f"({int.from_bytes(before, 'big')}), and this curve may only rise",
            )


def _changed_cells(
    layout: TableLayout, *, flashed: bytes, live: bytes, target: bytes
) -> list[CellChange]:
    """Every cell where ``live`` and ``target`` differ, each checked against ``flashed``."""
    cells: list[CellChange] = []
    for offset, (now, then) in enumerate(zip(live, target, strict=True)):
        if now == then or (cells and offset < cells[-1].offset + cells[-1].width):
            continue
        cells.append(_cell(offset, layout.owner(offset), flashed, live, target))
    for placed in layout.placed:
        if placed.limits.must_rise:
            _check_rising(placed, flashed, target)
    return cells


def _writes(
    layout: TableLayout, live: bytes, target: bytes, cells: list[CellChange]
) -> tuple[RamWrite, ...]:
    """The changed cells as requests: whole cells, joined where adjacent in one table."""
    spans: list[tuple[str, int, int]] = []
    for cell in cells:
        end = cell.offset + cell.width
        if spans:
            table, start, last = spans[-1]
            if (table, last) == (cell.table, cell.offset) and end - start <= layout.max_write_bytes:
                spans[-1] = (table, start, end)
                continue
        spans.append((cell.table, cell.offset, end))
    return tuple(
        RamWrite(layout.address + start, live[start:end], target[start:end])
        for _, start, end in spans
    )


def combined_lean(
    *, layout: TableLayout, flashed: bytes, target: bytes, lean_inputs: Mapping[str, bytes]
) -> Leanest | None:
    """The high-load point where ``target`` gives least fuel against ``flashed``; ``None`` when
    it changes no fuel table."""

    def tables(window: bytes) -> dict[str, bytes]:
        return {placed.table.id: window[placed.offset : placed.end] for placed in layout.placed}

    before, after = tables(flashed), tables(target)
    return leanest(
        layout.lean,
        layout.rom_map,
        lean_inputs,
        before,
        after,
        _correction_lean(layout.flow, before, after),
    )


def _correction_lean(
    flow: FlowCorrection | None, before: Mapping[str, bytes], after: Mapping[str, bytes]
) -> dict[str, float]:
    """What a larger gain of the pressure correction may take away, as a factor."""
    if flow is None:
        return {}
    was, now = (
        1 - flow.most_lean_percent(int.from_bytes(side[flow.gain_table], "big")) / 100
        for side in (before, after)
    )
    return {flow.gain_table: now / was} if now < was else {}


def _check_combined_lean(
    *, layout: TableLayout, flashed: bytes, target: bytes, lean_inputs: Mapping[str, bytes]
) -> None:
    try:  # Going back changes no table against flash, so it passes whatever the flash holds.
        worst = combined_lean(
            layout=layout, flashed=flashed, target=target, lean_inputs=lean_inputs
        )
    except LeanLimitError as exc:
        raise RamTableRefusalError(
            "lean_limit_unknown",
            "how lean these changes make the engine at full pedal could not be worked out "
            f"({exc.detail})",
        ) from exc
    most = layout.lean.max_percent
    if worst is None or worst.percent <= most + 1e-9:
        return
    scale = layout.rom_map.table("load_point_scaler").decode
    milliseconds = "" if scale is None else f" ({scale.apply(round(worst.schedule)):.1f} ms)"
    where = "full pedal" if worst.full_pedal else f"load {worst.load:.0f}{milliseconds}"
    parts = ", ".join(
        f"{layout.rom_map.table(name).tree_label} {percent:+.1f} %"
        for name, percent in sorted(worst.parts.items(), key=lambda part: part[1])
        if abs(percent) >= 0.05
    )
    raise RamTableRefusalError(
        "combined_lean",
        f"together, these changes take {worst.percent:.2f} % of the flashed tune's fuel away at "
        f"{worst.rpm:,.0f} rpm and {where}. At high load the most allowed is {most:g} %. "
        f"What adds up there: {parts}",
    )


def plan_table_change(
    *,
    layout: TableLayout,
    flashed: bytes,
    live: bytes,
    target: bytes,
    lean_inputs: Mapping[str, bytes],
) -> TableChangePlan:
    """The writes that turn ``live`` into ``target``, or a refusal naming the cell.

    ``flashed`` is what start-up loads (:func:`flashed_table`), ``live`` the table
    just read from the ECM, ``target`` the whole table wanted, ``lean_inputs`` what
    :meth:`TableLayout.read_lean_inputs` read from the same flash. A live table that
    is itself outside the limits is refused first: CANary did not put it there,
    so what the ECM is running is not understood.
    """
    for name, table in (("flashed", flashed), ("live", live), ("target", target)):
        if len(table) != layout.size:
            raise RamTableRefusalError(
                "table_size", f"the {name} table is {len(table)} bytes, not {layout.size}"
            )
    try:
        _changed_cells(layout, flashed=flashed, live=flashed, target=live)
    except RamTableRefusalError as exc:
        raise RamTableRefusalError(
            "live_not_understood",
            "the ECM is running neither the flashed table nor an allowed change to it "
            f"({exc.detail})",
        ) from exc
    if target == live:
        raise RamTableRefusalError("nothing_to_change", "the ECM already runs this table")
    # A cell the change leaves alone is inside the limits because the live table is.
    cells = _changed_cells(layout, flashed=flashed, live=live, target=target)
    _check_combined_lean(layout=layout, flashed=flashed, target=target, lean_inputs=lean_inputs)
    return TableChangePlan(
        layout=layout,
        live=live,
        target=target,
        cells=tuple(cells),
        writes=_writes(layout, live, target, cells),
        restores_flashed=target == flashed,
        _token=_PLAN_TOKEN,
    )


def changes_from_flashed(*, layout: TableLayout, flashed: bytes, live: bytes) -> list[LiveCell]:
    """Every cell ``live`` differs from the flashed table in, or a refusal when
    CANary could not have written it."""
    return [
        LiveCell(
            table=cell.table,
            row=cell.row,
            col=cell.col,
            flashed=cell.flashed,
            live=cell.target,
            flashed_value=cell.live_value,
            live_value=cell.target_value,
            unit=cell.unit,
        )
        for cell in _changed_cells(layout, flashed=flashed, live=flashed, target=live)
    ]


def table_from_image(*, layout: TableLayout, image: bytes, flashed_image: bytes | None) -> bytes:
    """The table ``image`` would run, for sending it to RAM instead of flashing it.

    RAM carries only the live tables. An image that also changes something else
    (an injector constant, the torque cap) would be driven without that
    change and then flashed with it, so it is refused and the changes are named.
    ``None`` for ``flashed_image`` means the flashed image is not on hand and this
    was not checked; the caller says so.
    """
    calibration = read_calibration_id(image, layout.rom_map)
    if calibration not in layout.calibration_ids:
        raise RamTableRefusalError(
            "other_program",
            f"the image is calibration {calibration}, not {', '.join(layout.calibration_ids)}",
        )
    table = flashed_table(image, layout)
    if flashed_image is not None:
        outside = _not_carried(layout, image, flashed_image)
        if outside:
            more = f" and {len(outside) - 4} more" if len(outside) > 4 else ""
            raise RamTableRefusalError(
                "needs_a_flash",
                "the image also changes what RAM cannot carry, so driving its table would not "
                f"be driving this image: {', '.join(outside[:4])}{more}",
            )
    return table


def _not_carried(layout: TableLayout, image: bytes, flashed: bytes) -> list[str]:
    """What differs outside the tables (every map slot, where there are slots) and the
    checksum words, by table or address."""
    rom_map = layout.rom_map
    slots, sums = rom_map.map_slots, rom_map.checksums
    if len(image) != len(flashed):
        return ["the image's size"]
    ignored = [
        *(range(span.address, span.address + span.size) for span in layout.copied),
        range(sums.sum_offset, sums.sum_offset + 4),
        range(sums.xor_offset, sums.xor_offset + 4),
    ]
    if slots is not None:
        ignored.append(range(slots.base, slots.base + slots.stride * slots.count))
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


def flash_edits(*, layout: TableLayout, flashed: bytes, winner: bytes) -> list[dict[str, Any]]:
    """The winning RAM table as ROM Editor edits against the flashed image.

    :func:`src.analysis.rom_editor.export_edits` turns them into a checksummed
    image, so what is flashed is what was driven and nothing is typed in again.
    Compare :func:`flashed_table` of that image with ``winner`` before flashing.
    """
    groups: dict[tuple[str, int], list[list[int]]] = {}
    for cell in changes_from_flashed(layout=layout, flashed=flashed, live=winner):
        groups.setdefault((cell.table, cell.live), []).append([cell.row, cell.col])
    slot = {} if layout.slot is None else {"slot": layout.slot}
    return [
        {"table": table, **slot, "cells": cells, "set_raw": raw}
        for (table, raw), cells in groups.items()
    ]


__all__ = [
    "RAM_TABLES_FILE",
    "CellChange",
    "CellLimits",
    "LiveCell",
    "CopiedSpan",
    "MemoryService",
    "PlacedTable",
    "RamTableRefusalError",
    "RamTables",
    "RamWindow",
    "RamWrite",
    "RefusedSpan",
    "RestartMarker",
    "TableChangePlan",
    "TableLayout",
    "TableLimits",
    "STEP_WHOLE",
    "changes_from_flashed",
    "combined_lean",
    "check_against_rom_map",
    "check_limits_fit",
    "flash_edits",
    "flashed_table",
    "load_ram_tables",
    "plan_table_change",
    "slot_layout",
    "table_from_image",
    "table_id",
]
