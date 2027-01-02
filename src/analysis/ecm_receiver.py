"""Put CANary's RAM-table receiver into its ROM (W12.B).

The code is ``firmware/ecm-ram-tables``: compiled, committed, and the same for every
image. What differs is data, written here as one configuration block: where the tables
are, and how far each cell may move. The limits are the ``ecm`` ones in the vehicle's
``ram_tables.yaml``, beside the narrower ones CANary's own planner enforces. Version 3 has
a second block, for :mod:`src.analysis.flow_correction`.

:func:`add_receiver` checks that every byte it is about to change is the factory
program's own, and refuses otherwise. Pure: bytes in, bytes out.
"""

from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import dataclass
from pathlib import Path

from pydantic import Field, model_validator

from src.analysis.flow_correction import STATE_SIZE, FlowCorrection
from src.analysis.lean_limit import fuel_sources
from src.analysis.ram_tables import (
    RAM_END,
    RAM_START,
    CopiedSpan,
    PlacedTable,
    RamTables,
    TableLayout,
    TableLimits,
    check_limits_fit,
    value_mask,
)
from src.analysis.rom_map import DTYPE_BYTES, RomMap, Table
from src.paths import REPO_ROOT
from src.refusal import ReasonedRefusal
from src.strict_model import FrozenStrictModel

MAGIC = 0x434E5259  # "CNRY"
MAX_TABLES = 16
#: Table bytes the receiver takes in one request.
MAX_STAGED_BYTES = 64
_HEAD = struct.Struct(">IHHIIIHHIIIIII")
_TABLE = struct.Struct(">IHHHHHHHHHH")
_ENTRY = struct.Struct(">IIIIII")
#: What the factory service table holds where ours goes: an entry with no handler.
EMPTY_ENTRY = _ENTRY.pack(0x51 << 24, 0, 0, 0, 0, 0)
_BLANK = 0xFF
#: Program and slot sectors: nothing of ours belongs outside the program.
_PROGRAM = range(0x020000, 0x0E0000)


class ReceiverError(ReasonedRefusal, ValueError):
    """An image the receiver will not go into, and why."""


class EngineSpeed(FrozenStrictModel):
    address: int
    rpm_per_count: float = Field(gt=0)


class StartUpHook(FrozenStrictModel):
    address: int
    was: int


class ReceiverService(FrozenStrictModel):
    sid: int = Field(ge=0xBA, le=0xBE)
    map_byte: int
    entry: int
    entry_index: int = Field(ge=0, le=0xFE)
    sessions: int = Field(gt=0, le=0xFFFF)


class FactoryCalls(FrozenStrictModel):
    channel: int
    refuse: int
    reply: int


class OwnTable(FrozenStrictModel):
    """What the vehicle's files would say of a table, for one that only CANary's code has."""

    table: Table
    limits: TableLimits


class LiveTable(FrozenStrictModel):
    id: str = Field(min_length=1)
    offset: int = Field(ge=0)
    #: The factory program's words that name it. Nothing of Nissan's reads one of our own.
    pointers: list[int] = Field(default_factory=list)
    #: Its one flash address, for a table no map slot holds. The recipe's own list has
    #: the others.
    factory: int | None = None
    own: OwnTable | None = None

    @model_validator(mode="after")
    def _read_by_someone(self) -> LiveTable:
        if self.own is None:
            if not self.pointers:
                raise ValueError(f"{self.id}: no program word points at it")
            return self
        named = {self.own.table.id, self.own.limits.table}
        if self.pointers or self.own.table.offset != self.factory or named != {self.id}:
            raise ValueError(f"{self.id}: its own table is another one, or has a pointer")
        return self


class ReceiverSpec(FrozenStrictModel):
    version: int = Field(ge=1, le=0xFFFF)
    #: Where its code is, under ``firmware/``.
    firmware: str = Field(default="ecm-ram-tables", pattern=r"^[a-z0-9/-]+$")
    config: int
    code: int
    state: int
    live: int
    staged: int
    size: int = Field(gt=0, le=0x1000, multiple_of=4)
    max_idle_rpm: int = Field(gt=0, le=1500)
    rpm: EngineSpeed
    speed: int
    start_up_hook: StartUpHook
    service: ReceiverService
    calls: FactoryCalls
    tables: list[LiveTable] = Field(min_length=1, max_length=MAX_TABLES)
    flow: FlowCorrection | None = None

    @model_validator(mode="after")
    def _memory_is_ours(self) -> ReceiverSpec:
        ours = [(self.live, self.size), (self.staged, self.size), (self.state, 0x20)]
        if self.flow is not None:
            ours.append((self.flow.state, STATE_SIZE))
        spans = sorted(ours)
        for start, size in spans:
            if start % 4 or not RAM_START <= start <= RAM_END + 1 - size:
                raise ValueError(f"0x{start:08X} is not an aligned RAM range")
        for (start, size), (after, _) in zip(spans, spans[1:], strict=False):
            if start + size > after:
                raise ValueError("the live, staged and state ranges overlap")
        if self.config + _HEAD.size + MAX_TABLES * _TABLE.size > self.code:
            raise ValueError("the configuration block runs into the code")
        if self.flow is not None and not any(
            t.own is not None and t.id == self.flow.gain_table for t in self.tables
        ):
            raise ValueError(f"no live table of ours is called {self.flow.gain_table}")
        return self

    def limits_of(self, limits: RamTables) -> dict[str, TableLimits]:
        """Every live table's limits: the vehicle's file, and those of our own."""
        own = [t.own.limits for t in self.tables if t.own is not None]
        return {t.table: t for t in [*limits.tables, *own]}


@dataclass(frozen=True)
class ReceiverCode:
    """The compiled receiver and its two entry points."""

    base: int
    start_up: int
    service: int
    source_sha256: str
    code: bytes
    #: What the main cycle calls, for a receiver with a :class:`FlowCorrection`.
    cycle: int | None = None


def load_receiver_code(directory: Path) -> ReceiverCode:
    about = json.loads((directory / "receiver.json").read_text())
    for name, sha256 in about.get("sources", {"receiver.c": about["source_sha256"]}).items():
        if hashlib.sha256((directory / name).read_bytes()).hexdigest() != sha256:
            raise ReceiverError(
                "stale_receiver",
                f"{Path(name).name} changed since receiver.bin was built; run build.sh",
            )
    return ReceiverCode(
        base=int(about["base"], 16),
        start_up=int(about["start_up"], 16),
        service=int(about["service"], 16),
        source_sha256=about["source_sha256"],
        code=(directory / "receiver.bin").read_bytes(),
        cycle=int(about["cycle"], 16) if "cycle" in about else None,
    )


def receiver_code(spec: ReceiverSpec) -> ReceiverCode:
    """The compiled receiver ``spec`` is for."""
    return load_receiver_code(REPO_ROOT / "firmware" / spec.firmware)


@dataclass(frozen=True)
class _Placed:
    """One live table: where it is, and the limits the ECM holds it to."""

    spec: LiveTable
    homes: tuple[int, ...]
    cells: int
    width: int
    mask: int
    limits: tuple[int, int, int, int, int, int]

    @property
    def end(self) -> int:
        return self.spec.offset + self.cells * self.width


def _place(
    spec: ReceiverSpec, homes: dict[str, list[int]], limits: RamTables, rom_map: RomMap
) -> list[_Placed]:
    allowed = spec.limits_of(limits)
    decoded = {t.id: t for t in rom_map.tables}
    decoded |= {t.id: t.own.table for t in spec.tables if t.own is not None}
    missing = {t.id for t in spec.tables} ^ set(allowed)
    if missing:
        raise ReceiverError(
            "tables_disagree",
            f"the receiver and the limits file do not list the same tables: {sorted(missing)}",
        )
    placed = []
    for table in spec.tables:
        limit, known = allowed[table.id], decoded[table.id]
        check_limits_fit(limit, known)
        ecm = limit.ecm
        width = DTYPE_BYTES[known.dtype]
        one = _Placed(
            spec=table,
            homes=tuple(homes[table.id]),
            cells=known.size // width,
            width=width,
            mask=value_mask(known),
            limits=(
                ecm.minimum,
                ecm.maximum,
                ecm.max_increase,
                ecm.max_decrease,
                int(limit.step == "1024th"),
                int(limit.must_rise),
            ),
        )
        if table.offset % width or one.end > spec.size:
            raise ReceiverError("bad_layout", f"{table.id} does not fit the live range")
        placed.append(one)
    in_order = sorted(placed, key=lambda t: t.spec.offset)
    for first, second in zip(in_order, in_order[1:], strict=False):
        if first.end > second.spec.offset:
            raise ReceiverError("bad_layout", f"{first.spec.id} runs into {second.spec.id}")
    # The code walks them in this order to fill the gaps between them.
    return in_order


def _config_block(spec: ReceiverSpec, tables: list[_Placed]) -> bytes:
    head = _HEAD.pack(
        MAGIC,
        spec.version,
        len(tables),
        spec.live,
        spec.staged,
        spec.state,
        spec.size,
        int(spec.max_idle_rpm / spec.rpm.rpm_per_count),
        spec.rpm.address,
        spec.speed,
        spec.start_up_hook.was,
        spec.calls.channel,
        spec.calls.refuse,
        spec.calls.reply,
    )
    return head + b"".join(
        _TABLE.pack(t.homes[0], t.spec.offset, t.cells, t.width, t.mask, *t.limits) for t in tables
    )


#: The configuration block, whole: its head and room for every table.
CONFIG_SIZE = _HEAD.size + MAX_TABLES * _TABLE.size
#: Where a table's entry stops saying where it is and starts saying its limits.
_LIMITS_AT = struct.calcsize(">IHHHH")


def receiver_config(spec: ReceiverSpec, limits: RamTables, rom_map: RomMap) -> bytes:
    """The configuration block an ECM with this receiver holds. ``rom_map`` is the map of
    CANary's own ROM, where each live table sits at the address start-up loads it from."""
    block = _config_block(spec, _place(spec, _homes(spec, rom_map), limits, rom_map))
    return block.ljust(CONFIG_SIZE, bytes([_BLANK]))


def same_layout(held: bytes, expected: bytes) -> bool:
    """Whether two configuration blocks put the same tables in the same places.

    Their limits may differ: CANary and the ECM each hold a change to their own, so the
    narrower one decides, and a ROM built with other limits is still this receiver.
    """
    return len(held) == len(expected) and _without_limits(held) == _without_limits(expected)


def _without_limits(block: bytes) -> bytes:
    entries = [block[at : at + _LIMITS_AT] for at in range(_HEAD.size, CONFIG_SIZE, _TABLE.size)]
    return block[: _HEAD.size] + b"".join(entries)


def receiver_version(image: bytes, spec: ReceiverSpec) -> int | None:
    """The version of the receiver in ``image``, or ``None`` without one."""
    block = image[spec.config : spec.config + _HEAD.size]
    if len(block) < _HEAD.size:
        return None
    magic, version, *_ = _HEAD.unpack(block)
    return int(version) if magic == MAGIC else None


def receiver_layout(spec: ReceiverSpec, limits: RamTables, rom_map: RomMap) -> TableLayout:
    """Where CANary's ROM keeps its live tables; ``rom_map`` as :func:`receiver_config`'s."""
    homes = _homes(spec, rom_map)
    placed, copied = [], []
    for one in _place(spec, homes, limits, rom_map):
        table = rom_map.table(one.spec.id)
        placed.append(PlacedTable(spec.limits_of(limits)[table.id], table, one.spec.offset))
        copied.append(CopiedSpan(one.spec.offset, one.homes[0], table.size))
    return TableLayout(
        calibration_ids=tuple(rom_map.calibration_ids),
        rom_map=rom_map,
        address=spec.live,
        size=spec.size,
        max_write_bytes=MAX_STAGED_BYTES,
        placed=tuple(placed),
        copied=tuple(copied),
        lean=limits.combined_lean,
        lean_sources=fuel_sources(rom_map, {p.table.id for p in placed}),
        flow=spec.flow,
    )


def _homes(spec: ReceiverSpec, rom_map: RomMap) -> dict[str, list[int]]:
    homes = {}
    for table in spec.tables:
        home = rom_map.table(table.id).offset
        if home is None:
            raise ReceiverError(
                "not_the_factory_program", f"{table.id} has no flash address of its own in this map"
            )
        homes[table.id] = [home]
    return homes


def table_sum(window: bytes) -> int:
    """The receiver's sum of a whole set of tables (firmware/ecm-ram-tables/README.md)."""
    total = 0x811C9DC5
    for (word,) in struct.iter_unpack(">I", window):
        total = (total ^ word) * 0x01000193 & 0xFFFFFFFF
        total ^= total >> 16
    return total


class _Patch:
    """Writes that each check what they replace."""

    def __init__(self, image: bytes) -> None:
        self.image = bytearray(image)

    def replace(self, at: int, was: bytes, now: bytes, what: str) -> None:
        if at not in _PROGRAM or at + len(now) > _PROGRAM.stop or len(was) != len(now):
            raise ReceiverError("outside_the_program", f"{what} at 0x{at:06X}")
        if self.image[at : at + len(was)] != was:
            raise ReceiverError("not_the_factory_program", f"0x{at:06X} is not {what}")
        self.image[at : at + len(now)] = now

    def fill(self, at: int, data: bytes, what: str) -> None:
        self.replace(at, bytes([_BLANK]) * len(data), data, f"blank, for {what}")

    def word(self, at: int, was: int, now: int, what: str) -> None:
        self.replace(at, struct.pack(">I", was), struct.pack(">I", now), what)


def add_receiver(  # noqa: PLR0913
    image: bytes,
    spec: ReceiverSpec,
    homes: dict[str, list[int]],
    limits: RamTables,
    rom_map: RomMap,
    code: ReceiverCode,
) -> bytes:
    """``image`` with the receiver in it. ``homes`` is each table's factory addresses.
    The checksums are the caller's to rewrite."""
    if code.base != spec.code:
        raise ReceiverError("wrong_base", f"built for 0x{code.base:06X}, not 0x{spec.code:06X}")
    tables = _place(spec, homes, limits, rom_map)
    for table in tables:
        size = table.cells * table.width
        copies = {bytes(image[home : home + size]) for home in table.homes}
        if len(copies) != 1:
            raise ReceiverError(
                "copies_differ", f"{table.spec.id}'s factory copies are not the same table"
            )
    patch = _Patch(image)
    patch.fill(spec.config, _config_block(spec, tables), "the configuration block")
    patch.fill(spec.code, code.code, "the receiver")
    for table in tables:
        for at in table.spec.pointers:
            home = struct.unpack_from(">I", image, at)[0]
            if home not in table.homes:
                raise ReceiverError(
                    "not_the_factory_program", f"0x{at:06X} does not point at {table.spec.id}"
                )
            patch.word(at, home, spec.live + table.spec.offset, f"a pointer to {table.spec.id}")
    hook, service = spec.start_up_hook, spec.service
    patch.word(hook.address, hook.was, code.start_up, "the start-up call")
    patch.replace(service.map_byte, b"\xff", bytes([service.entry_index]), "an unused service")
    ours = _ENTRY.pack((service.sid | 0x40) << 24, service.sessions << 16, 0, code.service, 0, 0)
    patch.replace(service.entry, EMPTY_ENTRY, ours, "the empty service entry")
    _add_flow(patch, spec, code)
    return bytes(patch.image)


def _add_flow(patch: _Patch, spec: ReceiverSpec, code: ReceiverCode) -> None:
    flow = spec.flow
    if (flow is None) != (code.cycle is None):
        raise ReceiverError("wrong_code", "the recipe and the code disagree on the flow correction")
    if flow is None or code.cycle is None:
        return
    at, entry = flow.slot_entry
    if patch.image[at : at + len(entry)] != entry:
        raise ReceiverError(
            "no_receive_slot",
            f"the calibration does not take the pressure message in (0x{at:06X}), so the "
            "correction would never have a reading",
        )
    gain = next(t.offset for t in spec.tables if t.id == flow.gain_table)
    patch.fill(flow.config, flow.block(spec.live + gain), "the flow correction's numbers")
    patch.word(flow.hook.address, flow.hook.was, code.cycle, "the main cycle's injector flow")
