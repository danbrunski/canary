"""The HAT's ADC, read by ``canary-adc`` instead of a thread in here (H10.8).

``canary-adc`` (``rust/canary_acq``) reads the ADS8688A in a process of its own,
at real-time priority, so a reading is taken on time whatever this daemon is
doing. It sends raw codes. What they mean stays with the
:class:`~src.collection.hat_adc_collector.Assembler` and the board map, so both
readers store the same records.

It is the ``process`` setting of ``hardware.hat_adc.reader``. This daemon tells
the program how to read (device, clock, rate, inputs, range) each time it
connects, so ``canary.yaml`` alone decides that. An unchanged configuration
leaves the chip alone, and the readings go on across a restart of the daemon.

**The sensor supply stays on when this collector stops**, unlike the thread's:
the program is still reading, and switching the supply off for a restart would
spoil what it reads in the meantime. The line keeps its level when it is
released (:mod:`src.collection.gpio_lines`).
"""

from __future__ import annotations

import asyncio
import logging
import struct
import time
from collections.abc import Callable, Iterable
from typing import Any, Final

from src.collection.acquisition_client import (
    AcquisitionError,
    Counters,
    Packet,
    Program,
    follow,
    latest_record,
    queue_when_room,
)
from src.collection.ads8688a import CHANNELS, RANGES, Burst
from src.collection.gpio_lines import GpioOutputs
from src.collection.hat_adc_collector import (
    PowerFactory,
    Reading,
    linux_power_factory,
    switch_sensor_power_on,
)
from src.collection.reconnect import DEFAULT_RECONNECT_POLICY, ReconnectPolicy
from src.collection.vehicle_power import VEHICLE_POWER, VehiclePower
from src.config import HatAdcConfig
from src.decode.hat_adc_board import CODES, SUPPLY_CHANNEL, HatAdcBoard, load_hat_adc_board
from src.telemetry import TelemetryRecord

log = logging.getLogger(__name__)

#: Its records: stamp in ns, slot, a code per ADC input, how late the burst
#: began and how long its SPI call took (both µs), the inputs read (a bit
#: each), and their range code.
PROGRAM: Final = Program("canary-adc", struct.Struct(f"<qQ{CHANNELS}HIIBB6x"))
#: Bursts per second, SPI clock, range code, inputs; the device's path follows.
_SETUP = struct.Struct("<dIBB")
#: A reading older than this is not what the rail reads now.
FRESH_SECONDS = 2.0
_ONE_SHOT_SECONDS = 1.0


def _input_bits(inputs: Iterable[int]) -> int:
    return sum(1 << n for n in inputs)


def setup_for(reading: Reading) -> bytes:
    """``reading`` as ``canary-adc`` is told it (``Setup`` in its ``adc.rs``)."""
    return (
        _SETUP.pack(
            reading.burst_hz,
            reading.spi_speed_hz,
            RANGES[reading.board.range].code,
            _input_bits(reading.inputs),
        )
        + reading.device.encode()
    )


class _Delays:
    """How long something took, in the terms H10.11 is judged by."""

    def __init__(self) -> None:
        self.longest_us = 0
        self.over_2ms = 0
        self.over_20ms = 0

    def add(self, us: int) -> None:
        self.longest_us = max(self.longest_us, us)
        self.over_2ms += us > 2_000
        self.over_20ms += us > 20_000

    def state(self) -> dict[str, Any]:
        return {
            "max_ms": self.longest_us / 1000,
            "over_2ms": self.over_2ms,
            "over_20ms": self.over_20ms,
        }


class Bursts:
    """``canary-adc``'s records as the assembler's bursts, and their timing."""

    def __init__(self, reading: Reading) -> None:
        self._inputs = reading.inputs
        self._setup = (_input_bits(reading.inputs), RANGES[reading.board.range].code)
        #: The program's run, and that burst's number and slot in it.
        self._previous: tuple[int, int, int] | None = None
        self.count = 0
        self.skipped_slots = 0
        self.late = _Delays()
        self.spi = _Delays()

    def take(self, packet: Packet) -> list[Burst]:
        """A burst read under an earlier configuration is left out: its codes
        are other inputs', or on another range."""
        out = []
        for seq, record in enumerate(packet.records, packet.first_seq):
            stamp_ns, slot, *codes, late_us, spi_us, inputs, range_code = record
            if (inputs, range_code) != self._setup:
                self._previous = None
                continue
            if self._previous is not None and self._previous[0] == packet.instance:
                # Slots the program itself has no burst for. Bursts this daemon
                # did not get are in both numberings, and counted as lost.
                _, last_seq, last_slot = self._previous
                self.skipped_slots += max(0, slot - last_slot - (seq - last_seq))
            self._previous = (packet.instance, seq, slot)
            self.count += 1
            self.late.add(late_us)
            self.spi.add(spi_us)
            out.append(
                Burst(stamp=stamp_ns / 1e9, codes={n: codes[n] for n in self._inputs}, seq=slot)
            )
        return out

    def state(self) -> dict[str, Any]:
        return {
            "bursts": self.count,
            "skipped_slots": self.skipped_slots,
            "late": self.late.state(),
            "spi": self.spi.state(),
        }


async def collect_hat_adc_from_process(
    config: HatAdcConfig,
    reading: Reading,
    queue: asyncio.Queue[TelemetryRecord],
    stop_event: asyncio.Event,
    *,
    reconnect_policy: ReconnectPolicy | None = DEFAULT_RECONNECT_POLICY,
    on_state: Callable[[dict[str, Any]], None] | None = None,
    power: VehiclePower = VEHICLE_POWER,
    power_factory: PowerFactory = linux_power_factory,
) -> None:
    """Record what ``canary-adc`` reads until ``stop_event``."""
    counters = Counters()
    bursts = Bursts(reading)
    assembler = reading.assembler()
    sensor_power: GpioOutputs | None = None
    power_tried = False

    def report() -> None:
        if on_state is not None:
            on_state(
                {
                    **counters.state(),
                    "realtime": counters.realtime,
                    "lost_total": counters.lost_reading + counters.overrun,
                    **bursts.state(),
                }
            )

    async def take(packet: Packet) -> None:
        nonlocal sensor_power, power_tried
        if not power_tried:
            # Only once the chip has answered, as the thread does it.
            power_tried = True
            sensor_power = switch_sensor_power_on(reading, power_factory)
        records = [r for burst in bursts.take(packet) for r in assembler.burst(burst)]
        now, monotonic = time.time(), time.monotonic()
        for record in records:
            if record.channel == SUPPLY_CHANNEL and isinstance(record.value, float):
                # When it was read: a backlog is not what the rail reads now.
                age = max(0.0, now - record.timestamp.timestamp())
                power.note(record.value, at=monotonic - age)
        await queue_when_room(queue, records)
        counters.queued(len(records))

    try:
        await follow(
            PROGRAM,
            config.socket,
            take,
            stop_event,
            counters=counters,
            report=report,
            backlog_seconds=config.backlog_seconds,
            reconnect_policy=reconnect_policy,
            unavailable="canary-adc unavailable; the HAT's ADC is not being recorded",
            setup=setup_for(reading),
        )
    finally:
        if sensor_power is not None:
            sensor_power.close()


def read_supply_once(config: HatAdcConfig, *, power: VehiclePower = VEHICLE_POWER) -> float | None:
    """The 12 V rail as ``canary-adc`` reads it now, for a caller that runs
    before the collector does (the startup VIN probe). ``None`` when it is not
    reading it: nothing has configured it since it started, or it is not running,
    and then nobody holds the chip."""
    try:
        board: HatAdcBoard = load_hat_adc_board(config.board)
        record = latest_record(PROGRAM, config.socket, timeout=_ONE_SHOT_SECONDS)
    except (OSError, AcquisitionError, ValueError):
        log.debug("no supply reading from canary-adc", exc_info=True)
        return None
    if record is None:
        return None
    stamp_ns, _slot, *codes, _late, _spi, inputs, range_code = record
    channel = board.supply.input
    fresh = time.time() - stamp_ns / 1e9 <= FRESH_SECONDS
    if not (fresh and inputs >> channel & 1 and range_code == RANGES[board.range].code):
        return None
    volts = board.rail_volts(codes[channel] * board.full_scale_volts / CODES)
    power.note(volts)
    return volts


__all__ = [
    "PROGRAM",
    "Bursts",
    "collect_hat_adc_from_process",
    "read_supply_once",
    "setup_for",
]
