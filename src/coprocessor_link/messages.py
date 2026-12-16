"""Every link message as a typed, frozen dataclass (docs/coprocessor-link.md §5, §6).

Each class owns its payload layout in two methods, ``encode_payload`` and
``decode_payload``, and they are exact inverses: a payload that decodes
re-encodes to the same bytes. That is why a reserved byte that is not zero is
refused rather than dropped, and why fields the wire derives from another
(``n_sets``, ``tx_len``, ``dlc``, ``section``) are properties, never a second
field that could disagree.

Numbers are little-endian throughout. ``encode_payload`` raises
:class:`EncodeError` for a value outside its width; ``decode_payload`` raises a
:class:`PayloadError` subclass that says which of the three §5.4 codes the MCU
would answer with.

Layer 0.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, ClassVar, Self, TypeVar

from src.coprocessor_link.errors import (
    BadSectionError,
    EncodeError,
    FieldValueError,
    PayloadLengthError,
)

MAX_PAYLOAD = 1024
RESET_MAGIC = 0x54455352  # bytes "RSET"
EXTENDED_ID_BIT = 0x8000_0000
BOOTGAP_READ_MAX = 1000


# ---- enumerations from the spec's tables ----------------------------------


class Direction(IntEnum):
    PI_TO_MCU = 1
    MCU_TO_PI = 2


class KlineMode(IntEnum):
    OFF = 0
    SNIFF = 1
    COMMAND = 2


class WakeKind(IntEnum):
    FAST = 1
    FIVE_BAUD = 2


class ResetCause(IntEnum):
    POWER_ON = 0
    PIN = 1
    IWDG = 2
    SOFTWARE = 3
    BROWN_OUT = 4
    OTHER = 255


class BootgapState(IntEnum):
    IDLE = 0
    RECORDING = 1
    FROZEN = 2
    RELEASED = 3


class CmdCode(IntEnum):
    OK = 0
    BAD_SECTION = 1
    BAD_LENGTH = 2
    BAD_VALUE = 3
    PERSIST_FAILED = 4
    WRONG_STATE = 5
    UNKNOWN_TYPE = 6


class BootgapStatus(IntEnum):
    OK = 0
    NOT_FROZEN = 1
    SLOT_OUT_OF_RANGE = 2
    SLOT_EMPTY = 3
    RANGE = 4


class KlineStatus(IntEnum):
    OK = 0
    ECHO_MISMATCH = 1
    NO_ECHO = 2
    TIMEOUT = 3
    BUS_BUSY = 4
    WRONG_MODE = 5
    UNDERVOLTAGE = 6
    FOREIGN_BREAK = 7
    TOO_LONG = 8
    BUSY = 9
    NOT_FOUND = 10
    INTERNAL = 255


class KlineEventKind(IntEnum):
    BYTE = 1
    BREAK = 2
    FRAMING_ERROR = 3
    MODE_CHANGE = 4


class LogLevel(IntEnum):
    DEBUG = 0
    INFO = 1
    WARNING = 2
    ERROR = 3


#: STATUS counters, in wire order (§5.3).
COUNTER_NAMES: tuple[str, ...] = (
    "can_rx",
    "can_fifo_lost",
    "can_bus_errors",
    "witness_sent",
    "adc_sets",
    "adc_blocks_dropped",
    "imu_words",
    "imu_blocks_dropped",
    "kline_events_dropped",
    "queue_frames_dropped",
    "pi_frames_rejected",
    "pps_edges",
    "bootgap_frames",
    "bootgap_blocks_overwritten",
    "kline_failsafe_trips",
)

_E = TypeVar("_E", bound=IntEnum)


# ---- reading and writing --------------------------------------------------


def pack(fmt: str, *values: Any) -> bytes:
    """``struct.pack`` that names a value outside its width as an :class:`EncodeError`."""
    try:
        return struct.pack(fmt, *values)
    except struct.error as exc:
        raise EncodeError(f"{exc} (format {fmt!r}, values {values!r})") from exc


class Reader:
    """A cursor over one payload, raising the typed payload errors with context."""

    def __init__(self, data: bytes, *, frame_type: int, seq: int, base: int = 0) -> None:
        self._data = data
        self.frame_type = frame_type
        self.seq = seq
        self.pos = 0
        self._base = base

    def _fail(self, cls: type[Any], detail: str, offset: int | None = None) -> Any:
        return cls(
            detail,
            frame_type=self.frame_type,
            seq=self.seq,
            offset=self.pos + self._base if offset is None else offset,
        )

    def fail_value(self, detail: str, offset: int | None = None) -> FieldValueError:
        return self._fail(FieldValueError, detail, offset)  # type: ignore[no-any-return]

    def fail_section(self, detail: str) -> BadSectionError:
        return self._fail(BadSectionError, detail)  # type: ignore[no-any-return]

    def remaining(self) -> int:
        return len(self._data) - self.pos

    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self._data):
            raise self._fail(
                PayloadLengthError,
                f"need {n} more byte(s) at payload offset {self.pos}, {self.remaining()} left",
            )
        out = self._data[self.pos : self.pos + n]
        self.pos += n
        return out

    def unpack(self, fmt: str) -> tuple[Any, ...]:
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))

    def u8(self) -> int:
        return int(self.take(1)[0])

    def u16(self) -> int:
        return int(self.unpack("<H")[0])

    def enum(self, cls: type[_E]) -> _E:
        offset = self.pos
        value = self.u8()
        try:
            return cls(value)
        except ValueError:
            raise self.fail_value(
                f"{cls.__name__} has no value {value}", offset + self._base
            ) from None

    def reserved(self, n: int) -> None:
        offset = self.pos
        if any(self.take(n)):
            raise self.fail_value("reserved bytes must be zero in v1", offset + self._base)

    def rest(self) -> bytes:
        return self.take(self.remaining())

    def finish(self) -> None:
        if self.remaining():
            raise self._fail(
                PayloadLengthError, f"{self.remaining()} byte(s) left over after the last field"
            )


class Message:
    """Base of every message. ``TYPE`` is the frame type byte."""

    TYPE: ClassVar[int]
    DIRECTION: ClassVar[Direction]

    def encode_payload(self) -> bytes:
        raise NotImplementedError

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        raise NotImplementedError

    @property
    def type_name(self) -> str:
        return _NAMES[self.TYPE]


_BY_TYPE: dict[int, type[Message]] = {}
_NAMES: dict[int, str] = {}
_M = TypeVar("_M", bound=type[Message])


def _message(name: str, type_byte: int, direction: Direction) -> Any:
    def register(cls: _M) -> _M:
        cls.TYPE = type_byte
        cls.DIRECTION = direction
        if type_byte in _BY_TYPE:
            raise AssertionError(f"type {type_byte:#04x} registered twice")
        _BY_TYPE[type_byte] = cls
        _NAMES[type_byte] = name
        return cls

    return register


def message_class(frame_type: int) -> type[Message] | None:
    """The class for a frame type byte, or ``None`` when this version defines none."""
    return _BY_TYPE.get(frame_type)


def message_types() -> dict[int, type[Message]]:
    return dict(_BY_TYPE)


def type_name(frame_type: int) -> str:
    return _NAMES.get(frame_type, f"UNKNOWN_{frame_type:#04x}")


# ---- configuration sections (§6) ------------------------------------------


@dataclass(frozen=True)
class CanConfig:
    """Section 1. ``reserved`` is not a field: it is written zero and refused otherwise."""

    SECTION: ClassVar[int] = 1
    bitrate: int
    sample_point_permille: int
    bootgap_enable: int

    def encode(self) -> bytes:
        return pack("<IHBB", self.bitrate, self.sample_point_permille, self.bootgap_enable, 0)

    @classmethod
    def decode(cls, r: Reader) -> Self:
        bitrate, sp, enable = r.unpack("<IHB")
        r.reserved(1)
        return cls(bitrate, sp, enable)


@dataclass(frozen=True)
class AdcConfig:
    SECTION: ClassVar[int] = 2
    period_us: int
    channel_mask: int
    ranges: tuple[int, ...]
    sensor_power: int
    block_sets: int
    boot_period_us: int
    boot_mask: int

    def __post_init__(self) -> None:
        if len(self.ranges) != 8:
            raise EncodeError(f"ADC ranges are one per channel, 8 of them; got {len(self.ranges)}")

    def encode(self) -> bytes:
        return pack(
            "<IB8BBHIBB",
            self.period_us,
            self.channel_mask,
            *self.ranges,
            self.sensor_power,
            self.block_sets,
            self.boot_period_us,
            self.boot_mask,
            0,
        )

    @classmethod
    def decode(cls, r: Reader) -> Self:
        period, mask, *ranges, power, sets, boot_period, boot_mask = r.unpack("<IB8BBHIB")
        r.reserved(1)
        return cls(period, mask, tuple(ranges), power, sets, boot_period, boot_mask)


@dataclass(frozen=True)
class ImuConfig:
    SECTION: ClassVar[int] = 3
    watermark: int
    writes: tuple[tuple[int, int], ...]

    def encode(self) -> bytes:
        return pack("<HB", self.watermark, len(self.writes)) + b"".join(
            pack("<BB", reg, value) for reg, value in self.writes
        )

    @classmethod
    def decode(cls, r: Reader) -> Self:
        watermark, n = r.unpack("<HB")
        return cls(watermark, tuple((r.u8(), r.u8()) for _ in range(n)))


@dataclass(frozen=True)
class WitnessConfig:
    """Section 4. Each id is a u32 with bit 31 marking an extended ID (see :func:`witness_id`)."""

    SECTION: ClassVar[int] = 4
    max_rate_hz: int
    ids: tuple[int, ...]

    def encode(self) -> bytes:
        return pack("<HB", self.max_rate_hz, len(self.ids)) + pack(f"<{len(self.ids)}I", *self.ids)

    @classmethod
    def decode(cls, r: Reader) -> Self:
        rate, n = r.unpack("<HB")
        return cls(rate, tuple(r.unpack(f"<{n}I")))


@dataclass(frozen=True)
class KlineConfig:
    SECTION: ClassVar[int] = 5
    baud: int
    rxd_blank_us: int
    command_timeout_ms: int

    def encode(self) -> bytes:
        return pack("<IHH", self.baud, self.rxd_blank_us, self.command_timeout_ms)

    @classmethod
    def decode(cls, r: Reader) -> Self:
        return cls(*r.unpack("<IHH"))


ConfigBody = CanConfig | AdcConfig | ImuConfig | WitnessConfig | KlineConfig
_SECTIONS: dict[int, type[ConfigBody]] = {
    c.SECTION: c for c in (CanConfig, AdcConfig, ImuConfig, WitnessConfig, KlineConfig)
}
#: Sections that must persist for the boot gap to work (§6).
PERSIST_REQUIRED = frozenset({CanConfig.SECTION, AdcConfig.SECTION})


def witness_id(can_id: int, *, extended: bool = False) -> int:
    """The u32 a WITNESS section / CAN_WITNESS entry carries for a CAN ID."""
    if not 0 <= can_id < (1 << 29 if extended else 1 << 11):
        raise EncodeError(f"CAN id {can_id:#x} does not fit a {'29' if extended else '11'}-bit ID")
    return can_id | (EXTENDED_ID_BIT if extended else 0)


def split_witness_id(word: int) -> tuple[int, bool]:
    """``(id, extended)`` from a witness id word."""
    return word & 0x1FFF_FFFF, bool(word & EXTENDED_ID_BIT)


def _decode_body(section: int, r: Reader) -> ConfigBody:
    cls = _SECTIONS.get(section)
    if cls is None:
        raise r.fail_section(f"no configuration section {section}")
    body = cls.decode(r)
    r.finish()
    return body


# ---- Pi -> MCU (§5.1) -----------------------------------------------------


@_message("GET_STATUS", 0x01, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class GetStatus(Message):
    def encode_payload(self) -> bytes:
        return b""

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        r.finish()
        return cls()


@_message("SET_CONFIG", 0x02, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class SetConfig(Message):
    persist: bool
    config_version: int
    body: ConfigBody

    @property
    def section(self) -> int:
        return self.body.SECTION

    def encode_payload(self) -> bytes:
        return (
            pack("<BBH", self.section, int(self.persist), self.config_version) + self.body.encode()
        )

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        section = r.u8()
        offset = r.pos
        persist = r.u8()
        if persist not in (0, 1):
            raise r.fail_value(f"persist is 0 or 1, got {persist}", offset)
        version = r.u16()
        return cls(bool(persist), version, _decode_body(section, r))


@_message("GET_CONFIG", 0x03, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class GetConfig(Message):
    section: int

    def __post_init__(self) -> None:
        if self.section not in _SECTIONS:
            raise EncodeError(f"no configuration section {self.section}")

    def encode_payload(self) -> bytes:
        return pack("<B", self.section)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        section = r.u8()
        r.finish()
        if section not in _SECTIONS:
            raise r.fail_section(f"no configuration section {section}")
        return cls(section)


@_message("BOOTGAP_STOP", 0x04, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class BootgapStop(Message):
    def encode_payload(self) -> bytes:
        return b""

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        r.finish()
        return cls()


@_message("BOOTGAP_READ", 0x05, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class BootgapRead(Message):
    slot: int
    offset: int
    length: int

    def __post_init__(self) -> None:
        if self.length > BOOTGAP_READ_MAX:
            raise EncodeError(f"BOOTGAP_READ length {self.length} exceeds {BOOTGAP_READ_MAX}")

    def encode_payload(self) -> bytes:
        return pack("<HHH", self.slot, self.offset, self.length)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        slot, offset, length = r.unpack("<HHH")
        r.finish()
        if length > BOOTGAP_READ_MAX:
            raise r.fail_value(f"length {length} exceeds {BOOTGAP_READ_MAX}", 4)
        return cls(slot, offset, length)


@_message("BOOTGAP_RELEASE", 0x06, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class BootgapRelease(Message):
    def encode_payload(self) -> bytes:
        return b""

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        r.finish()
        return cls()


@_message("RESET", 0x07, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class Reset(Message):
    magic: int = RESET_MAGIC

    def __post_init__(self) -> None:
        if self.magic != RESET_MAGIC:
            raise EncodeError(f"RESET carries magic {RESET_MAGIC:#010x}, not {self.magic:#x}")

    def encode_payload(self) -> bytes:
        return pack("<I", self.magic)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        (magic,) = r.unpack("<I")
        r.finish()
        if magic != RESET_MAGIC:
            raise r.fail_value(f"RESET magic {magic:#010x}, expected {RESET_MAGIC:#010x}", 0)
        return cls()


@_message("KLINE_SET_MODE", 0x10, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class KlineSetMode(Message):
    mode: KlineMode

    def encode_payload(self) -> bytes:
        return pack("<B", self.mode)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        mode = r.enum(KlineMode)
        r.finish()
        return cls(mode)


@_message("KLINE_WAKE", 0x11, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class KlineWake(Message):
    kind: WakeKind
    address: int
    idle_us: int
    low_us: int
    high_us: int

    def encode_payload(self) -> bytes:
        return pack("<BBIII", self.kind, self.address, self.idle_us, self.low_us, self.high_us)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        kind = r.enum(WakeKind)
        address, idle, low, high = r.unpack("<BIII")
        r.finish()
        return cls(kind, address, idle, low, high)


@_message("KLINE_TRANSACT", 0x12, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class KlineTransact(Message):
    p4_us: int
    reply_timeout_ms: int
    end_silence_us: int
    max_reply: int
    tx: bytes

    @property
    def tx_len(self) -> int:
        return len(self.tx)

    def encode_payload(self) -> bytes:
        return (
            pack(
                "<HHHHH",
                self.p4_us,
                self.reply_timeout_ms,
                self.end_silence_us,
                self.max_reply,
                len(self.tx),
            )
            + self.tx
        )

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        p4, timeout, silence, max_reply, n = r.unpack("<HHHHH")
        tx = r.take(n)
        r.finish()
        return cls(p4, timeout, silence, max_reply, tx)


@_message("KLINE_RECEIVE", 0x13, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class KlineReceive(Message):
    reply_timeout_ms: int
    end_silence_us: int
    max_reply: int

    def encode_payload(self) -> bytes:
        return pack("<HHH", self.reply_timeout_ms, self.end_silence_us, self.max_reply)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        fields = r.unpack("<HHH")
        r.finish()
        return cls(*fields)


@_message("KLINE_GET_RESULT", 0x14, Direction.PI_TO_MCU)
@dataclass(frozen=True)
class KlineGetResult(Message):
    cmd_seq: int

    def encode_payload(self) -> bytes:
        return pack("<H", self.cmd_seq)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        (cmd_seq,) = r.unpack("<H")
        r.finish()
        return cls(cmd_seq)


# ---- MCU -> Pi (§5.2) -----------------------------------------------------


@dataclass(frozen=True)
class StatusCounters:
    can_rx: int = 0
    can_fifo_lost: int = 0
    can_bus_errors: int = 0
    witness_sent: int = 0
    adc_sets: int = 0
    adc_blocks_dropped: int = 0
    imu_words: int = 0
    imu_blocks_dropped: int = 0
    kline_events_dropped: int = 0
    queue_frames_dropped: int = 0
    pi_frames_rejected: int = 0
    pps_edges: int = 0
    bootgap_frames: int = 0
    bootgap_blocks_overwritten: int = 0
    kline_failsafe_trips: int = 0


_STATUS_FMT = "<BBBBIHBBQ15IBBHHHIHH4s"


@_message("STATUS", 0x80, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class Status(Message):
    fw: tuple[int, int, int]
    reset_cause: ResetCause
    git_hash: int
    boot_id: int
    flags: int
    kline_mode: KlineMode
    uptime_us: int
    counters: StatusCounters
    bootgap_state: BootgapState
    bootgap_encoding: int
    bootgap_block_size: int
    bootgap_slots: int
    bootgap_head_slots: int
    bootgap_blocks_written: int
    kline_last_result_seq: int
    v12_mv: int

    def encode_payload(self) -> bytes:
        c = self.counters
        return pack(
            _STATUS_FMT,
            *self.fw,
            self.reset_cause,
            self.git_hash,
            self.boot_id,
            self.flags,
            self.kline_mode,
            self.uptime_us,
            *(getattr(c, name) for name in COUNTER_NAMES),
            self.bootgap_state,
            self.bootgap_encoding,
            self.bootgap_block_size,
            self.bootgap_slots,
            self.bootgap_head_slots,
            self.bootgap_blocks_written,
            self.kline_last_result_seq,
            self.v12_mv,
            b"\x00" * 4,
        )

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        major, minor, patch = r.unpack("<BBB")
        reset_cause = r.enum(ResetCause)
        git_hash, boot_id, flags = r.unpack("<IHB")
        kline_mode = r.enum(KlineMode)
        (uptime,) = r.unpack("<Q")
        counters = StatusCounters(*r.unpack("<15I"))
        state = r.enum(BootgapState)
        encoding, block_size, slots, head, written, last_seq, v12 = r.unpack("<BHHHIHH")
        r.reserved(4)
        r.finish()
        return cls(
            (major, minor, patch),
            reset_cause,
            git_hash,
            boot_id,
            flags,
            kline_mode,
            uptime,
            counters,
            state,
            encoding,
            block_size,
            slots,
            head,
            written,
            last_seq,
            v12,
        )


@_message("CMD_RESULT", 0x81, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class CmdResult(Message):
    cmd_seq: int
    cmd_type: int
    code: CmdCode
    detail: int = 0

    def encode_payload(self) -> bytes:
        return pack("<HBBH", self.cmd_seq, self.cmd_type, self.code, self.detail)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        (cmd_seq, cmd_type) = r.unpack("<HB")
        code = r.enum(CmdCode)
        (detail,) = r.unpack("<H")
        r.finish()
        return cls(cmd_seq, cmd_type, code, detail)


@_message("CONFIG_REPORT", 0x82, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class ConfigReport(Message):
    persisted: bool
    config_version: int
    body: ConfigBody

    @property
    def section(self) -> int:
        return self.body.SECTION

    def encode_payload(self) -> bytes:
        return (
            pack("<BBH", self.section, int(self.persisted), self.config_version)
            + self.body.encode()
        )

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        section = r.u8()
        offset = r.pos
        persisted = r.u8()
        if persisted not in (0, 1):
            raise r.fail_value(f"persisted is 0 or 1, got {persisted}", offset)
        version = r.u16()
        return cls(bool(persisted), version, _decode_body(section, r))


def popcount(mask: int) -> int:
    return mask.bit_count()


@_message("ADC_BLOCK", 0x83, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class AdcBlock(Message):
    """``codes[j][i]`` is set ``j``'s i-th converted channel, ascending channel order (§5.2)."""

    t0_us: int
    period_us: int
    step_ns: int
    channel_mask: int
    codes: tuple[tuple[int, ...], ...]

    def __post_init__(self) -> None:
        k = popcount(self.channel_mask)
        for j, row in enumerate(self.codes):
            if len(row) != k:
                raise EncodeError(
                    f"ADC set {j} has {len(row)} codes; channel_mask {self.channel_mask:#04x} "
                    f"names {k} channel(s)"
                )

    @property
    def n_sets(self) -> int:
        return len(self.codes)

    @property
    def channels(self) -> tuple[int, ...]:
        """The channel numbers a set's codes belong to, ascending."""
        return tuple(c for c in range(8) if self.channel_mask >> c & 1)

    def encode_payload(self) -> bytes:
        head = pack(
            "<QIHBBH",
            self.t0_us,
            self.period_us,
            self.step_ns,
            self.channel_mask,
            0,
            len(self.codes),
        )
        flat = [code for row in self.codes for code in row]
        return head + pack(f"<{len(flat)}H", *flat)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        t0, period, step, mask = r.unpack("<QIHB")
        r.reserved(1)
        (n_sets,) = r.unpack("<H")
        k = popcount(mask)
        flat = r.unpack(f"<{n_sets * k}H")
        r.finish()
        return cls(
            t0, period, step, mask, tuple(tuple(flat[j * k : (j + 1) * k]) for j in range(n_sets))
        )


IMU_WORD_BYTES = 7


@_message("IMU_BLOCK", 0x84, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class ImuBlock(Message):
    before_us: int
    chip_ts: int
    after_delta_us: int
    words: tuple[bytes, ...]

    def __post_init__(self) -> None:
        for i, word in enumerate(self.words):
            if len(word) != IMU_WORD_BYTES:
                raise EncodeError(f"IMU word {i} is {len(word)} bytes, not {IMU_WORD_BYTES}")

    @property
    def n_words(self) -> int:
        return len(self.words)

    def encode_payload(self) -> bytes:
        return pack(
            "<QIIH", self.before_us, self.chip_ts, self.after_delta_us, len(self.words)
        ) + b"".join(self.words)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        before, chip_ts, after, n = r.unpack("<QIIH")
        words = tuple(r.take(IMU_WORD_BYTES) for _ in range(n))
        r.finish()
        return cls(before, chip_ts, after, words)


@dataclass(frozen=True)
class WitnessEntry:
    delta_us: int
    id: int
    extended: bool
    data: bytes

    def __post_init__(self) -> None:
        if len(self.data) > 8:
            raise EncodeError(
                f"a witnessed CAN frame carries at most 8 bytes, got {len(self.data)}"
            )

    @property
    def dlc(self) -> int:
        return len(self.data)


@_message("CAN_WITNESS", 0x85, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class CanWitness(Message):
    base_us: int
    entries: tuple[WitnessEntry, ...]

    @property
    def n(self) -> int:
        return len(self.entries)

    def encode_payload(self) -> bytes:
        out = [pack("<QB", self.base_us, len(self.entries))]
        for e in self.entries:
            out.append(
                pack(
                    "<IIB8s",
                    e.delta_us,
                    witness_id(e.id, extended=e.extended),
                    e.dlc,
                    e.data.ljust(8, b"\x00"),
                )
            )
        return b"".join(out)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        base, n = r.unpack("<QB")
        entries = []
        for _ in range(n):
            delta, word, dlc = r.unpack("<IIB")
            offset = r.pos
            raw = r.take(8)
            if dlc > 8:
                raise r.fail_value(f"witness dlc {dlc} over 8", offset - 1)
            if any(raw[dlc:]):
                raise r.fail_value("witness data is not zero-padded past dlc", offset + dlc)
            can_id, extended = split_witness_id(word)
            entries.append(WitnessEntry(delta, can_id, extended, raw[:dlc]))
        r.finish()
        return cls(base, tuple(entries))


@_message("BOOTGAP_CHUNK", 0x86, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class BootgapChunk(Message):
    slot: int
    offset: int
    status: BootgapStatus
    data: bytes

    def encode_payload(self) -> bytes:
        return pack("<HHBB", self.slot, self.offset, self.status, 0) + self.data

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        slot, offset = r.unpack("<HH")
        status = r.enum(BootgapStatus)
        r.reserved(1)
        return cls(slot, offset, status, r.rest())


@_message("PPS_EDGE", 0x87, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class PpsEdge(Message):
    edge_us: int
    edge_count: int

    def encode_payload(self) -> bytes:
        return pack("<QI", self.edge_us, self.edge_count)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        edge, count = r.unpack("<QI")
        r.finish()
        return cls(edge, count)


@dataclass(frozen=True)
class KlineRx:
    byte: int
    delta_us: int


@_message("KLINE_RESULT", 0x88, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class KlineResult(Message):
    cmd_seq: int
    cmd_type: int
    status: KlineStatus
    mode: KlineMode
    m1: int
    m2: int
    m3: int
    base_us: int
    rx: tuple[KlineRx, ...]

    @property
    def status_name(self) -> str:
        return self.status.name

    def encode_payload(self) -> bytes:
        head = pack(
            "<HBBBBIIIQH",
            self.cmd_seq,
            self.cmd_type,
            self.status,
            self.mode,
            0,
            self.m1,
            self.m2,
            self.m3,
            self.base_us,
            len(self.rx),
        )
        return head + b"".join(pack("<BI", x.byte, x.delta_us) for x in self.rx)

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        cmd_seq, cmd_type = r.unpack("<HB")
        status = r.enum(KlineStatus)
        mode = r.enum(KlineMode)
        r.reserved(1)
        m1, m2, m3, base, n = r.unpack("<IIIQH")
        rx = tuple(KlineRx(*r.unpack("<BI")) for _ in range(n))
        r.finish()
        return cls(cmd_seq, cmd_type, status, mode, m1, m2, m3, base, rx)


@dataclass(frozen=True)
class KlineEvent:
    kind: KlineEventKind
    value: int
    delta_us: int
    duration_us: int = 0


@_message("KLINE_EVENTS", 0x89, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class KlineEvents(Message):
    base_us: int
    events: tuple[KlineEvent, ...]

    @property
    def n(self) -> int:
        return len(self.events)

    def encode_payload(self) -> bytes:
        head = pack("<QH", self.base_us, len(self.events))
        return head + b"".join(
            pack("<BBII", e.kind, e.value, e.delta_us, e.duration_us) for e in self.events
        )

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        base, n = r.unpack("<QH")
        events = []
        for _ in range(n):
            kind = r.enum(KlineEventKind)
            value, delta, duration = r.unpack("<BII")
            events.append(KlineEvent(kind, value, delta, duration))
        r.finish()
        return cls(base, tuple(events))


@_message("LOG", 0x8A, Direction.MCU_TO_PI)
@dataclass(frozen=True)
class Log(Message):
    level: LogLevel
    text: str

    def encode_payload(self) -> bytes:
        return pack("<B", self.level) + self.text.encode("utf-8")

    @classmethod
    def decode_payload(cls, r: Reader) -> Self:
        level = r.enum(LogLevel)
        offset = r.pos
        raw = r.rest()
        try:
            return cls(level, raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise r.fail_value(f"LOG text is not UTF-8: {exc}", offset) from exc
