"""An in-process STM32U575 speaking docs/coprocessor-link.md, for tests (H09.3).

The twin of ``tests/ads8688a_fake.py``: later items (H09.4 witness fit, H09.5
boot-gap stitching, H09.6 K-line transport, H09.7 ADC, H09.8 IMU) run against
it in the default pytest tier. It speaks the real codec (``src.coprocessor_link``)
byte for byte at the SPI-transaction level (:meth:`FakeMcu.transact`), so a
test exercises the framing, sizing, acknowledgement and CRC paths and not a
shortcut around them. :class:`FakePiLink` is the Pi's side of §3 on top of it.

What it models, because the items above depend on each:

- **A clock that drifts and jumps.** ``mcu_us`` is a straight line in the Pi's
  ("true") time with a settable slope in ppm, and :meth:`FakeMcu.jump_clock`
  steps the counter. The firmware never steps its own clock (§1), so a jump is
  the fault being simulated (a brown-out glitch, a timer reload) and the ADC and
  STATUS timers keep their phase through it. Every MCU stamp is
  ``clock.mcu_us(true_us)``; :meth:`FakeMcu.true_us` is the inverse.
- **Scripted CAN.** :class:`CanScript` carries frames at true times, loaded from
  a stored capture (:meth:`CanScript.from_capture`). Each frame is counted,
  recorded into the boot-gap buffer while it records, and witnessed when its ID
  is in the WITNESS section, rate-capped per MCU second.
- **The boot-gap buffer** with §7's layout: 64 slots, the first 32 kept for
  good, the rest a ring, every block self-contained, delta-coded by the
  format's own rules. Slot count, size and head count are parameters so a test
  can overflow it in a few frames.
- **A K-line peer** (:class:`KlinePeer`): echo, scripted replies, an echo fault
  at a chosen byte, sniffed sessions, the command-mode fail-safe.
- **ADC and IMU sources** (:class:`AdcSource`, :class:`ImuSource`), blocked and
  paced by the CONFIG the Pi pushed, with the converter's per-channel step.
- **The outbound queue** with §5.5's priorities and drop order, and the §3.5
  staging rules (``next_len`` commitment, retire by clocked length, ack one
  transaction late, duplicate suppression).

What it does not: the PWR board, the SPI electrical layer (DATA_RDY is a
property, MISO's pull-down is the Pi-side all-zero case you build yourself), a
full command queue, the flash write cost.

Assumptions the draft spec leaves open are listed in :data:`ASSUMPTIONS` so a
later spec revision can be checked against this file.
"""

from __future__ import annotations

import bisect
import json
import random
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from src.coprocessor_link import (
    Frame,
    LinkError,
    McuFlag,
    McuHeader,
    PiHeader,
    Transaction,
    bootgap,
    decode_frame,
    decode_pi_header,
    decode_transaction,
    encode_frame,
    encode_mcu_header,
    encode_pi_header,
    errors,
    messages,
    next_seq,
    transaction_length,
)
from src.coprocessor_link.frames import HEADER_BYTES, staged_length_for
from src.coprocessor_link.messages import Direction, Message

#: Where the draft spec is silent or ambiguous and this fake had to pick.
ASSUMPTIONS: tuple[str, ...] = (
    "DATA_PENDING (header bit 0) is 'frames queued beyond the staged one', as in the vectors, "
    "not a mirror of DATA_RDY.",
    "A frame's seq is assigned when it is staged or committed as next_len, so a frame dropped "
    "from the queue never leaves a seq gap; drops are visible only in the STATUS counters.",
    "An unknown frame type from the Pi is rejected (rx_rejects, no ack), not answered with "
    "CMD_RESULT code 6.",
    "GET_CONFIG for a section never configured returns a zero body, version 0, not persisted.",
    "SET_CONFIG with persist=0 for section 1 or 2 is refused with code 3 (they must persist).",
    "ADC/IMU/witness blocks are emitted when full; a witness batch also flushes at the end of "
    "every advance().",
)

US = 1_000_000
_KS = messages.KlineStatus


# ---- the clock ------------------------------------------------------------


class McuCounter:
    """``mcu_us(true) = anchor_mcu + (true - anchor_true) * (1 + ppm / 1e6)``.

    Re-anchored whenever the slope or the counter changes, so history stays put.
    """

    def __init__(self, boot_true_us: int = 0, drift_ppm: float = 0.0) -> None:
        self.anchor_true = boot_true_us
        self.anchor_mcu = 0
        self.ppm = drift_ppm

    def mcu_us(self, true_us: int) -> int:
        return self.anchor_mcu + round((true_us - self.anchor_true) * (1 + self.ppm / 1e6))

    def true_us(self, mcu_us: int) -> int:
        return self.anchor_true + round((mcu_us - self.anchor_mcu) / (1 + self.ppm / 1e6))

    def set_drift(self, now_true: int, ppm: float) -> None:
        self.anchor_mcu = self.mcu_us(now_true)
        self.anchor_true = now_true
        self.ppm = ppm

    def jump(self, now_true: int, delta_us: int) -> None:
        self.anchor_mcu = self.mcu_us(now_true) + delta_us
        self.anchor_true = now_true


# ---- sources --------------------------------------------------------------


@dataclass(frozen=True)
class ScriptedCanFrame:
    t_us: int
    id: int
    extended: bool
    data: bytes


class CanScript:
    """CAN frames at true times (µs), sorted. The same list is the ``can0`` side of a test."""

    def __init__(self, frames: Sequence[ScriptedCanFrame]) -> None:
        self.frames: tuple[ScriptedCanFrame, ...] = tuple(sorted(frames, key=lambda f: f.t_us))
        self._times = [f.t_us for f in self.frames]

    def between(self, start_us: int, end_us: int) -> list[ScriptedCanFrame]:
        """Frames with ``start_us <= t < end_us``."""
        lo = bisect.bisect_left(self._times, start_us)
        hi = bisect.bisect_left(self._times, end_us)
        return list(self.frames[lo:hi])

    @property
    def duration_us(self) -> int:
        return self._times[-1] if self._times else 0

    @classmethod
    def from_capture(
        cls,
        path: Path,
        *,
        start_s: float = 0.0,
        duration_s: float | None = None,
        ids: Sequence[int] | None = None,
    ) -> CanScript:
        """Frames of a stored session (a directory of telemetry parquet, or one file).

        Times are relative to the first CAN row at or after ``start_s``, so a
        script starts at 0 whatever the capture's clock said.
        """
        import pandas as pd

        files = sorted(path.glob("telemetry-*.parquet")) if path.is_dir() else [path]
        if not files:
            raise FileNotFoundError(f"no telemetry parquet under {path}")
        df = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
        df = df[df["source"] == "can"].sort_values("timestamp")
        first = df["timestamp"].iloc[0]
        stamps = (df["timestamp"] - first) // pd.Timedelta(microseconds=1)  # µs, whatever the unit
        origin = round(start_s * US)
        keep = stamps >= origin
        if duration_s is not None:
            keep &= stamps < origin + round(duration_s * US)
        out = []
        for stamp, payload, meta in zip(
            stamps[keep], df["payload"][keep], df["metadata_json"][keep], strict=True
        ):
            info = json.loads(meta)
            can_id = int(info["can_id"])
            if ids is not None and can_id not in ids:
                continue
            out.append(
                ScriptedCanFrame(
                    int(stamp) - origin, can_id, can_id > 0x7FF, bytes(payload)[: int(info["dlc"])]
                )
            )
        return cls(out)


class AdcSource:
    """What each ADS8688A channel reads: a constant code, or ``f(true_us) -> code``."""

    def __init__(self, channels: Mapping[int, int | Callable[[int], int]] | None = None) -> None:
        self.channels = dict(channels or {})

    def code(self, channel: int, true_us: int) -> int:
        source = self.channels.get(channel, 0)
        value = source(true_us) if callable(source) else source
        return min(max(int(value), 0), 0xFFFF)


class ImuSource:
    """A LSM6DSOX FIFO: one gyro and one accel word per sample, at ``odr_hz``.

    ``gyro`` and ``accel`` map a true time (µs) to raw int16 ``(x, y, z)``.
    The chip's own timestamp counter ticks every 25 µs from the MCU's boot, on
    its own oscillator (``chip_drift_ppm``), which is why the Pi correlates it.
    """

    TAG_GYRO = 0x01
    TAG_ACCEL = 0x02

    def __init__(
        self,
        odr_hz: int = 104,
        gyro: Callable[[int], tuple[int, int, int]] = lambda t: (0, 0, 0),
        accel: Callable[[int], tuple[int, int, int]] = lambda t: (0, 0, 4096),
        chip_drift_ppm: float = 0.0,
    ) -> None:
        self.odr_hz = odr_hz
        self.gyro = gyro
        self.accel = accel
        self.chip_drift_ppm = chip_drift_ppm

    @staticmethod
    def word(tag: int, counter: int, xyz: tuple[int, int, int]) -> bytes:
        body = b"".join(v.to_bytes(2, "little", signed=True) for v in xyz)
        return bytes([tag << 3 | counter & 0x03]) + body

    def chip_ticks(self, true_us: int, boot_true_us: int) -> int:
        return int((true_us - boot_true_us) * (1 + self.chip_drift_ppm / 1e6) / 25) & 0xFFFFFFFF


class KlinePeer:
    """The ECU on the K-line, as the MCU sees it.

    ``replies`` maps a transmitted request to the bytes the ECU answers with.
    ``echo_fault_at`` makes the line echo that byte index wrong (a collision);
    ``pending`` holds bytes the ECU volunteers for KLINE_RECEIVE.
    """

    def __init__(
        self,
        replies: Mapping[bytes, bytes] | None = None,
        *,
        wake_response: bytes = bytes.fromhex("83f110c1ef8fe9"),
        five_baud_response: bytes = bytes.fromhex("55ef8f"),
        latency_us: int = 3000,
        echo_fault_at: int | None = None,
    ) -> None:
        self.replies = dict(replies or {})
        self.wake_response = wake_response
        self.five_baud_response = five_baud_response
        self.latency_us = latency_us
        self.echo_fault_at = echo_fault_at
        self.pending: deque[bytes] = deque()
        self.requests: list[bytes] = []

    def echo(self, tx: bytes) -> bytes:
        if self.echo_fault_at is None or self.echo_fault_at >= len(tx):
            return tx
        fault = bytearray(tx)
        fault[self.echo_fault_at] ^= 0xFF
        return bytes(fault)

    def reply_to(self, tx: bytes) -> bytes | None:
        self.requests.append(tx)
        return self.replies.get(tx)


# ---- the outbound queue ---------------------------------------------------

_PRIORITY: dict[type[Message], int] = {
    messages.CmdResult: 1,
    messages.KlineResult: 1,
    messages.ConfigReport: 1,
    messages.BootgapChunk: 1,
    messages.Status: 2,
    messages.PpsEdge: 2,
    messages.Log: 2,
    messages.KlineEvents: 3,
    messages.CanWitness: 4,
    messages.ImuBlock: 5,
    messages.AdcBlock: 6,
}
_DROP_COUNTER: dict[type[Message], str] = {
    messages.KlineEvents: "kline_events_dropped",
    messages.AdcBlock: "adc_blocks_dropped",
    messages.ImuBlock: "imu_blocks_dropped",
}
_REPLY_PRIORITY = 1


@dataclass
class _Queued:
    priority: int
    order: int
    message: Message
    size: int


# ---- the boot-gap buffer --------------------------------------------------


class _BootgapBuffer:
    """§7's buffer: head slots kept, tail slots a ring, self-contained blocks."""

    def __init__(self, slots: int, head_slots: int, block_size: int) -> None:
        self.slots: list[bytes | None] = [None] * slots
        self.head_slots = head_slots
        self.block_size = block_size
        self.next_seq = 0
        self.head_written = 0
        self.tail_written = 0
        self.overwritten = 0
        self.frames = 0
        self._records: list[bootgap.Record] = []
        self._used = 0
        self._base_us = 0
        self._last_us = 0
        self._table: dict[tuple[int, bool], int] = {}
        self._last: dict[int, bytes] = {}

    def _record_frame(self, t: int, can_id: int, extended: bool, data: bytes) -> bootgap.Record:
        dt = t - self._last_us if self._records else 0
        index = self._table.get((can_id, extended))
        if index is not None and len(self._last[index]) == len(data):
            before = self._last[index]
            mask = sum(1 << i for i in range(len(data)) if i < 8 and before[i] != data[i])
            changed = bytes(data[i] for i in range(min(len(data), 8)) if mask >> i & 1)
            if len(data) <= 8:
                self._last[index] = data
                return bootgap.DeltaRecord(index, dt, mask, changed)
        new = len(self._table) if len(self._table) < bootgap.MAX_INDEXES else bootgap.NO_INDEX
        if index is None and new != bootgap.NO_INDEX:
            self._table[(can_id, extended)] = new
        if new != bootgap.NO_INDEX or index is not None:
            use = index if index is not None else new
            self._last[use] = data
            return bootgap.FullRecord(use, dt, can_id, extended, data)
        return bootgap.FullRecord(bootgap.NO_INDEX, dt, can_id, extended, data)

    def _add(self, t: int, build: Callable[[], bootgap.Record]) -> None:
        capacity = self.block_size - bootgap.BLOCK_HEADER_BYTES
        record = build()
        size = len(bootgap.encode_record(record))
        if self._records and self._used + size > capacity:
            self._close()
            record = build()
            size = len(bootgap.encode_record(record))
        if not self._records:
            self._base_us = t
        self._records.append(record)
        self._used += size
        self._last_us = t

    def add_frame(self, t: int, can_id: int, extended: bool, data: bytes) -> None:
        self.frames += 1
        self._add(t, lambda: self._record_frame(t, can_id, extended, data))

    def add_analog(self, t: int, mask: int, codes: tuple[int, ...]) -> None:
        self._add(
            t,
            lambda: bootgap.AnalogRecord(t - self._last_us if self._records else 0, mask, codes),
        )

    def add_event(self, t: int, kind: str, value: int = 0) -> None:
        def build() -> bootgap.Record:
            dt = t - self._last_us if self._records else 0
            if kind == "fifo_lost":
                return bootgap.FifoLostEvent(dt, value)
            if kind == "bus_error":
                return bootgap.BusErrorEvent(dt, value)
            return bootgap.FramesDroppedEvent(dt, value)

        self._add(t, build)

    def _close(self) -> None:
        if not self._records:
            return
        tail_slots = len(self.slots) - self.head_slots
        if self.head_written < self.head_slots:
            slot, flags = self.head_written, bootgap.BlockFlag.HEAD
            self.head_written += 1
        else:
            slot = self.head_slots + self.tail_written % tail_slots
            flags = bootgap.BlockFlag.TAIL
            if self.tail_written >= tail_slots:
                flags |= bootgap.BlockFlag.AFTER_WRAP
                self.overwritten += 1
            self.tail_written += 1
        block = bootgap.encode_block(
            flags | bootgap.BlockFlag.CLOSED, self.next_seq, self._base_us, tuple(self._records)
        )
        self.slots[slot] = block.ljust(self.block_size, b"\x00")
        self.next_seq += 1
        self._records, self._used = [], 0
        self._table.clear()
        self._last.clear()

    def freeze(self) -> None:
        self._close()

    @property
    def blocks_written(self) -> int:
        return self.next_seq


# ---- the MCU --------------------------------------------------------------


@dataclass
class _Config:
    version: int
    body: messages.ConfigBody
    persisted: bool


_ZERO_BODIES: dict[int, messages.ConfigBody] = {
    1: messages.CanConfig(0, 0, 0),
    2: messages.AdcConfig(0, 0, (0,) * 8, 0, 0, 0, 0),
    3: messages.ImuConfig(0, ()),
    4: messages.WitnessConfig(0, ()),
    5: messages.KlineConfig(0, 0, 0),
}


class FakeMcu:
    def __init__(
        self,
        *,
        can: CanScript | None = None,
        adc: AdcSource | None = None,
        imu: ImuSource | None = None,
        kline: KlinePeer | None = None,
        persisted: Mapping[int, tuple[int, messages.ConfigBody]] | None = None,
        start_true_us: int = 0,
        drift_ppm: float = 0.0,
        seed: int = 1,
        slots: int = bootgap.SLOTS,
        head_slots: int = bootgap.HEAD_SLOTS,
        block_size: int = bootgap.SLOT_BYTES,
        queue_bytes: int = 32 * 1024,
        adc_step_ns: int = 2000,
        pps: bool = True,
        pps_phase_us: int = 0,
        v12_mv: int = 12700,
        fw: tuple[int, int, int] = (0, 1, 0),
        git_hash: int = 0x1FDB99DD,
    ) -> None:
        self.can = can or CanScript(())
        self.adc = adc or AdcSource()
        self.imu = imu
        self.kline = kline
        self.rng = random.Random(seed)
        self.now_us = start_true_us
        self.clock = McuCounter(start_true_us, drift_ppm)
        self.slot_count, self.head_count, self.block_size = slots, head_slots, block_size
        self.queue_bytes = queue_bytes
        self.adc_step_ns = adc_step_ns
        self.pps = pps
        self.pps_phase_us = pps_phase_us
        self.v12_mv = v12_mv
        self.fw, self.git_hash = fw, git_hash
        #: A script frame at ``can_start_us + t`` is on the bus at that true time.
        self.can_start_us = start_true_us
        #: Flash survives a reset; (version, body) per section.
        self.persisted: dict[int, tuple[int, messages.ConfigBody]] = dict(persisted or {})
        #: Test hooks: refuse the next n Pi frames (no ack), or edit MISO on its way out.
        self.refuse_pi_frames = 0
        self.persist_fails = False
        self.miso_filter: Callable[[bytes], bytes] | None = None
        self.log: list[str] = []
        #: Every Pi frame the MCU accepted and executed, in order.
        self.executed: list[Frame] = []
        self.boot_id = 0
        self._boot(messages.ResetCause.POWER_ON)

    # ---- boot ---------------------------------------------------------

    def _boot(self, cause: messages.ResetCause) -> None:
        previous = self.boot_id
        while self.boot_id == previous:
            self.boot_id = self.rng.randrange(1, 0x10000)
        self.reset_cause = cause
        self.clock.anchor_true, self.clock.anchor_mcu = self.now_us, 0
        self.boot_true_us = self.now_us
        self.counters = dict.fromkeys(messages.COUNTER_NAMES, 0)
        self.queue: list[_Queued] = []
        self._order = 0
        self.staged: bytes | None = None
        self.next_frame: bytes | None = None
        self.mcu_seq = 0
        self.pi_ack_seq = 0
        self.last_pi_seq = 0
        self.rx_rejects = 0
        self.fresh_boot = True
        self.drops_since_status = False
        self.active: dict[int, _Config] = {
            s: _Config(v, b, True) for s, (v, b) in self.persisted.items()
        }
        self.kline_mode = messages.KlineMode.OFF
        self.kline_result: messages.KlineResult | None = None
        self.last_pi_header_true = self.now_us
        self.pps_count = 0
        self._bootgap = _BootgapBuffer(self.slot_count, self.head_count, self.block_size)
        self.bootgap_state = messages.BootgapState.IDLE
        can_cfg = self._body(1)
        if isinstance(can_cfg, messages.CanConfig) and can_cfg.bootgap_enable:
            self.bootgap_state = messages.BootgapState.RECORDING
        self._adc_pushed = False
        self._witness_batch: list[messages.WitnessEntry] = []
        self._witness_second = -1
        self._witness_in_second = 0
        self._kline_events: list[tuple[int, messages.KlineEvent]] = []
        self._adc_rows: list[tuple[int, tuple[int, ...]]] = []
        self._imu_words: list[bytes] = []
        self._imu_counter = 0
        self._next_status_mcu = US
        self._next_adc_mcu = 0
        self._next_boot_adc_mcu = 0
        self._next_imu_true = self.now_us
        self._reset_pending: messages.ResetCause | None = None
        self._arm_adc()

    def reset(self, cause: messages.ResetCause = messages.ResetCause.PIN) -> None:
        """Reset now (NRST, an IWDG bite): a new ``boot_id``, RAM gone, flash kept."""
        self._boot(cause)

    # ---- time ---------------------------------------------------------

    @property
    def mcu_us(self) -> int:
        return self.clock.mcu_us(self.now_us)

    def true_us(self, mcu_us: int) -> int:
        return self.clock.true_us(mcu_us)

    def set_drift_ppm(self, ppm: float) -> None:
        self.clock.set_drift(self.now_us, ppm)

    def jump_clock(self, delta_us: int) -> None:
        """Step the counter by ``delta_us`` now. Timers keep their phase through it."""
        self.clock.jump(self.now_us, delta_us)
        self._next_status_mcu += delta_us
        self._next_adc_mcu += delta_us
        self._next_boot_adc_mcu += delta_us

    # ---- configuration ------------------------------------------------

    def _body(self, section: int) -> messages.ConfigBody | None:
        cfg = self.active.get(section)
        return cfg.body if cfg else None

    @property
    def config_valid(self) -> bool:
        return 1 in self.active and 2 in self.active

    def _arm_adc(self) -> None:
        adc = self._body(2)
        self._adc_rows = []
        self._next_adc_mcu = self.mcu_us
        self._next_boot_adc_mcu = self.mcu_us
        self._adc = adc if isinstance(adc, messages.AdcConfig) else None

    # ---- the outbound queue -------------------------------------------

    def _enqueue(self, message: Message) -> None:
        size = len(message.encode_payload()) + 10
        self._order += 1
        self.queue.append(_Queued(_PRIORITY[type(message)], self._order, message, size))
        while sum(q.size for q in self.queue) > self.queue_bytes:
            victims = [q for q in self.queue if q.priority > _REPLY_PRIORITY]
            if not victims:
                break
            worst = max(q.priority for q in victims)
            victim = min((q for q in victims if q.priority == worst), key=lambda q: q.order)
            self.queue.remove(victim)
            self.counters["queue_frames_dropped"] += 1
            if (name := _DROP_COUNTER.get(type(victim.message))) is not None:
                self.counters[name] += 1
            self.drops_since_status = True

    def _pop(self) -> bytes | None:
        if not self.queue:
            return None
        best = min(self.queue, key=lambda q: (q.priority, q.order))
        self.queue.remove(best)
        self.mcu_seq = next_seq(self.mcu_seq)
        return encode_frame(Frame(self.mcu_seq, best.message))

    @property
    def data_rdy(self) -> bool:
        """DATA_RDY: a staged frame is undelivered, or more are queued (§3.6)."""
        return bool(self.staged or self.next_frame or self.queue)

    # ---- the SPI transaction ------------------------------------------

    def _flags(self) -> int:
        flags = 0
        if self.next_frame or self.queue:
            flags |= McuFlag.DATA_PENDING
        if self.config_valid:
            flags |= McuFlag.CONFIG_VALID
        if self.bootgap_state is messages.BootgapState.RECORDING:
            flags |= McuFlag.BOOTGAP_RECORDING
        if self.bootgap_state is messages.BootgapState.FROZEN:
            flags |= McuFlag.BOOTGAP_FROZEN
        if self.kline_mode is messages.KlineMode.COMMAND:
            flags |= McuFlag.KLINE_COMMAND
        if self.drops_since_status:
            flags |= McuFlag.DROPS
        if self.fresh_boot:
            flags |= McuFlag.FRESH_BOOT
        return int(flags)

    def transact(self, mosi: bytes) -> bytes:
        """One CS-low period: ``mosi`` in, the same number of MISO bytes out."""
        length = len(mosi)
        if self.staged is None:
            self.staged = self._pop()
        if self.staged is not None and self.next_frame is None:
            self.next_frame = self._pop()
        staged = self.staged or b""
        header = McuHeader(
            self._flags(),
            len(staged),
            len(self.next_frame or b""),
            self.pi_ack_seq,
            self.boot_id,
            self.rx_rejects & 0xFF,
            min(len(self.queue), 255),
        )
        miso = (encode_mcu_header(header) + staged).ljust(length, b"\x00")[:length]
        delivered = length >= HEADER_BYTES + len(staged)
        self._receive(bytes(mosi))
        if delivered and self.staged is not None:
            self.staged, self.next_frame = self.next_frame, None
        if self._reset_pending is not None:
            cause, self._reset_pending = self._reset_pending, None
            self._boot(cause)
        return self.miso_filter(miso) if self.miso_filter else miso

    def _reject(self) -> None:
        self.rx_rejects += 1
        self.counters["pi_frames_rejected"] += 1

    def _receive(self, mosi: bytes) -> None:
        try:
            pi_header = decode_pi_header(mosi)
        except LinkError:
            self._reject()
            return
        self.last_pi_header_true = self.now_us
        if not pi_header.pi_frame_len:
            return
        end = HEADER_BYTES + pi_header.pi_frame_len
        if len(mosi) < end:
            self._reject()
            return
        raw = mosi[HEADER_BYTES:end]
        try:
            frame = decode_frame(raw, expect=Direction.PI_TO_MCU)
        except errors.PayloadError as exc:
            if self._accept(exc.seq):
                self._enqueue(
                    messages.CmdResult(
                        exc.seq, exc.frame_type, messages.CmdCode(exc.CMD_CODE), exc.offset
                    )
                )
            return
        except LinkError:
            self._reject()
            return
        if self.refuse_pi_frames:
            self.refuse_pi_frames -= 1
            self._reject()
            return
        if frame.seq == self.last_pi_seq:  # a retry: acknowledge again, do not execute
            self.pi_ack_seq = frame.seq
            return
        self._accept(frame.seq)
        self.executed.append(frame)
        self._execute(frame)

    def _accept(self, seq: int) -> bool:
        """Mark a Pi frame accepted. False when it is a duplicate (ack again only)."""
        self.fresh_boot = False
        self.pi_ack_seq = seq
        duplicate = seq == self.last_pi_seq
        self.last_pi_seq = seq
        return not duplicate

    # ---- commands -----------------------------------------------------

    def _result(self, frame: Frame, code: messages.CmdCode, detail: int = 0) -> None:
        self._enqueue(messages.CmdResult(frame.seq, frame.type, code, detail))

    def _execute(self, frame: Frame) -> None:
        msg = frame.message
        if isinstance(msg, messages.GetStatus):
            self._enqueue_status()
        elif isinstance(msg, messages.SetConfig):
            self._set_config(frame, msg)
        elif isinstance(msg, messages.GetConfig):
            cfg = self.active.get(msg.section)
            self._enqueue(
                messages.ConfigReport(
                    cfg.persisted if cfg else False,
                    cfg.version if cfg else 0,
                    cfg.body if cfg else _ZERO_BODIES[msg.section],
                )
            )
        elif isinstance(msg, messages.BootgapStop):
            if self.bootgap_state is messages.BootgapState.RECORDING:
                self._bootgap.freeze()
                self.bootgap_state = messages.BootgapState.FROZEN
                self._result(frame, messages.CmdCode.OK)
            else:
                self._result(frame, messages.CmdCode.WRONG_STATE)
        elif isinstance(msg, messages.BootgapRead):
            self._enqueue(self._bootgap_read(msg))
        elif isinstance(msg, messages.BootgapRelease):
            if self.bootgap_state is messages.BootgapState.FROZEN:
                self.bootgap_state = messages.BootgapState.RELEASED
                self._result(frame, messages.CmdCode.OK)
            else:
                self._result(frame, messages.CmdCode.WRONG_STATE)
        elif isinstance(msg, messages.Reset):
            self._reset_pending = messages.ResetCause.SOFTWARE
        else:
            self._kline_command(frame)

    def _validate(self, body: messages.ConfigBody) -> int | None:
        """Payload offset of the first bad value, or None. (A few obvious ones only.)"""
        if isinstance(body, messages.CanConfig):
            if body.bitrate == 0:
                return 4
            if body.sample_point_permille > 1000:
                return 8
        if isinstance(body, messages.AdcConfig) and body.channel_mask and body.period_us == 0:
            return 4
        if isinstance(body, messages.KlineConfig) and body.baud == 0:
            return 4
        return None

    def _set_config(self, frame: Frame, msg: messages.SetConfig) -> None:
        if msg.section in (1, 2) and not msg.persist:
            self._result(frame, messages.CmdCode.BAD_VALUE, 1)
            return
        bad = self._validate(msg.body)
        if bad is not None:
            self._result(frame, messages.CmdCode.BAD_VALUE, bad)
            return
        if msg.persist and self.persist_fails:
            self._result(frame, messages.CmdCode.PERSIST_FAILED)
            return
        if msg.persist:
            self.persisted[msg.section] = (msg.config_version, msg.body)
        self.active[msg.section] = _Config(msg.config_version, msg.body, bool(msg.persist))
        if msg.section == 2:
            self._adc_pushed = True
            self._arm_adc()
        if msg.section == 3:
            self._imu_words = []
            self._next_imu_true = self.now_us
        self._result(frame, messages.CmdCode.OK)

    def _bootgap_read(self, msg: messages.BootgapRead) -> messages.BootgapChunk:

        def chunk(status: messages.BootgapStatus, data: bytes = b"") -> messages.BootgapChunk:
            return messages.BootgapChunk(msg.slot, msg.offset, status, data)

        if self.bootgap_state is not messages.BootgapState.FROZEN:
            return chunk(messages.BootgapStatus.NOT_FROZEN)
        if msg.slot >= self.slot_count:
            return chunk(messages.BootgapStatus.SLOT_OUT_OF_RANGE)
        block = self._bootgap.slots[msg.slot]
        if block is None:
            return chunk(messages.BootgapStatus.SLOT_EMPTY)
        if msg.offset + msg.length > self.block_size:
            return chunk(messages.BootgapStatus.RANGE)
        return chunk(messages.BootgapStatus.OK, block[msg.offset : msg.offset + msg.length])

    # ---- K-line -------------------------------------------------------

    def _kline_cfg(self) -> messages.KlineConfig:
        body = self._body(5)
        return (
            body
            if isinstance(body, messages.KlineConfig)
            else messages.KlineConfig(10400, 50, 2000)
        )

    def _byte_us(self) -> int:
        return round(10 * US / (self._kline_cfg().baud or 10400))

    def _set_kline_mode(self, mode: messages.KlineMode) -> None:
        if mode is not self.kline_mode:
            self.kline_mode = mode
            self._kline_events.append(
                (
                    self.mcu_us,
                    messages.KlineEvent(messages.KlineEventKind.MODE_CHANGE, int(mode), 0),
                )
            )

    def _kline_result(
        self,
        frame: Frame,
        status: messages.KlineStatus,
        *,
        m1: int = 0,
        m2: int = 0,
        m3: int = 0,
        base_us: int | None = None,
        rx: tuple[messages.KlineRx, ...] = (),
    ) -> None:
        result = messages.KlineResult(
            frame.seq,
            frame.type,
            status,
            self.kline_mode,
            m1,
            m2,
            m3,
            self.mcu_us if base_us is None else base_us,
            rx,
        )
        self.kline_result = result
        self._enqueue(result)

    def _rx_bytes(self, data: bytes, start_us: int) -> tuple[int, tuple[messages.KlineRx, ...]]:
        step = self._byte_us()
        return start_us, tuple(messages.KlineRx(b, i * step) for i, b in enumerate(data))

    def _kline_command(self, frame: Frame) -> None:
        msg = frame.message
        if isinstance(msg, messages.KlineSetMode):
            self._set_kline_mode(msg.mode)
            self._kline_result(frame, _KS.OK)
            return
        if isinstance(msg, messages.KlineGetResult):
            kept = self.kline_result
            if kept is not None and kept.cmd_seq == msg.cmd_seq:
                self._enqueue(kept)
            else:
                self._kline_result(frame, _KS.NOT_FOUND)
                self.kline_result = kept  # a lookup is not itself a retained result
            return
        if self.kline_mode is not messages.KlineMode.COMMAND:
            self._kline_result(frame, _KS.WRONG_MODE)
            return
        if self.v12_mv < 9000:
            self._kline_result(frame, _KS.UNDERVOLTAGE, m1=self.v12_mv)
            return
        peer = self.kline
        now = self.mcu_us
        if isinstance(msg, messages.KlineWake):
            if peer is None:
                self._kline_result(frame, _KS.TIMEOUT)
                return
            reply = (
                peer.wake_response
                if msg.kind is messages.WakeKind.FAST
                else peer.five_baud_response
            )
            base, rx = self._rx_bytes(reply, now + peer.latency_us)
            self._kline_result(
                frame, _KS.OK, m1=msg.low_us, m2=msg.high_us, m3=msg.idle_us, base_us=base, rx=rx
            )
        elif isinstance(msg, messages.KlineTransact):
            self._kline_transact(frame, msg, peer, now)
        elif isinstance(msg, messages.KlineReceive):
            if peer is None or not peer.pending:
                self._kline_result(frame, _KS.TIMEOUT)
                return
            base, rx = self._rx_bytes(peer.pending.popleft(), now + peer.latency_us)
            self._kline_result(frame, _KS.OK, base_us=base, rx=rx)

    def _kline_transact(
        self, frame: Frame, msg: messages.KlineTransact, peer: KlinePeer | None, now: int
    ) -> None:
        if peer is None:
            self._kline_result(frame, _KS.NO_ECHO)
            return
        echo = peer.echo(msg.tx)
        for i, (want, got) in enumerate(zip(msg.tx, echo, strict=True)):
            if want != got:
                self._kline_result(frame, _KS.ECHO_MISMATCH, m1=i, m2=want, m3=got)
                return
        reply = peer.reply_to(msg.tx)
        if reply is None:
            self._kline_result(frame, _KS.TIMEOUT, m1=len(msg.tx))
        elif len(reply) > msg.max_reply:
            self._kline_result(frame, _KS.TOO_LONG, m1=len(msg.tx))
        else:
            tx_us = len(msg.tx) * (msg.p4_us + self._byte_us())
            base, rx = self._rx_bytes(reply, now + tx_us + peer.latency_us)
            self._kline_result(frame, _KS.OK, m1=len(msg.tx), base_us=base, rx=rx)

    def kline_sniff(
        self,
        data: bytes,
        *,
        break_low_us: int | None = 25040,
        gap_us: int = 0,
        framing_error_at: int | None = None,
    ) -> None:
        """Put a session on the wire now: an optional break, then ``data``, as the MCU would see it.

        Nothing happens unless the MCU is in sniff mode. Events are timestamped from now
        and sent at the end of the next :meth:`advance`.
        """
        if self.kline_mode is not messages.KlineMode.SNIFF:
            return
        t = self.mcu_us
        if break_low_us is not None:
            self._kline_events.append(
                (t, messages.KlineEvent(messages.KlineEventKind.BREAK, 0, 0, break_low_us))
            )
            t += break_low_us
        for i, byte in enumerate(data):
            t += gap_us if i else gap_us
            kind = (
                messages.KlineEventKind.FRAMING_ERROR
                if framing_error_at == i
                else messages.KlineEventKind.BYTE
            )
            self._kline_events.append((t, messages.KlineEvent(kind, byte, 0)))
            t += self._byte_us()

    def _flush_kline_events(self) -> None:
        if not self._kline_events:
            return
        events = sorted(self._kline_events, key=lambda e: e[0])
        self._kline_events = []
        base = events[0][0]
        out, previous = [], base
        for stamp, event in events:
            out.append(
                messages.KlineEvent(event.kind, event.value, stamp - previous, event.duration_us)
            )
            previous = stamp
        self._enqueue(messages.KlineEvents(base, tuple(out)))

    def _check_failsafe(self) -> None:
        if self.kline_mode is not messages.KlineMode.COMMAND:
            return
        limit_ms = self._kline_cfg().command_timeout_ms or 2000
        if self.now_us - self.last_pi_header_true >= limit_ms * 1000:
            self.counters["kline_failsafe_trips"] += 1
            self._set_kline_mode(messages.KlineMode.SNIFF)
            self._enqueue(
                messages.Log(messages.LogLevel.ERROR, f"kline failsafe: no Pi header {limit_ms} ms")
            )

    # ---- the world moves ----------------------------------------------

    def status(self) -> messages.Status:
        return messages.Status(
            self.fw,
            self.reset_cause,
            self.git_hash,
            self.boot_id,
            self._flags(),
            self.kline_mode,
            self.mcu_us,
            messages.StatusCounters(**self.counters),
            self.bootgap_state,
            bootgap.ENCODING,
            self.block_size,
            self.slot_count,
            self.head_count,
            self._bootgap.blocks_written,
            self.kline_result.cmd_seq if self.kline_result else 0,
            self.v12_mv,
        )

    def _enqueue_status(self) -> None:
        self.counters["bootgap_frames"] = self._bootgap.frames
        self.counters["bootgap_blocks_overwritten"] = self._bootgap.overwritten
        self._enqueue(self.status())
        self.drops_since_status = False

    def advance(self, us: int) -> None:
        self.advance_to(self.now_us + us)

    def advance_to(self, end_true_us: int) -> None:
        """Let the world run to ``end_true_us``, queueing what the MCU would have sent."""
        if end_true_us < self.now_us:
            raise ValueError("time does not run backwards")
        events: list[tuple[int, int, Callable[[], None]]] = []

        def at(t: int, order: int, fn: Callable[[], None]) -> None:
            events.append((t, order, fn))

        start = self.now_us
        for f in self.can.between(start - self.can_start_us, end_true_us - self.can_start_us):
            t = self.can_start_us + f.t_us
            at(t, 1, partial(self._can_frame, t, f))
        if self.pps:
            k = -(-(start - self.pps_phase_us) // US)
            while (t := k * US + self.pps_phase_us) < end_true_us:
                at(t, 0, partial(self._pps, t))
                k += 1
        end_mcu = self.clock.mcu_us(end_true_us)
        while self._next_status_mcu < end_mcu:
            t = self.true_us(self._next_status_mcu)
            at(t, 2, self._enqueue_status)
            self._next_status_mcu += US
        adc = self._adc
        if adc is not None and adc.period_us and adc.channel_mask:
            while self._next_adc_mcu < end_mcu:
                m = self._next_adc_mcu
                at(self.true_us(m), 3, partial(self._adc_set, m, adc))
                self._next_adc_mcu += adc.period_us
        if (
            adc is not None
            and not self._adc_pushed
            and adc.boot_period_us
            and self.bootgap_state is messages.BootgapState.RECORDING
        ):
            while self._next_boot_adc_mcu < end_mcu:
                m = self._next_boot_adc_mcu
                at(self.true_us(m), 3, partial(self._boot_adc_set, m, adc))
                self._next_boot_adc_mcu += adc.boot_period_us
        imu_cfg = self._body(3)
        if self.imu is not None and isinstance(imu_cfg, messages.ImuConfig) and imu_cfg.watermark:
            step = max(US // self.imu.odr_hz, 1)
            while self._next_imu_true < end_true_us:
                t = self._next_imu_true
                at(t, 4, partial(self._imu_sample, t, imu_cfg.watermark))
                self._next_imu_true += step
        for t, _order, fn in sorted(events, key=lambda e: (e[0], e[1])):
            self.now_us = max(self.now_us, t)
            fn()
        self.now_us = end_true_us
        self._flush_witness()
        self._flush_kline_events()
        self._check_failsafe()

    def _can_frame(self, t: int, f: ScriptedCanFrame) -> None:
        self.counters["can_rx"] += 1
        stamp = self.clock.mcu_us(t)
        if self.bootgap_state is messages.BootgapState.RECORDING:
            self._bootgap.add_frame(stamp, f.id, f.extended, f.data)
        witness = self._body(4)
        if not isinstance(witness, messages.WitnessConfig):
            return
        if messages.witness_id(f.id, extended=f.extended) not in witness.ids:
            return
        second = stamp // US
        if second != self._witness_second:
            self._witness_second, self._witness_in_second = second, 0
        if self._witness_in_second >= witness.max_rate_hz:
            return
        self._witness_in_second += 1
        self._witness_batch.append(messages.WitnessEntry(stamp, f.id, f.extended, f.data))
        if len(self._witness_batch) >= 32:
            self._flush_witness()

    def _flush_witness(self) -> None:
        batch, self._witness_batch = self._witness_batch, []
        if not batch:
            return
        base = batch[0].delta_us  # held as an absolute stamp until here
        entries, previous = [], base
        for e in batch:
            entries.append(messages.WitnessEntry(e.delta_us - previous, e.id, e.extended, e.data))
            previous = e.delta_us
        self.counters["witness_sent"] += len(entries)
        self._enqueue(messages.CanWitness(base, tuple(entries)))

    def _pps(self, t: int) -> None:
        self.pps_count += 1
        self.counters["pps_edges"] += 1
        self._enqueue(messages.PpsEdge(self.clock.mcu_us(t), self.pps_count))

    def _sample_codes(self, adc: messages.AdcConfig, mask: int, t_true: int) -> tuple[int, ...]:
        channels = [c for c in range(8) if mask >> c & 1]
        step_us = self.adc_step_ns / 1000
        return tuple(self.adc.code(c, t_true + round(i * step_us)) for i, c in enumerate(channels))

    def _adc_set(self, mcu_t: int, adc: messages.AdcConfig) -> None:
        self.counters["adc_sets"] += 1
        self._adc_rows.append((mcu_t, self._sample_codes(adc, adc.channel_mask, self.now_us)))
        if len(self._adc_rows) >= max(adc.block_sets, 1):
            rows, self._adc_rows = self._adc_rows, []
            self._enqueue(
                messages.AdcBlock(
                    rows[0][0],
                    adc.period_us,
                    self.adc_step_ns,
                    adc.channel_mask,
                    tuple(codes for _, codes in rows),
                )
            )

    def _boot_adc_set(self, mcu_t: int, adc: messages.AdcConfig) -> None:
        if adc.boot_mask:
            self._bootgap.add_analog(
                mcu_t, adc.boot_mask, self._sample_codes(adc, adc.boot_mask, self.now_us)
            )

    def _imu_sample(self, t: int, watermark: int) -> None:
        imu = self.imu
        assert imu is not None
        self._imu_words.append(imu.word(imu.TAG_GYRO, self._imu_counter, imu.gyro(t)))
        self._imu_words.append(imu.word(imu.TAG_ACCEL, self._imu_counter, imu.accel(t)))
        self._imu_counter += 1
        self.counters["imu_words"] += 2
        if len(self._imu_words) >= watermark:
            words, self._imu_words = self._imu_words[:watermark], self._imu_words[watermark:]
            self._enqueue(
                messages.ImuBlock(
                    self.clock.mcu_us(t), imu.chip_ticks(t, self.boot_true_us), 37, tuple(words)
                )
            )


# ---- the Pi's side of the link --------------------------------------------


class CommandNotAcceptedError(RuntimeError):
    """The MCU did not acknowledge a command after 5 retries (§3.5)."""


class FakePiLink:
    """The Pi's half of §3 over a :class:`FakeMcu`: sizing, acknowledgement, retries, accounting."""

    MAX_RETRIES = 5

    def __init__(self, mcu: FakeMcu) -> None:
        self.mcu = mcu
        self.header: McuHeader | None = None
        self._clocked = 0
        self.pi_seq = 0
        self.mcu_last_seq = 0
        self.boot_id: int | None = None
        #: Every MCU frame decoded, oldest first.
        self.received: list[Frame] = []
        #: §8 accounting: frames lost to a ``seq`` gap, and frames that failed their CRC.
        self.frames_lost = 0
        self.crc_errors = 0
        #: Delivered frames refused for another envelope fault (length, unknown type...).
        self.bad_frames: list[LinkError] = []
        self.resets_seen = 0
        self.transactions = 0
        self.last_transaction: Transaction | None = None

    def transaction(self, pi_frame: Frame | None = None) -> Transaction | None:
        """One transaction, sized as §3.4 says. Returns ``None`` when the frame failed its CRC."""
        raw = encode_frame(pi_frame) if pi_frame else b""
        length = transaction_length(staged_length_for(self.header, self._clocked), len(raw))
        mosi = (encode_pi_header(PiHeader(len(raw), self.mcu_last_seq)) + raw).ljust(
            length, b"\x00"
        )
        miso = self.mcu.transact(mosi)
        self.transactions += 1
        self._clocked = length
        try:
            txn = decode_transaction(mosi, miso)
        except errors.FrameError as exc:
            if isinstance(exc, errors.FrameCrcError):
                self.crc_errors += 1
            else:
                self.bad_frames.append(exc)
            self.header = decode_mcu_header_only(miso)
            return None
        self.header = txn.mcu_header
        self.last_transaction = txn
        if self.boot_id is not None and txn.mcu_header.boot_id != self.boot_id:
            self.resets_seen += 1
            self.pi_seq = 0
            self.mcu_last_seq = 0
        self.boot_id = txn.mcu_header.boot_id
        if txn.mcu_frame is not None:
            gap = (txn.mcu_frame.seq - self.mcu_last_seq) % 0x10000
            if self.mcu_last_seq and gap > 1:
                self.frames_lost += gap - 1
            self.mcu_last_seq = txn.mcu_frame.seq
            self.received.append(txn.mcu_frame)
        return txn

    def poll(self) -> Transaction | None:
        return self.transaction()

    def send(self, message: Message) -> Frame:
        """Send a command stop-and-wait, retrying the same frame until it is acknowledged."""
        self.pi_seq = next_seq(self.pi_seq)
        frame = Frame(self.pi_seq, message)
        if isinstance(message, messages.Reset):
            # RESET has no reply and no ack (the MCU resets): the new boot_id is the answer.
            self.transaction(frame)
            self.transaction()
            return frame
        for _ in range(1 + self.MAX_RETRIES):
            self.transaction(frame)
            self.transaction()  # the ack arrives one transaction late
            if self.header is not None and self.header.pi_ack_seq == frame.seq:
                return frame
        raise CommandNotAcceptedError(f"coprocessor not accepting commands ({message})")

    def drain(self, limit: int = 10_000) -> list[Frame]:
        """Transact while DATA_RDY is high; the frames received meanwhile."""
        start = len(self.received)
        for _ in range(limit):
            if not self.mcu.data_rdy:
                break
            self.transaction()
        return self.received[start:]

    def call(self, message: Message) -> list[Frame]:
        """Send a command and drain what comes back (its reply, and anything else queued)."""
        start = len(self.received)
        self.send(message)
        self.drain()
        return self.received[start:]


def decode_mcu_header_only(miso: bytes) -> McuHeader:
    from src.coprocessor_link import decode_mcu_header

    return decode_mcu_header(miso)


def messages_of[M: Message](received: Sequence[Frame], cls: type[M]) -> list[M]:
    """The messages of type ``cls`` among the received frames, in order."""
    return [f.message for f in received if isinstance(f.message, cls)]


def frames_of(received: Sequence[Frame], cls: type[Message]) -> list[Frame]:
    """The received frames carrying a ``cls`` message."""
    return [f for f in received if isinstance(f.message, cls)]


__all__ = [
    "ASSUMPTIONS",
    "AdcSource",
    "CanScript",
    "CommandNotAcceptedError",
    "FakeMcu",
    "FakePiLink",
    "ImuSource",
    "KlinePeer",
    "McuCounter",
    "ScriptedCanFrame",
    "frames_of",
    "messages_of",
]
