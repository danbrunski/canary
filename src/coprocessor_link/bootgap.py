"""Boot-gap blocks, encoding 1 (docs/coprocessor-link.md §7).

The MCU records the bus into 8192-byte slots from reset. A slot starts with a
24-byte block header and carries records: a header byte (kind in bits 7-6,
index in bits 5-0), the µs since the previous record as an unsigned LEB128
varint, and a body that depends on the kind.

This module is the format only: records in, bytes out, and the other way. Which
frame becomes a FULL and which a DELTA, and when a block closes, is the
encoder's choice (the firmware's, and the fake MCU's in
``tests/coprocessor_link_fake.py``); :func:`decode_block` accepts any choice the
format allows and refuses what it does not: a DELTA naming an index no FULL in
the block assigned, a block whose CRC does not match, a varint that is not the
shortest form (it would not re-encode to the same bytes).

Layer 0.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntEnum, IntFlag

from src.coprocessor_link.errors import BootgapBlockCrcError, BootgapBlockError, EncodeError
from src.coprocessor_link.frames import crc32
from src.coprocessor_link.messages import pack

BLOCK_MAGIC = b"BG"
ENCODING = 1
BLOCK_HEADER_BYTES = 24
SLOT_BYTES = 8192
SLOTS = 64
HEAD_SLOTS = 32
#: Index 63 on a FULL assigns no index (the table is full); 0-62 are real.
NO_INDEX = 63
MAX_INDEXES = 63


class BlockFlag(IntFlag):
    HEAD = 1 << 0
    TAIL = 1 << 1
    CLOSED = 1 << 2
    AFTER_WRAP = 1 << 3


class _Kind(IntEnum):
    FULL = 0
    DELTA = 1
    ANALOG = 2
    EVENT = 3


class EventKind(IntEnum):
    FIFO_LOST = 0
    BUS_ERROR = 1
    FRAMES_DROPPED = 2
    PAD = 3


# ---- varints --------------------------------------------------------------


def encode_varint(value: int) -> bytes:
    if not 0 <= value < 1 << 64:
        raise EncodeError(f"varint {value} is outside u64")
    out = bytearray()
    while True:
        low = value & 0x7F
        value >>= 7
        if value:
            out.append(low | 0x80)
        else:
            out.append(low)
            return bytes(out)


def decode_varint(data: bytes, pos: int) -> tuple[int, int]:
    """``(value, next_pos)``. Refuses a truncated, overlong or non-shortest varint."""
    value = 0
    shift = 0
    start = pos
    while True:
        if pos >= len(data):
            raise BootgapBlockError(f"varint at record offset {start} runs off the block")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            break
        shift += 7
        if shift >= 70:
            raise BootgapBlockError(f"varint at record offset {start} is over 10 bytes")
    if byte == 0 and pos - start > 1:
        raise BootgapBlockError(f"varint at record offset {start} is not the shortest form")
    if value >= 1 << 64:
        raise BootgapBlockError(f"varint at record offset {start} overflows u64")
    return value, pos


# ---- records --------------------------------------------------------------


@dataclass(frozen=True)
class FullRecord:
    """A whole frame. ``index`` 0-62 assigns that index to the ID for the rest of the block."""

    index: int
    dt: int
    id: int
    extended: bool
    data: bytes
    rtr: bool = False

    @property
    def dlc(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class DeltaRecord:
    """The previous frame of ``index``, with the bytes of ``mask`` replaced by ``changed``."""

    index: int
    dt: int
    mask: int
    changed: bytes


@dataclass(frozen=True)
class AnalogRecord:
    """One ADC set of the boot plan (§6, section 2): ``codes`` for the channels of ``mask``."""

    dt: int
    mask: int
    codes: tuple[int, ...]
    index: int = 0


@dataclass(frozen=True)
class FifoLostEvent:
    dt: int
    count: int


@dataclass(frozen=True)
class BusErrorEvent:
    dt: int
    code: int


@dataclass(frozen=True)
class FramesDroppedEvent:
    dt: int
    count: int


@dataclass(frozen=True)
class PadEvent:
    """The block ends here. Nothing may follow it inside ``used``."""

    dt: int = 0


Record = (
    FullRecord
    | DeltaRecord
    | AnalogRecord
    | FifoLostEvent
    | BusErrorEvent
    | FramesDroppedEvent
    | PadEvent
)


def _head(kind: _Kind, index: int, dt: int) -> bytes:
    if not 0 <= index < 64:
        raise EncodeError(f"record index {index} does not fit 6 bits")
    return bytes([kind << 6 | index]) + encode_varint(dt)


def encode_record(rec: Record) -> bytes:
    if isinstance(rec, FullRecord):
        if len(rec.data) > 15:
            raise EncodeError(f"a FULL record carries at most 15 data bytes, got {len(rec.data)}")
        idw = rec.id | (1 << 29 if rec.extended else 0)
        dlc = len(rec.data) | (0x10 if rec.rtr else 0)
        if not 0 <= rec.id < (1 << 29 if rec.extended else 1 << 11):
            raise EncodeError(f"CAN id {rec.id:#x} does not fit its width")
        return _head(_Kind.FULL, rec.index, rec.dt) + encode_varint(idw) + bytes([dlc]) + rec.data
    if isinstance(rec, DeltaRecord):
        if len(rec.changed) != rec.mask.bit_count():
            raise EncodeError(
                f"DELTA mask {rec.mask:#04x} marks {rec.mask.bit_count()} byte(s), "
                f"{len(rec.changed)} given"
            )
        return _head(_Kind.DELTA, rec.index, rec.dt) + pack("<B", rec.mask) + rec.changed
    if isinstance(rec, AnalogRecord):
        if len(rec.codes) != rec.mask.bit_count():
            raise EncodeError(
                f"ANALOG mask {rec.mask:#04x} names {rec.mask.bit_count()} channel(s), "
                f"{len(rec.codes)} codes given"
            )
        return (
            _head(_Kind.ANALOG, rec.index, rec.dt)
            + pack("<B", rec.mask)
            + pack(f"<{len(rec.codes)}H", *rec.codes)
        )
    if isinstance(rec, FifoLostEvent):
        return _head(_Kind.EVENT, EventKind.FIFO_LOST, rec.dt) + encode_varint(rec.count)
    if isinstance(rec, BusErrorEvent):
        return _head(_Kind.EVENT, EventKind.BUS_ERROR, rec.dt) + pack("<B", rec.code)
    if isinstance(rec, FramesDroppedEvent):
        return _head(_Kind.EVENT, EventKind.FRAMES_DROPPED, rec.dt) + encode_varint(rec.count)
    return _head(_Kind.EVENT, EventKind.PAD, rec.dt)


# ---- block ----------------------------------------------------------------


@dataclass(frozen=True)
class BlockHeader:
    flags: int
    block_seq: int
    base_us: int
    used: int
    n_records: int
    crc: int

    @property
    def closed(self) -> bool:
        return bool(self.flags & BlockFlag.CLOSED)

    @property
    def flag_names(self) -> tuple[str, ...]:
        return tuple(f.name or "" for f in BlockFlag if self.flags & f)


def encode_block_header(h: BlockHeader) -> bytes:
    return pack(
        "<2sBBIQHHI",
        BLOCK_MAGIC,
        ENCODING,
        h.flags,
        h.block_seq,
        h.base_us,
        h.used,
        h.n_records,
        h.crc,
    )


def decode_block_header(data: bytes) -> BlockHeader:
    """Read the 24 bytes at the start of a slot, which the Pi does for every slot first."""
    if len(data) < BLOCK_HEADER_BYTES:
        raise BootgapBlockError(f"block header needs {BLOCK_HEADER_BYTES} bytes, got {len(data)}")
    magic, encoding, flags, seq, base, used, n, crc = struct.unpack_from("<2sBBIQHHI", data)
    if magic != BLOCK_MAGIC:
        raise BootgapBlockError(f"block magic {magic.hex()}, expected {BLOCK_MAGIC.hex()}")
    if encoding != ENCODING:
        raise BootgapBlockError(f"block encoding {encoding}, this decoder reads {ENCODING}")
    if flags & 0xF0:
        raise BootgapBlockError(f"block flags {flags:#04x} set bits above 3")
    return BlockHeader(flags, seq, base, used, n, crc)


@dataclass(frozen=True)
class BootgapCanFrame:
    """A frame as it was on the bus, at an absolute ``mcu_us``."""

    t_us: int
    id: int
    extended: bool
    rtr: bool
    data: bytes
    #: The index the frame's FULL assigned, or ``None`` when the table was full.
    index: int | None


@dataclass(frozen=True)
class BootgapBlock:
    header: BlockHeader
    records: tuple[Record, ...]

    def can_frames(self) -> list[BootgapCanFrame]:
        """Every CAN frame in the block, DELTAs expanded, at absolute ``mcu_us``."""
        return expand_frames(self.header.base_us, self.records)

    def analog_sets(self) -> list[tuple[int, int, tuple[int, ...]]]:
        """``(t_us, mask, codes)`` of every ADC record."""
        t = self.header.base_us
        out = []
        for rec in self.records:
            t += rec.dt
            if isinstance(rec, AnalogRecord):
                out.append((t, rec.mask, rec.codes))
        return out


def expand_frames(base_us: int, records: tuple[Record, ...]) -> list[BootgapCanFrame]:
    table: dict[int, tuple[int, bool, bool, bytes]] = {}
    t = base_us
    out: list[BootgapCanFrame] = []
    for rec in records:
        t += rec.dt
        if isinstance(rec, FullRecord):
            index = None if rec.index == NO_INDEX else rec.index
            if index is not None:
                table[index] = (rec.id, rec.extended, rec.rtr, rec.data)
            out.append(BootgapCanFrame(t, rec.id, rec.extended, rec.rtr, rec.data, index))
        elif isinstance(rec, DeltaRecord):
            if rec.index not in table:
                raise BootgapBlockError(f"DELTA names index {rec.index}, which no FULL assigned")
            can_id, extended, rtr, data = table[rec.index]
            changed = iter(rec.changed)
            new = bytearray(data)
            for i in range(8):
                if rec.mask >> i & 1:
                    if i >= len(new):
                        raise BootgapBlockError(
                            f"DELTA changes byte {i} of a {len(data)}-byte frame "
                            f"(index {rec.index})"
                        )
                    new[i] = next(changed)
            table[rec.index] = (can_id, extended, rtr, bytes(new))
            out.append(BootgapCanFrame(t, can_id, extended, rtr, bytes(new), rec.index))
    return out


def encode_block(flags: int, block_seq: int, base_us: int, records: tuple[Record, ...]) -> bytes:
    """Header and records. The CRC covers the record bytes and is 0 while the block is open."""
    body = b"".join(encode_record(r) for r in records)
    closed = bool(flags & BlockFlag.CLOSED)
    header = BlockHeader(
        flags, block_seq, base_us, len(body), len(records), crc32(body) if closed else 0
    )
    block = encode_block_header(header) + body
    # A block that cannot decode back is a bug in the records, caught where it is written.
    decode_block(block)
    return block


def decode_block(data: bytes) -> BootgapBlock:
    """Decode a slot's block. Bytes past ``used`` (the rest of the slot) are ignored."""
    header = decode_block_header(data)
    end = BLOCK_HEADER_BYTES + header.used
    if len(data) < end:
        raise BootgapBlockError(f"block header says used={header.used}, {len(data) - 24} given")
    body = bytes(data[BLOCK_HEADER_BYTES:end])
    if header.closed:
        if crc32(body) != header.crc:
            raise BootgapBlockCrcError(f"CRC-32 {header.crc:#010x}, computed {crc32(body):#010x}")
    elif header.crc:
        raise BootgapBlockError("an open block's CRC is 0")
    records = _decode_records(body)
    if len(records) != header.n_records:
        raise BootgapBlockError(f"header says {header.n_records} records, found {len(records)}")
    block = BootgapBlock(header, records)
    expand_frames(header.base_us, records)  # refuses a DELTA with no FULL before it
    return block


def _decode_records(body: bytes) -> tuple[Record, ...]:
    out: list[Record] = []
    pos = 0
    while pos < len(body):
        if out and isinstance(out[-1], PadEvent):
            raise BootgapBlockError(f"{len(body) - pos} byte(s) follow the PAD record")
        head = body[pos]
        pos += 1
        kind, index = _Kind(head >> 6), head & 0x3F
        dt, pos = decode_varint(body, pos)
        if kind is _Kind.FULL:
            idw, pos = decode_varint(body, pos)
            extended = bool(idw >> 29 & 1)
            if idw >> 30:
                raise BootgapBlockError(f"FULL id word {idw:#x} sets bits above 29")
            can_id = idw & 0x1FFF_FFFF
            if not extended and can_id >= 1 << 11:
                raise BootgapBlockError(f"standard id {can_id:#x} over 11 bits")
            dlc_byte = _take(body, pos, 1)[0]
            pos += 1
            if dlc_byte & 0xE0:
                raise BootgapBlockError(f"FULL dlc byte {dlc_byte:#04x} sets reserved bits")
            data = _take(body, pos, dlc_byte & 0x0F)
            pos += len(data)
            out.append(FullRecord(index, dt, can_id, extended, data, bool(dlc_byte & 0x10)))
        elif kind is _Kind.DELTA:
            mask = _take(body, pos, 1)[0]
            pos += 1
            changed = _take(body, pos, mask.bit_count())
            pos += len(changed)
            out.append(DeltaRecord(index, dt, mask, changed))
        elif kind is _Kind.ANALOG:
            if index:
                raise BootgapBlockError(f"ANALOG index {index}; only 0 (one ADC set) is defined")
            mask = _take(body, pos, 1)[0]
            pos += 1
            raw = _take(body, pos, 2 * mask.bit_count())
            pos += len(raw)
            out.append(AnalogRecord(dt, mask, struct.unpack(f"<{len(raw) // 2}H", raw)))
        else:
            event = _event(index)
            if event is EventKind.FIFO_LOST:
                count, pos = decode_varint(body, pos)
                out.append(FifoLostEvent(dt, count))
            elif event is EventKind.BUS_ERROR:
                out.append(BusErrorEvent(dt, _take(body, pos, 1)[0]))
                pos += 1
            elif event is EventKind.FRAMES_DROPPED:
                count, pos = decode_varint(body, pos)
                out.append(FramesDroppedEvent(dt, count))
            else:
                out.append(PadEvent(dt))
    return tuple(out)


def _event(index: int) -> EventKind:
    try:
        return EventKind(index)
    except ValueError:
        raise BootgapBlockError(f"EVENT {index} is not defined in encoding 1") from None


def _take(body: bytes, pos: int, n: int) -> bytes:
    if pos + n > len(body):
        raise BootgapBlockError(f"record at offset {pos} needs {n} byte(s), {len(body) - pos} left")
    return body[pos : pos + n]


__all__ = [
    "AnalogRecord",
    "BlockFlag",
    "BlockHeader",
    "BootgapBlock",
    "BootgapCanFrame",
    "BusErrorEvent",
    "DeltaRecord",
    "EventKind",
    "FifoLostEvent",
    "FramesDroppedEvent",
    "FullRecord",
    "PadEvent",
    "Record",
    "decode_block",
    "decode_block_header",
    "decode_varint",
    "encode_block",
    "encode_block_header",
    "encode_record",
    "encode_varint",
]
