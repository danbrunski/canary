"""Frames, link headers and whole transactions (docs/coprocessor-link.md §3, §4).

``encode_frame`` and ``decode_frame`` are exact inverses over every valid frame.
``decode_frame`` checks, in this order: enough bytes, ``payload_len`` against
the bytes given and against 1024, the CRC-32, ``seq`` not 0, the type, and then
the payload, so each failure is named by the first thing wrong with the frame
and a corrupt frame can never be mistaken for an unknown type.

Both header decoders check the all-zero MISO case first, then magic, then the
CRC, then the version: a flipped bit in a header must read as a header error
and not as a protocol change.

Layer 0.
"""

from __future__ import annotations

import binascii
import struct
import zlib
from dataclasses import dataclass
from enum import IntFlag

from src.coprocessor_link.errors import (
    PROTOCOL_VERSION,
    EncodeError,
    FrameCrcError,
    FrameLengthError,
    FrameSeqError,
    HeaderError,
    NoCoprocessorError,
    TruncatedFrameError,
    UnknownTypeError,
    VersionError,
    WrongDirectionError,
)
from src.coprocessor_link.messages import (
    MAX_PAYLOAD,
    Direction,
    Message,
    Reader,
    message_class,
    pack,
    type_name,
)

HEADER_BYTES = 16
FRAME_OVERHEAD = 10
MAX_FRAME_BYTES = MAX_PAYLOAD + FRAME_OVERHEAD
MAX_TRANSACTION_BYTES = 1052
MIN_GAP_US = 20
MAX_SEQ = 0xFFFF
MCU_MAGIC = b"CN"
PI_MAGIC = b"PI"


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE: poly 0x1021, init 0xFFFF, no reflection (§4.1)."""
    return binascii.crc_hqx(data, 0xFFFF)


def crc32(data: bytes) -> int:
    """CRC-32/ISO-HDLC, the zlib CRC (§4.1)."""
    return zlib.crc32(data)


def next_seq(seq: int) -> int:
    """The sequence number after ``seq``: 1…65535 then 1 again; 0 means "none"."""
    return 1 if seq >= MAX_SEQ else seq + 1


# ---- frames ---------------------------------------------------------------


@dataclass(frozen=True)
class Frame:
    """One frame: ``seq``, the ``flags`` byte (0 in v1, kept so a decode re-encodes), a message."""

    seq: int
    message: Message
    flags: int = 0

    def __post_init__(self) -> None:
        if not 1 <= self.seq <= MAX_SEQ:
            raise EncodeError(f"frame seq {self.seq} is outside 1..{MAX_SEQ}")

    @property
    def type(self) -> int:
        return self.message.TYPE

    @property
    def type_name(self) -> str:
        return type_name(self.message.TYPE)


def encode_frame(frame: Frame) -> bytes:
    payload = frame.message.encode_payload()
    if len(payload) > MAX_PAYLOAD:
        raise EncodeError(f"{frame.type_name} payload is {len(payload)} bytes, over {MAX_PAYLOAD}")
    body = pack("<BBHH", frame.message.TYPE, frame.flags, frame.seq, len(payload)) + payload
    return body + struct.pack("<I", crc32(body))


def decode_frame(data: bytes, *, expect: Direction | None = None) -> Frame:
    """Decode exactly one frame. ``expect`` refuses a type from the other side."""
    if len(data) < FRAME_OVERHEAD:
        raise TruncatedFrameError(f"{len(data)} bytes, a frame is at least {FRAME_OVERHEAD}")
    frame_type, flags, seq, payload_len = struct.unpack_from("<BBHH", data)
    if payload_len > MAX_PAYLOAD:
        raise FrameLengthError(f"payload_len {payload_len} over {MAX_PAYLOAD}")
    if len(data) < payload_len + FRAME_OVERHEAD:
        raise TruncatedFrameError(
            f"{len(data)} bytes given, payload_len {payload_len} needs "
            f"{payload_len + FRAME_OVERHEAD}"
        )
    if len(data) != payload_len + FRAME_OVERHEAD:
        raise FrameLengthError(
            f"{len(data)} bytes given, payload_len {payload_len} makes "
            f"{payload_len + FRAME_OVERHEAD}"
        )
    (crc,) = struct.unpack_from("<I", data, 6 + payload_len)
    if crc != crc32(data[: 6 + payload_len]):
        raise FrameCrcError(
            f"CRC-32 {crc:#010x}, computed {crc32(data[: 6 + payload_len]):#010x} "
            f"(type {frame_type:#04x}, seq {seq})"
        )
    if seq == 0:
        raise FrameSeqError("seq 0 means none and is never on a frame")
    cls = message_class(frame_type)
    if cls is None:
        raise UnknownTypeError(f"frame type {frame_type:#04x}", frame_type=frame_type, seq=seq)
    if expect is not None and cls.DIRECTION is not expect:
        raise WrongDirectionError(
            f"{type_name(frame_type)} is {cls.DIRECTION.name}, expected {expect.name}",
            frame_type=frame_type,
            seq=seq,
        )
    reader = Reader(data[6 : 6 + payload_len], frame_type=frame_type, seq=seq)
    return Frame(seq, cls.decode_payload(reader), flags)


# ---- link headers ---------------------------------------------------------


class McuFlag(IntFlag):
    DATA_PENDING = 1 << 0
    CONFIG_VALID = 1 << 1
    BOOTGAP_RECORDING = 1 << 2
    BOOTGAP_FROZEN = 1 << 3
    KLINE_COMMAND = 1 << 4
    DROPS = 1 << 5
    FRESH_BOOT = 1 << 6


_MCU_HEADER = struct.Struct("<2sBBHHHHBB")  # 14 bytes, then the CRC
_PI_HEADER = struct.Struct("<2sBBHH6s")


@dataclass(frozen=True)
class McuHeader:
    """The 16 bytes the MCU preloads at the head of every MISO transaction (§3.1)."""

    flags: int
    staged_len: int
    next_len: int
    pi_ack_seq: int
    boot_id: int
    rx_rejects: int = 0
    queued: int = 0

    @property
    def flag_names(self) -> tuple[str, ...]:
        return tuple(f.name or "" for f in McuFlag if self.flags & f)

    def has(self, flag: McuFlag) -> bool:
        return bool(self.flags & flag)


def encode_mcu_header(h: McuHeader) -> bytes:
    body = pack(
        "<2sBBHHHHBB",
        MCU_MAGIC,
        PROTOCOL_VERSION,
        h.flags,
        h.staged_len,
        h.next_len,
        h.pi_ack_seq,
        h.boot_id,
        h.rx_rejects,
        h.queued,
    )
    return body + struct.pack("<H", crc16(body))


def decode_mcu_header(data: bytes) -> McuHeader:
    """Decode the first 16 bytes of a MISO transaction.

    Raises :class:`NoCoprocessorError` for 16 zero bytes, :class:`HeaderError`
    for a short buffer, wrong magic or bad CRC, and :class:`VersionError` for a
    sound header of another version.
    """
    head = _header_bytes(data, MCU_MAGIC, "MCU")
    magic, version, flags, staged, nxt, ack, boot_id, rejects, queued = _MCU_HEADER.unpack_from(
        head
    )
    _check_crc(head, "MCU")
    _check_version(version, "MCU")
    return McuHeader(flags, staged, nxt, ack, boot_id, rejects, queued)


@dataclass(frozen=True)
class PiHeader:
    """The 16 bytes the Pi sends at the head of every MOSI transaction (§3.2)."""

    pi_frame_len: int
    mcu_last_seq: int
    flags: int = 0


def encode_pi_header(h: PiHeader) -> bytes:
    body = pack(
        "<2sBBHH6s",
        PI_MAGIC,
        PROTOCOL_VERSION,
        h.flags,
        h.pi_frame_len,
        h.mcu_last_seq,
        b"\x00" * 6,
    )
    return body + struct.pack("<H", crc16(body))


def decode_pi_header(data: bytes) -> PiHeader:
    head = _header_bytes(data, PI_MAGIC, "Pi")
    _magic, version, flags, frame_len, last_seq, reserved = _PI_HEADER.unpack_from(head)
    _check_crc(head, "Pi")
    _check_version(version, "Pi")
    if any(reserved):
        raise HeaderError("Pi header reserved bytes must be zero in v1")
    return PiHeader(frame_len, last_seq, flags)


def _header_bytes(data: bytes, magic: bytes, who: str) -> bytes:
    if len(data) < HEADER_BYTES:
        raise HeaderError(f"{who} header needs {HEADER_BYTES} bytes, got {len(data)}")
    head = bytes(data[:HEADER_BYTES])
    if not any(head):
        raise NoCoprocessorError(f"all {HEADER_BYTES} header bytes read 00")
    if head[:2] != magic:
        raise HeaderError(f"{who} header magic {head[:2].hex()}, expected {magic.hex()}")
    return head


def _check_crc(head: bytes, who: str) -> None:
    (crc,) = struct.unpack_from("<H", head, 14)
    if crc != crc16(head[:14]):
        raise HeaderError(f"{who} header CRC-16 {crc:#06x}, computed {crc16(head[:14]):#06x}")


def _check_version(version: int, who: str) -> None:
    if version != PROTOCOL_VERSION:
        raise VersionError(f"{who} header version byte {version}", version=version)


# ---- transactions ---------------------------------------------------------


def transaction_length(staged_len: int, pi_frame_len: int) -> int:
    """``L = 16 + max(S, P)`` rounded up to a multiple of 4 (§3.4). ``L = 16`` is a poll."""
    longest = max(staged_len, pi_frame_len)
    length = HEADER_BYTES + longest
    return (length + 3) & ~3


def staged_length_for(previous: McuHeader | None, previous_clocked: int) -> int:
    """``S``: the length of the frame the MCU has staged for the next transaction (§3.4).

    The previous header's ``next_len`` when the previous transaction clocked the
    whole staged frame, its ``staged_len`` otherwise, 0 before any valid header.
    """
    if previous is None:
        return 0
    if previous_clocked >= HEADER_BYTES + previous.staged_len:
        return previous.next_len
    return previous.staged_len


@dataclass(frozen=True)
class Transaction:
    """A whole transaction, decoded: both headers and the frames that were clocked through.

    ``mcu_frame`` is ``None`` when the MCU staged none or the transaction was too
    short to carry it (``mcu_delivered`` says which); ``pi_frame`` is ``None``
    when the Pi sent none.
    """

    pi_header: PiHeader
    pi_frame: Frame | None
    mcu_header: McuHeader
    mcu_frame: Frame | None

    @property
    def mcu_delivered(self) -> bool:
        return self.mcu_frame is not None


def decode_transaction(mosi: bytes, miso: bytes) -> Transaction:
    """Decode both directions of one CS-low period (§3).

    Errors from the headers propagate as they are. A Pi frame cut short by the
    clocked length raises :class:`TruncatedFrameError`; an MCU frame cut short is
    simply not delivered. A delivered MCU frame that fails its CRC raises
    :class:`FrameCrcError`, because the MCU has retired it all the same (§3.5).
    """
    pi_header = decode_pi_header(mosi)
    mcu_header = decode_mcu_header(miso)
    pi_frame = None
    if pi_header.pi_frame_len:
        end = HEADER_BYTES + pi_header.pi_frame_len
        if len(mosi) < end:
            raise TruncatedFrameError(f"MOSI clocked {len(mosi)} bytes, the Pi frame ends at {end}")
        pi_frame = decode_frame(mosi[HEADER_BYTES:end], expect=Direction.PI_TO_MCU)
    mcu_frame = None
    if mcu_header.staged_len and len(miso) >= HEADER_BYTES + mcu_header.staged_len:
        end = HEADER_BYTES + mcu_header.staged_len
        mcu_frame = decode_frame(miso[HEADER_BYTES:end], expect=Direction.MCU_TO_PI)
    return Transaction(pi_header, pi_frame, mcu_header, mcu_frame)
