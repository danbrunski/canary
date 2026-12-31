"""H10.8 — the HAT's ADC read by ``canary-adc`` instead of a thread in the daemon.

The program is Rust and tested there (``rust/canary_acq/tests/adc.rs``); here
``tests/acquisition_fake.py`` stands in for it. The connection itself is tested
in ``tests/test_can_receiver.py``.
"""

from __future__ import annotations

import asyncio
import struct
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

from src.collection import (
    acquisition_programs,
    collectors,
    hat_adc_collector,
    hat_adc_process,
    supply_sense,
    tuning_profile,
)
from src.collection.acquisition_client import (
    Packet,
    configure_request,
    latest_request,
    parse_packet,
)
from src.collection.ads8688a import RANGES, Ads8688a, Burst
from src.collection.hat_adc_collector import Plan, Reading, reading_for
from src.collection.hat_adc_process import (
    PROGRAM,
    Bursts,
    collect_hat_adc_from_process,
    read_supply_once,
    setup_for,
)
from src.collection.hat_revision import resolve_hat_revision
from src.collection.reconnect import ReconnectPolicy
from src.collection.vehicle_power import FRESH_SECONDS, VehiclePower
from src.config import CanaryConfig, HatAdcConfig, SupplyVoltageConfig
from src.decode.hat_adc_board import load_hat_adc_board
from src.telemetry import TelemetryRecord
from src.yaml_load import load_yaml
from tests.acquisition_fake import AcquisitionServer, encode, packet, wire
from tests.ads8688a_fake import FakeAds8688a
from tests.configs import EXAMPLE_YAML
from tests.waits import HANG_GUARD_SECONDS, wait_until

REV21 = resolve_hat_revision("2.1")
RETRY_AT_ONCE = ReconnectPolicy(initial_delay_seconds=0.01, max_delay_seconds=0.01)
#: Volts at the chip: 12 V sense, the two ports, the sensor supply, the gauge.
INPUTS = {0: 2.28, 1: 1.5, 2: 0.7, 3: 5.0, 4: 2.582}
#: The 12 V rail, for that much at the chip.
RAIL = load_hat_adc_board(HatAdcConfig().board).rail_volts(INPUTS[0])
FIVE_VOLTS = RANGES["0-5.12"].code
BOTH = Plan(supply=True, sensors=True)

#: ``(stamp_ns, slot, 8 codes, late_us, spi_us, input bits, range code)``
Record = tuple[int, ...]


def _reading(plan: Plan = BOTH, **config: Any) -> Reading:
    config = {"enabled": True, "reader": "process", **config}
    return reading_for(HatAdcConfig(**config), SupplyVoltageConfig(enabled=True), plan, REV21)


def _record(
    stamp_ns: int,
    slot: int,
    codes: dict[int, int],
    *,
    late_us: int = 30,
    spi_us: int = 90,
    range_code: int = FIVE_VOLTS,
) -> Record:
    all_codes = [codes.get(n, 0) for n in range(8)]
    return (stamp_ns, slot, *all_codes, late_us, spi_us, sum(1 << n for n in codes), range_code)


def _codes(volts: dict[int, float] | None = None) -> dict[int, int]:
    """What the chip reads, through the Python driver."""
    chip = Ads8688a(FakeAds8688a({**INPUTS, **(volts or {})}))
    chip.configure(dict.fromkeys(INPUTS, RANGES["0-5.12"]))
    return chip.read(sorted(INPUTS)).codes


def _records(count: int, *, age: float = 0.0, slot: int = 100) -> list[Record]:
    start, codes = time.time_ns() - int(age * 1e9), _codes()
    return [_record(start + n * 2_000_000, slot + n, codes) for n in range(count)]


# -- the wire ---------------------------------------------------------------


def test_the_rust_side_and_this_one_agree_on_every_byte() -> None:
    sent = wire("adc_v1.txt")
    codes = {0: 29_184, 1: 19_200, 2: 8_960, 3: 64_000, 4: 33_050}
    batch = parse_packet(PROGRAM, sent["batch"])
    assert batch == Packet(
        first_seq=9,
        records=[_record(1_798_588_800_123_456_789, 0x1_0000_0005, codes, late_us=73, spi_us=1250)],
        lost_reading=1,
        overrun=2,
        expired=3,
        pending=0,
        link_up=True,
        realtime=True,
        instance=1_798_588_700_000_000_001,
        capacity=150_000,
    )
    assert configure_request(setup_for(_reading())) == sent["configure"]
    assert latest_request() == sent["latest"]
    (burst,) = Bursts(_reading()).take(batch)
    assert burst == Burst(stamp=1_798_588_800.123456789, codes=codes, seq=0x1_0000_0005)


# -- the same bursts, the same records --------------------------------------


@pytest.mark.parametrize("full_rate", [False, True])
async def test_both_readers_store_the_same_records_for_the_same_bursts(
    full_rate: bool, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tuning_profile, "analog_full_rate", lambda: full_rate)
    start = time.time_ns()
    records: list[Record] = []
    for n in range(600):
        volts = {
            1: 5.2 if n > 500 else 1.0 + n / 400,  # rises, then clips
            2: 5.2 if 200 < n < 300 else 0.7,  # unplugged for a while
            3: 1.0 if 300 < n < 400 else 5.0,  # the sensor supply drops out
            4: 0.23 if n > 450 else 2.582,  # the gauge's fault level
        }
        records.append(_record(start + n * 2_000_000, 1000 + n, _codes(volts)))
    reading = _reading()
    in_the_daemon = reading.assembler()
    expected = [
        record
        for stamp_ns, slot, *codes, _late, _spi, _inputs, _range in records
        for record in in_the_daemon.burst(
            Burst(stamp=stamp_ns / 1e9, codes={n: codes[n] for n in reading.inputs}, seq=slot)
        )
    ]
    server = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        await server.subscription(packet([]))
        for first in range(0, len(records), 70):
            await server.send(packet(records[first : first + 70], first_seq=first))
            await server.acknowledged()
    server.close()
    got = [run.queue.get_nowait() for _ in range(run.queue.qsize())]
    assert got == expected
    channels = {record.channel for record in got}
    assert {"PORT_V1_RATIO", "PORT_V1_RATIO_FAULT", "PORT_R1_RESISTANCE_FAULT"} <= channels
    assert any("adc_seq" in record.metadata for record in got) is full_rate


# -- the collector ----------------------------------------------------------


@dataclass
class Collecting:
    path: Path
    plan: Plan = BOTH
    queue: asyncio.Queue[TelemetryRecord] = field(default_factory=asyncio.Queue)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    states: list[dict[str, Any]] = field(default_factory=list)
    power: VehiclePower = field(default_factory=VehiclePower)
    #: What was done to the sensor supply's enable.
    enable: list[object] = field(default_factory=list)

    def claim(self, chip: str, line: int) -> Any:
        self.enable.append((chip, line))
        return self

    def set(self, levels: dict[int, bool]) -> None:
        self.enable.append(levels)

    def close(self) -> None:
        self.enable.append("released")

    async def run(self) -> None:
        reading = _reading(self.plan, socket=self.path)
        await collect_hat_adc_from_process(
            reading.config,
            reading,
            self.queue,
            self.stop,
            reconnect_policy=RETRY_AT_ONCE,
            on_state=self.states.append,
            power=self.power,
            power_factory=self.claim,
        )


@asynccontextmanager
async def collecting(path: Path, plan: Plan = BOTH) -> AsyncIterator[Collecting]:
    run = Collecting(path, plan)
    task = asyncio.create_task(run.run())
    try:
        yield run
    finally:
        run.stop.set()
        await asyncio.wait_for(task, HANG_GUARD_SECONDS)


@pytest.fixture
def path(tmp_path: Path) -> Iterator[Path]:
    yield tmp_path / "adc.sock"


async def test_the_program_is_told_how_to_read_on_every_connection(path: Path) -> None:
    server = AcquisitionServer(PROGRAM, path)
    async with collecting(path, Plan(supply=True, sensors=False)):
        assert await server.subscription(packet([])) == 60_000
        first = server.setup
        server.hang_up()
        await server.subscription(packet([]))
    assert first is not None and server.setup == first
    burst_hz, speed_hz, range_code, inputs = struct.unpack_from("<dIBB", first)
    # The rail alone is read at ten bursts a record, not at 500 a second.
    assert (burst_hz, speed_hz, range_code, inputs) == (100.0, 8_000_000, FIVE_VOLTS, 0b1)
    assert first[14:] == b"/dev/spidev0.1"
    server.close()


async def test_a_missing_program_is_named_and_the_chip_is_left_alone(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def opened(*_: Any) -> Any:
        raise AssertionError("read the chip itself")

    monkeypatch.setattr(hat_adc_collector, "linux_bus_factory", opened)
    async with collecting(path) as run:
        await wait_until(lambda: len(run.states) > 3, what="a few attempts")
        assert run.states[-1]["connected"] is False
        assert "FileNotFoundError" in run.states[-1]["error"]
    assert run.enable == []
    assert run.queue.empty()


async def test_the_sensor_supply_stays_on_when_the_daemon_stops(path: Path) -> None:
    """The program reads on while the daemon restarts; low would spoil that."""
    server = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        await server.subscription(packet([], link_up=False))
        await server.send(packet([], link_up=False))
        await wait_until(lambda: run.states[-1]["connected"], what="the connection")
        assert run.enable == []  # not before the chip has answered
        await server.send(packet(_records(3)))
        await server.acknowledged()
        assert run.enable == [("/dev/gpiochip0", 19)]
    assert run.enable == [("/dev/gpiochip0", 19), "released"]
    server.close()


async def test_status_says_how_punctual_the_readings_are(path: Path) -> None:
    codes, now = _codes(), time.time_ns()
    server = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        await server.subscription(packet([], first_seq=10, realtime=True, lost_reading=8))
        batch = [
            _record(now, 100, codes),
            _record(now, 101, codes, late_us=2_500, spi_us=300),
            _record(now, 105, codes, late_us=21_000, spi_us=2_001),  # 102-104 were missed
        ]
        await server.send(packet(batch, first_seq=10, realtime=True, lost_reading=8))
        assert await server.acknowledged() == 13
        # Two that this daemon never got: lost, and not slots the program missed.
        later = packet(
            [_record(now, 108, codes)], first_seq=15, realtime=True, lost_reading=9, overrun=2
        )
        await server.send(later)
        await server.acknowledged()
        await server.send(packet([], first_seq=16, realtime=True, lost_reading=9, overrun=2))
        await wait_until(lambda: run.states[-1]["bursts"] == 4, what="the last burst reported")
        state = run.states[-1]
        # The program starts again, and counts from zero.
        server.hang_up()
        await server.subscription(packet([], instance=2))
        await server.send(packet([_record(now, 900, codes)], instance=2))
        await server.acknowledged()
        await server.send(packet([], first_seq=1, instance=2))
        await wait_until(lambda: run.states[-1]["bursts"] == 5, what="the new run's burst")
        assert run.states[-1]["skipped_slots"] == 3
    assert state == {
        "connected": True,
        "link_up": True,
        "realtime": True,
        "pending": 0,
        "expired_total": 0,
        "connections": 1,
        "error": None,
        "lost_total": 3,
        "bursts": 4,
        "skipped_slots": 3,
        "late": {"max_ms": 21.0, "over_2ms": 2, "over_20ms": 1},
        "spi": {"max_ms": 2.001, "over_2ms": 1, "over_20ms": 0},
    }
    server.close()


async def test_bursts_of_another_configuration_are_left_out(path: Path) -> None:
    """The program keeps what it read for the daemon that ran before."""
    codes, now = _codes(), time.time_ns()
    server = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        await server.subscription(packet([]))
        batch = [
            _record(now, 100, {0: 1, 1: 1}),
            _record(now, 101, codes, range_code=RANGES["+-10.24"].code),
            _record(now, 250, codes),
        ]
        await server.send(packet(batch))
        assert await server.acknowledged() == 3
        await server.send(packet([], first_seq=3))
        await wait_until(lambda: run.states[-1]["bursts"] == 1, what="one burst taken")
        assert run.states[-1]["skipped_slots"] == 0
    server.close()


async def test_a_backlog_says_what_the_rail_read_then(path: Path) -> None:
    server = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        await server.subscription(packet([]))
        await server.send(packet(_records(400, age=30.0)))
        await server.acknowledged()
        assert run.queue.qsize() > 0
        assert run.power.latest() is None
        assert run.power.latest(now=time.monotonic() - 30.0 + FRESH_SECONDS / 2) is not None
        await server.send(packet(_records(400, age=0.8), first_seq=400))
        await server.acknowledged()
        assert run.power.latest() == pytest.approx(RAIL, abs=0.001)
    server.close()


# -- one reading, before the collectors start -------------------------------


async def _asked_once(path: Path, records: list[Record]) -> tuple[float | None, VehiclePower]:
    """What :func:`read_supply_once` makes of a program whose newest is this."""
    server = AcquisitionServer(PROGRAM, path)
    power = VehiclePower()

    async def answer() -> None:
        loop = asyncio.get_running_loop()
        client, _ = await loop.sock_accept(server._listener)
        with client:
            client.setblocking(False)
            assert await loop.sock_recv(client, 64) == latest_request()
            await loop.sock_sendall(client, encode(PROGRAM, packet(records)))

    config = HatAdcConfig(socket=path)
    volts, _ = await asyncio.wait_for(
        asyncio.gather(asyncio.to_thread(read_supply_once, config, power=power), answer()),
        HANG_GUARD_SECONDS,
    )
    server.close()
    return volts, power


async def test_the_vin_probe_gets_the_rail_from_the_program_that_holds_the_chip(
    path: Path,
) -> None:
    volts, power = await _asked_once(path, _records(1))
    assert volts == pytest.approx(RAIL, abs=0.001)
    assert power.latest() == volts


async def test_a_reading_that_does_not_say_what_the_rail_reads_now_is_none(path: Path) -> None:
    now = time.time_ns()
    for records in (
        [],
        _records(1, age=60.0),
        [_record(now, 1, {1: 500})],  # the rail was not read
        [_record(now, 1, _codes(), range_code=0)],
    ):
        volts, power = await _asked_once(path, records)
        assert volts is None, records
        assert power.latest() is None


def test_the_chip_is_read_directly_only_when_the_program_has_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hardware = CanaryConfig.from_yaml(EXAMPLE_YAML).hardware.model_copy(
        update={
            "supply_voltage": SupplyVoltageConfig(enabled=True),
            "hat_revision": "2.1",
            "hat_adc": HatAdcConfig(reader="process"),
        }
    )
    program: list[float | None] = [12.5, None]
    direct: list[str] = []
    monkeypatch.setattr(hat_adc_process, "read_supply_once", lambda _c: program.pop(0))

    def read_directly(_config: HatAdcConfig, _revision: object) -> float:
        direct.append("read")
        return 12.4

    monkeypatch.setattr(hat_adc_collector, "read_supply_once", read_directly)
    assert supply_sense.read_supply_once(hardware) == 12.5
    assert direct == []
    assert supply_sense.read_supply_once(hardware) == 12.4
    assert direct == ["read"]


def test_no_program_at_all_is_no_reading(path: Path) -> None:
    assert read_supply_once(HatAdcConfig(socket=path)) is None


# -- configuration ----------------------------------------------------------


@pytest.mark.parametrize("reader", ["thread", "process"])
async def test_exactly_one_reader_is_started(reader: str, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []

    async def thread(*_: Any, **__: Any) -> None:
        started.append("thread")

    async def process(*_: Any, **__: Any) -> None:
        started.append("process")

    monkeypatch.setattr(collectors, "collect_hat_adc_from_config", thread)
    monkeypatch.setattr(collectors, "collect_hat_adc_from_process", process)
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    hat_adc = HatAdcConfig(enabled=True, reader=reader)  # type: ignore[arg-type]
    hardware = config.hardware.model_copy(update={"hat_adc": hat_adc, "hat_revision": "2.1"})
    config = config.model_copy(update={"hardware": hardware})
    for start in collectors._hat_adc_collectors(config, ReconnectPolicy()):
        await start(asyncio.Queue(), asyncio.Event())
    assert started == [reader]


def test_the_daemon_reads_the_adc_itself_unless_told_otherwise() -> None:
    assert HatAdcConfig().reader == "thread"


@pytest.mark.parametrize(
    ("hardware", "programs"),
    [
        ({"hat_adc": {"reader": "process"}}, ""),  # nothing asks for the chip
        ({"hat_adc": {"enabled": True}}, ""),
        ({"hat_adc": {"enabled": True, "reader": "process"}}, "canary-adc\n"),
        (
            {"hat_adc": {"reader": "process"}, "supply_voltage": {"enabled": True}},
            "canary-adc\n",
        ),
        (
            {
                "can": {"interface": "socketcan", "channel": "can0", "bitrate": 500_000},
                "can_receiver": {"mode": "daemon"},
                "measurement_feed": {"enabled": True, "source": "synthetic"},
            },
            "canary-adc\n",
        ),
    ],
    ids=["unused", "thread", "sensors", "supply-only", "feed-only"],
)
def test_only_a_config_that_uses_the_program_asks_for_it(
    hardware: dict[str, Any], programs: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = load_yaml(EXAMPLE_YAML.read_text())
    data["hardware"].update(hardware)
    config = tmp_path / "canary.yaml"
    config.write_text(yaml.safe_dump(data))
    assert acquisition_programs.main([str(config)]) == 0
    assert capsys.readouterr().out == programs
    # What only sends the measurement feed keeps nothing for the daemon.
    recording = "" if "measurement_feed" in hardware else programs
    assert acquisition_programs.main(["--recording", str(config)]) == 0
    assert capsys.readouterr().out == recording
