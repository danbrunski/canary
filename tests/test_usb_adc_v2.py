"""USB ADC firmware v2 (firmware/usb-adc: 503.9 Hz, anti-alias filtered, with
sequence numbers): the collector stamps samples by sequence on a clock fitted
to the earliest arrivals, stores 5-sample means unless the capture profile
asks for every sample, and counts the samples a gap lost."""

from __future__ import annotations

import asyncio
import random
import re
import threading
import time
from collections.abc import Callable, Iterable

import pytest

from src.collection import usb_adc_collector
from src.collection.queueing import ThreadHandoff
from src.collection.usb_adc_collector import (
    SEQ_MODULUS,
    FirmwareInfo,
    SampleClock,
    UsbAdcStats,
    _Assembler,
    collect_usb_adc,
    parse_firmware_line,
    parse_line,
    parse_sequence,
)
from src.decode.analog_sensors import load_analog_sensor_catalog
from src.paths import REPO_ROOT
from src.telemetry import TelemetryRecord
from tests.waits import wait_until

CATALOG = load_analog_sensor_catalog(REPO_ROOT / "data/usb_adc_sensors.yaml")
INFO = FirmwareInfo(version=2, rate_hz=503.905, group_delay_s=0.015864)


def test_v2_lines_parse_and_old_collectors_still_read_the_counts() -> None:
    assert parse_line(b"CH0:2114\t7342") == (0, 2114)
    assert parse_sequence(b"CH0:2114\t7342") == 7342
    assert parse_sequence(b"CH0:0477\t0.382V") is None  # stock: volts, not a sequence
    assert parse_sequence(b"CH0:2114") is None  # v1
    assert parse_firmware_line(b"FW:2 503905 15864") == INFO
    assert parse_firmware_line(b"CH0:2114") is None


def test_unwrap_follows_the_sequence_across_the_modulus() -> None:
    clock = SampleClock(INFO)
    t = 1000.0
    n = SEQ_MODULUS - 3
    clock.observe(clock.unwrap(n, t), t)
    for step in range(1, 8):
        t += clock.period
        n_full = clock.unwrap((SEQ_MODULUS - 3 + step) % SEQ_MODULUS, t)
        assert n_full == SEQ_MODULUS - 3 + step
        clock.observe(n_full, t)
    # A gap of 50 samples, 50 periods later, is not mistaken for 1 or 10,050.
    t += 50 * clock.period
    assert clock.unwrap((SEQ_MODULUS + 4 + 50) % SEQ_MODULUS, t) == SEQ_MODULUS + 54


def test_the_clock_recovers_the_true_rate_and_send_instant_from_late_arrivals() -> None:
    # The module's RC runs 0.7 % fast; every arrival is 0.5-6 ms late, in bursts.
    rng = random.Random(4)
    true_period = 1 / (INFO.rate_hz * 1.007)
    t0 = 1_790_000_000.0
    clock = SampleClock(INFO)
    errors = []
    for n in range(60 * 504):
        sent = t0 + n * true_period
        arrival = sent + 0.0005 + rng.expovariate(1 / 0.002) + (0.004 if n % 8 else 0.0)
        clock.observe(clock.unwrap(n % SEQ_MODULUS, arrival), arrival)
        if n > 20 * 504:
            errors.append(clock.stamp(n) + INFO.group_delay_s - sent)
    assert clock.rate_hz == pytest.approx(INFO.rate_hz * 1.007, rel=1e-4)
    # The stamp sits at the least-delayed arrival: within a millisecond of the
    # send instant, never late by the burst latency.
    assert max(abs(e) for e in errors) < 0.001


T0 = 1_790_000_000.0
PERIOD = 1 / INFO.rate_hz
#: Long enough for the clock to become ready (SampleClock.READY_SPAN_S).
SECONDS = 8


def _v2_lines(
    counts: Iterable[int], start: int = 0, fw_every: int = 504
) -> list[tuple[bytes, float]]:
    """Each line with its arrival: the sample's send instant plus 1 ms."""
    out: list[tuple[bytes, float]] = [(b"\r\n", T0)]  # the sync point
    for n, c in enumerate(counts, start):
        arrival = T0 + n * PERIOD + 0.001
        if n % fw_every == 0:
            out.append((b"FW:2 503905 15864\r\n", arrival))
        out.append((f"CH0:{c:04d}\t{n % SEQ_MODULUS}\r\n".encode(), arrival))
        out.append((b"\r\n", arrival))
    return out


class FakeSerial:
    def __init__(self, lines: list[tuple[bytes, float]], stop: asyncio.Event) -> None:
        self.lines = lines
        self.stop = stop
        self.arrival = T0

    def readline(self) -> bytes:
        if self.lines:
            line, self.arrival = self.lines.pop(0)
            return line
        self.stop.set()
        return b""

    def reset_input_buffer(self) -> None:
        pass

    def close(self) -> None:
        pass


async def _collect(
    lines: list[tuple[bytes, float]], *, full_rate: bool, stats: UsbAdcStats | None = None
) -> list[TelemetryRecord]:
    stop = asyncio.Event()
    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue()
    reader = FakeSerial(lines, stop)
    await collect_usb_adc(
        reader,
        CATALOG,
        queue,
        stop,
        stall_seconds=60.0,
        now_fn=lambda: reader.arrival,
        stats=stats,
        full_rate=lambda: full_rate,
    )
    out = []
    while not queue.empty():
        out.append(await queue.get())
    return out


async def test_normal_collection_stores_the_mean_of_each_five_samples() -> None:
    samples = SECONDS * 504
    counts = [2100, 2110, 2120, 2130, 2140] * (samples // 5)
    records = await _collect(_v2_lines(counts), full_rate=False)
    # Held until the clock was ready, then every run stamped and stored.
    assert len(records) == len(counts) // 5
    assert {r.metadata["adc_counts"] for r in records} == {2120.0}
    assert [r.metadata["adc_seq"] for r in records[:3]] == [0, 5, 10]
    assert {r.metadata["adc_samples"] for r in records} == {5}
    first = records[0].timestamp.timestamp()
    # Stamped at the mean instant of its five samples, less the filter delay.
    assert first == pytest.approx(T0 + 2 * PERIOD - INFO.group_delay_s, abs=1e-3)
    gaps = [
        (b.timestamp - a.timestamp).total_seconds()
        for a, b in zip(records, records[1:], strict=False)
    ]
    assert max(abs(g - 5 * PERIOD) for g in gaps) < 2e-5


async def test_a_pulsation_capture_stores_every_sample_by_sequence() -> None:
    counts = [2114 + (n % 7) for n in range(SECONDS * 504)]
    records = await _collect(_v2_lines(counts), full_rate=True)
    assert [r.metadata["adc_seq"] for r in records] == list(range(len(counts)))
    assert [r.metadata["adc_counts"] for r in records] == counts
    assert records[0].payload == b"CH0:2114\t0"


async def test_samples_before_the_firmware_line_are_dropped_and_gaps_counted() -> None:
    lines = _v2_lines(range(2000, 2030), start=1)  # no FW line until seq 504
    stats = UsbAdcStats()
    assert await _collect(lines, full_rate=True, stats=stats) == []
    assert stats.awaiting_firmware_line == 30

    lines = _v2_lines([2114] * (SECONDS * 504))
    del lines[2 * 6 + 2 : 2 * 9 + 2]  # samples 6, 7, 8 never arrive
    stats = UsbAdcStats()
    records = await _collect(lines, full_rate=True, stats=stats)
    assert stats.missed_samples == 3
    assert [r.metadata["adc_seq"] for r in records][5:7] == [5, 9]


def test_a_starved_start_is_stamped_from_the_envelope_not_the_backlog() -> None:
    """2026-10-04: the reader thread was starved for seconds while the daemon
    started, and the queued lines all arrived late at once. The clock must not
    be ready on them, and once it is, the held samples' stamps are right."""
    clock = SampleClock(INFO)
    rng = random.Random(9)
    stamps_ready_at = None
    n_total = 12 * 504
    for n in range(n_total):
        sent = T0 + n * PERIOD
        if sent < T0 + 3.0:
            # Starved: everything sent in the first 3 s arrives in a rush after it.
            arrival = T0 + 3.0 + n * PERIOD * 0.05
        else:
            arrival = sent + 0.0005 + rng.expovariate(1 / 0.002)
        clock.observe(clock.unwrap(n % SEQ_MODULUS, arrival), arrival)
        if clock.ready and stamps_ready_at is None:
            stamps_ready_at = sent
    assert stamps_ready_at is not None and stamps_ready_at > T0 + 3.0 + 4.0
    # Every sample, the starved ones included, stamped within a millisecond.
    for n in range(0, n_total, 97):
        assert clock.stamp(n) + INFO.group_delay_s == pytest.approx(T0 + n * PERIOD, abs=1e-3)


async def test_the_reader_thread_assembles_the_records_the_assembler_would(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R23.4: the clock fit and the record build run off the event loop, and
    what reaches the queue is the assembler's own output, whole and in order."""
    counts = [4095 if 2600 < n < 2610 else 2000 + n % 200 for n in range(SECONDS * 504)]
    lines = _v2_lines(counts)
    lines.insert(9, (b"CH0:2\r\n", T0))  # torn
    direct = _Assembler(CATALOG, UsbAdcStats(), lambda: True)
    expected = [r for line, arrival in lines for r in direct.line(line, arrival)[0]]

    threads: set[str] = set()
    refit = SampleClock._refit

    def spy(self: SampleClock) -> None:
        threads.add(threading.current_thread().name)
        refit(self)

    monkeypatch.setattr(SampleClock, "_refit", spy)
    stats = UsbAdcStats()
    records = await _collect(list(lines), full_rate=True, stats=stats)
    assert records == expected
    assert [r.payload for r in records] == [r.payload for r in expected]
    assert stats.faults == sum(isinstance(r.value, str) for r in expected) > 0
    assert threads == {"usb-adc-reader"}


async def test_a_reader_failure_surfaces_after_every_record_read_before_it() -> None:
    lines = _v2_lines([2114] * (SECONDS * 504))

    class Unplugged(FakeSerial):
        def readline(self) -> bytes:
            if not self.lines:
                raise OSError("unplugged")
            return super().readline()

    stop = asyncio.Event()
    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue()
    reader = Unplugged(lines, stop)
    with pytest.raises(OSError, match="unplugged"):
        await collect_usb_adc(
            reader,
            CATALOG,
            queue,
            stop,
            stall_seconds=60.0,
            now_fn=lambda: reader.arrival,
            full_rate=lambda: True,
        )
    assert queue.qsize() == SECONDS * 504


class Port:
    """A port in mid-stream: a frame's closing blank line (what the collector
    syncs on), then ``read(n)`` for n = 1, 2, ... on the reader thread."""

    def __init__(self, read: Callable[[int], bytes]) -> None:
        self.read = read
        self.reads = -1

    def readline(self) -> bytes:
        self.reads += 1
        return self.read(self.reads) if self.reads else b"\r\n"

    def reset_input_buffer(self) -> None:
        pass

    def close(self) -> None:
        pass


#: A stock-firmware line: one record as soon as it is read.
STOCK = b"CH0:0477\t0.382V"


def _idle() -> bytes:
    time.sleep(0.005)  # a read timeout
    return b""


async def test_a_line_being_read_when_collection_stops_is_kept() -> None:
    loop, stop = asyncio.get_running_loop(), asyncio.Event()
    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue()

    def read(n: int) -> bytes:
        if n == 1:
            return STOCK
        if n > 2:
            return _idle()
        loop.call_soon_threadsafe(stop.set)
        time.sleep(0.15)  # several loop passes: the collector is leaving by now
        return STOCK

    await collect_usb_adc(Port(read), CATALOG, queue, stop, stall_seconds=60.0)
    assert queue.qsize() == 2


async def test_a_blocked_loop_loses_nothing_the_reader_finished() -> None:
    """More than the shared hand-off default, as a clock backlog's release is."""
    loop, stop = asyncio.get_running_loop(), asyncio.Event()
    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue()
    lines, read_all = 6_000, threading.Event()

    def read(n: int) -> bytes:
        if n <= lines:
            return STOCK
        read_all.set()
        return _idle()

    task = asyncio.create_task(
        collect_usb_adc(Port(read), CATALOG, queue, stop, stall_seconds=60.0)
    )
    loop.call_soon(read_all.wait, 30.0)  # blocks the loop until every line is read
    await wait_until(lambda: queue.qsize() >= lines, what="the backlog on the queue")
    stop.set()
    await task
    assert queue.qsize() == lines


async def test_the_loop_wakes_for_a_batch_not_for_each_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[ThreadHandoff] = []

    class Seen(ThreadHandoff):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            made.append(self)

    monkeypatch.setattr(usb_adc_collector, "ThreadHandoff", Seen)
    stop = asyncio.Event()
    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue()

    def read(_n: int) -> bytes:
        time.sleep(0.001)
        return STOCK

    task = asyncio.create_task(
        collect_usb_adc(Port(read), CATALOG, queue, stop, stall_seconds=60.0)
    )
    await wait_until(lambda: queue.qsize() >= 300, what="300 lines a millisecond apart")
    stop.set()
    await task
    stats = made[0].stats()
    assert stats.drains < stats.accepted / 4


async def test_a_stream_that_keeps_reading_is_never_called_stalled() -> None:
    stop = asyncio.Event()
    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue()
    now = 0.0

    def read(n: int) -> bytes:
        nonlocal now
        if n > 50:
            return _idle()
        now += 1.0  # 50 s of readings against a 5 s stall limit
        return STOCK

    task = asyncio.create_task(
        collect_usb_adc(Port(read), CATALOG, queue, stop, stall_seconds=5.0, monotonic=lambda: now)
    )
    await wait_until(lambda: queue.qsize() == 50 or task.done(), what="50 readings")
    await asyncio.sleep(3 * usb_adc_collector.DRAIN_SECONDS)  # stall checks after the last
    stop.set()
    await task


#: The three expressions the one match replaced (R23.4), kept as the reference.
_OLD_READING = re.compile(rb"^CH(\d{1,2}):(\d{1,5})(?:\t|$)")
_OLD_SEQUENCE = re.compile(rb"^CH\d{1,2}:\d{1,5}\t(\d{1,5})$")
_OLD_FIRMWARE = re.compile(rb"^FW:(\d+) (\d+) (\d+)$")


def test_one_match_per_line_reads_what_the_three_read() -> None:
    rng = random.Random(23)
    heads = (b"", b"CH0:12", b"CH10:4095", b"CH123:1", b"CH1:123456", b"FW:2 503905 15864")
    tails = (b"", b"\t", b"\t12", b"\t123456", b"\t1.2V", b"\t12\t3", b" ", b"9", b"\tx")
    lines = [head + tail for head in (*heads, b"FW:2 0 1") for tail in tails]
    lines += [
        bytes(rng.choice(b"CHFW:0123456789 \t.V") for _ in range(rng.randrange(18)))
        for _ in range(20_000)
    ]
    for line in lines:
        reading, sequence, firmware = (
            pattern.match(line) for pattern in (_OLD_READING, _OLD_SEQUENCE, _OLD_FIRMWARE)
        )
        assert parse_line(line) == (reading and (int(reading[1]), int(reading[2]))), line
        assert parse_sequence(line) == (sequence and int(sequence[1])), line
        info = parse_firmware_line(line)
        if firmware is None or int(firmware[2]) == 0:
            assert info is None, line
        else:
            version, rate_mhz, delay_us = (int(g) for g in firmware.groups())
            assert info is not None
            assert (info.version, info.rate_hz, info.group_delay_s) == (
                version,
                rate_mhz / 1000.0,
                delay_us / 1e6,
            ), line
