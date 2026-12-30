"""Put CANary's RAM-table receiver into its ROM (W12.B).

The code is ``firmware/ecm-ram-tables``: compiled, committed, and the same for every
image. What differs is data, written here as one configuration block: where the tables
are, and how far each cell may move. The limits come from the vehicle's
``ram_tables.yaml``, the file CANary's own planner enforces, so the ECM and CANary cannot
hold different ones.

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

from src.analysis.ram_tables import RAM_END, RAM_START, RamTables, value_mask
from src.analysis.rom_map import DTYPE_BYTES, RomMap
from src.refusal import ReasonedRefusal
from src.strict_model import FrozenStrictModel

MAGIC = 0x434E5259  # "CNRY"
MAX_TABLES = 8
_HEAD = struct.Struct(">IHHIIIHHIIIIII")
_TABLE = struct.Struct(">IHHHHHHHH")
_ENTRY = struct.Struct(">IIIIII")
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


class LiveTable(FrozenStrictModel):
    id: str = Field(min_length=1)
    offset: int = Field(ge=0)
    pointers: list[int] = Field(min_length=1)


class ReceiverSpec(FrozenStrictModel):
    version: int = Field(ge=1, le=0xFFFF)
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

    @model_validator(mode="after")
    def _memory_is_ours(self) -> ReceiverSpec:
        spans = sorted(((self.live, self.size), (self.staged, self.size), (self.state, 0x20)))
        for start, size in spans:
            if start % 4 or not RAM_START <= start <= RAM_END + 1 - size:
                raise ValueError(f"0x{start:08X} is not an aligned RAM range")
        for (start, size), (after, _) in zip(spans, spans[1:], strict=False):
            if start + size > after:
                raise ValueError("the live, staged and state ranges overlap")
        if self.config + _HEAD.size + MAX_TABLES * _TABLE.size > self.code:
            raise ValueError("the configuration block runs into the code")
        return self


@dataclass(frozen=True)
class ReceiverCode:
    """The compiled receiver and its two entry points."""

    base: int
    start_up: int
    service: int
    source_sha256: str
    code: bytes


def load_receiver_code(directory: Path) -> ReceiverCode:
    about = json.loads((directory / "receiver.json").read_text())
    code = ReceiverCode(
        base=int(about["base"], 16),
        start_up=int(about["start_up"], 16),
        service=int(about["service"], 16),
        source_sha256=about["source_sha256"],
        code=(directory / "receiver.bin").read_bytes(),
    )
    source = hashlib.sha256((directory / "receiver.c").read_bytes()).hexdigest()
    if source != code.source_sha256:
        raise ReceiverError(
            "stale_receiver", "receiver.c changed since receiver.bin was built; run build.sh"
        )
    return code


@dataclass(frozen=True)
class _Placed:
    """One live table: where it is, and the limits the ECM holds it to."""

    spec: LiveTable
    homes: tuple[int, ...]
    cells: int
    width: int
    mask: int
    limits: tuple[int, int, int, int]

    @property
    def end(self) -> int:
        return self.spec.offset + self.cells * self.width


def _place(
    spec: ReceiverSpec, homes: dict[str, list[int]], limits: RamTables, rom_map: RomMap
) -> list[_Placed]:
    allowed = {t.table: t for t in limits.tables}
    decoded = {t.id: t for t in rom_map.tables}
    missing = {t.id for t in spec.tables} ^ set(allowed)
    if missing:
        raise ReceiverError(
            "tables_disagree",
            f"the receiver and the limits file do not list the same tables: {sorted(missing)}",
        )
    placed = []
    for table in spec.tables:
        limit, known = allowed[table.id], decoded[table.id]
        width = DTYPE_BYTES[known.dtype]
        one = _Placed(
            spec=table,
            homes=tuple(homes[table.id]),
            cells=known.size // width,
            width=width,
            mask=value_mask(known),
            limits=(limit.minimum, limit.maximum, limit.max_increase, limit.max_decrease),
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
    empty = _ENTRY.pack((0x51) << 24, 0, 0, 0, 0, 0)
    ours = _ENTRY.pack((service.sid | 0x40) << 24, service.sessions << 16, 0, code.service, 0, 0)
    patch.replace(service.entry, empty, ours, "the empty service entry")
    return bytes(patch.image)
