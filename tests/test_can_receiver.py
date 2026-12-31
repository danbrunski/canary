"""H10.6 — the bus taken from ``canary-can-rx`` instead of the daemon's own socket.

The receiver itself is Rust and tested there (``rust/canary_acq/tests``). Both
sides are held to the bytes in ``tests/fixtures/acq_wire``; here a stand-in
(``tests/acquisition_fake.py``) speaks them over a real Unix socket. What is
tested of the connection holds for ``canary-adc`` too: it is the same client.
"""

from __future__ import annotations

import asyncio
import random
import socket
import struct
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import can
import pytest
import yaml
from can.interfaces.socketcan import constants
from can.interfaces.socketcan.socketcan import capture_message
from pydantic import ValidationError

from src.collection import (
    acquisition_client,
    acquisition_programs,
    can_obd_collector,
    collectors,
    private_traffic,
)
from src.collection.acquisition_client import (
    AcquisitionError,
    Packet,
    ack_request,
    parse_packet,
    subscribe_request,
)
from src.collection.can_bus import POLLING_PRIORITY, broadcast_tap, mark_as_polling
from src.collection.can_collector import CanReceiveStats
from src.collection.can_receiver import (
    DIAGNOSTIC_FILTERS,
    PROGRAM,
    collect_can_from_receiver,
    records_from,
)
from src.collection.reconnect import ReconnectPolicy
from src.collection.vehicle_power import ASLEEP_SECONDS, VehiclePower
from src.config import CanReceiverConfig, HardwareConfig
from src.telemetry import TelemetryRecord
from src.yaml_load import load_yaml
from tests.acquisition_fake import ANY_AGE, AcquisitionServer, encode, packet, wire
from tests.configs import EXAMPLE_YAML, isolated_config
from tests.waits import HANG_GUARD_SECONDS, wait_until

RETRY_AT_ONCE = ReconnectPolicy(initial_delay_seconds=0.01, max_delay_seconds=0.01)
EFF, RTR, ERR = 0x8000_0000, 0x4000_0000, 0x2000_0000

Frame = tuple[int, int, int, bytes]


@pytest.fixture(autouse=True)
def _no_private_traffic() -> Iterator[None]:
    private_traffic.reset()
    yield
    private_traffic.reset()


def _frames(ids: range, *, age: float = 0.0) -> list[Frame]:
    now = time.time_ns() - int(age * 1e9)
    return [(now + i, 0x100 + i, 2, bytes([i % 256, 1]) + bytes(6)) for i in ids]


# -- the wire ---------------------------------------------------------------


def test_the_rust_side_and_this_one_agree_on_every_byte() -> None:
    sent = wire("can_v1.txt")
    batch = parse_packet(PROGRAM, sent["batch"])
    assert batch == Packet(
        first_seq=0x1_0000_0002,
        records=[
            (1_798_588_800_123_456_789, 0x1F9, 8, bytes.fromhex("0512ff00807f01fe")),
            (1_798_588_800_124_000_000, EFF | 0x18DAF110, 3, bytes([1, 2, 3, 0, 0, 0, 0, 0])),
            (1_798_588_800_125_000_000, ERR | 0x4, 8, bytes([0, 1, 0, 0, 0, 0, 0, 0])),
            (1_798_588_800_126_000_000, RTR | 0x321, 2, bytes(8)),
        ],
        lost_reading=3,
        overrun=5,
        expired=7,
        pending=10,
        link_up=True,
        realtime=False,
        instance=1_798_588_700_000_000_001,
        capacity=524_288,
    )
    assert subscribe_request(5.0) == sent["subscribe_5000ms"]
    assert ack_request(batch.first_seq) == sent["ack_4294967298"]


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (b"\x01\x00", "2-byte packet"),
        (encode(PROGRAM, packet([]), version=2), "speaks protocol 2, this daemon 1"),
        (encode(PROGRAM, packet([]), kind=9), "malformed"),
        (encode(PROGRAM, packet(_frames(range(2))))[:-1], "malformed"),
    ],
    ids=["short", "version", "kind", "truncated"],
)
def test_a_packet_it_cannot_read_is_refused(data: bytes, why: str) -> None:
    with pytest.raises(AcquisitionError, match=why):
        parse_packet(PROGRAM, data)


# -- the same frame, the same record ----------------------------------------


def _as_python_can(frame: Frame) -> can.Message:
    """``frame`` through python-can's own SocketCAN parser, as the daemon's
    readers get it."""
    stamp, word, length, data = frame
    seconds, nanoseconds = divmod(stamp, 1_000_000_000)
    ancillary = [
        (
            socket.SOL_SOCKET,
            constants.SO_TIMESTAMPNS,
            struct.pack("@ll", seconds, nanoseconds),
        )
    ]
    raw = struct.pack("=IB3x8s", word, length, data)
    sock = SimpleNamespace(recvmsg=lambda *_: (raw, ancillary, 0, ("can0",)))
    message = capture_message(sock)  # type: ignore[arg-type]
    assert message is not None
    return message


def test_both_paths_store_the_same_record_for_the_same_frame() -> None:
    rng = random.Random(106)
    now = time.time_ns()
    frames: list[Frame] = []
    for index in range(2000):
        word = rng.choice([rng.randrange(0x800), 0x7DF, 0x7E0, 0x7E8, EFF | rng.randrange(1 << 29)])
        word |= rng.choice([0, 0, 0, RTR, ERR])
        length = rng.randrange(9)
        data = rng.randbytes(length) + bytes(8 - length)
        frames.append((now - 2_000_000_000 + index * 1000, word, length, data))
    # 0x7E0 and 0x7E8 are private for part of the time.
    private_traffic.hold("backup", [0x7E0, 0x7E8], now=now / 1e9 - 1.9995)
    private_traffic.release("backup", now=now / 1e9 - 1.9985)

    expected: list[TelemetryRecord] = []
    tap = broadcast_tap(VehiclePower(), expected.append)
    for frame in frames:
        tap(_as_python_can(frame))
    records = records_from(packet(frames), VehiclePower(), now=now / 1e9, monotonic=50.0)

    assert records == expected
    assert 1500 < len(records) < len(frames), "the private window excluded nothing, or everything"
    kinds = {record.metadata.get("frame_kind") for record in records}
    assert kinds == {None, "error", "remote"}


def test_a_late_frame_keeps_the_time_it_arrived() -> None:
    now = time.time()
    (record,) = records_from(
        packet(_frames(range(1), age=45.0)), VehiclePower(), now=now, monotonic=0.0
    )
    assert now - record.timestamp.timestamp() == pytest.approx(45.0, abs=1.0)


def test_a_backlog_says_when_the_bus_was_awake_not_that_it_is() -> None:
    power = VehiclePower()
    now = time.time()
    records_from(packet(_frames(range(3), age=30.0)), power, now=now, monotonic=1000.0)
    assert power.bus_silent_for(now=1000.0) == pytest.approx(30.0, abs=1.0)
    # The OBD loop has since heard a module; an older frame does not undo that.
    power.note_bus_frame(at=999.0)
    records_from(packet(_frames(range(3), age=20.0)), power, now=now, monotonic=1000.0)
    assert power.bus_silent_for(now=1000.0) == 1.0


def test_a_testers_request_is_not_a_module_talking() -> None:
    power = VehiclePower()
    frame = (time.time_ns(), 0x7E0, 8, bytes(8))
    assert len(records_from(packet([frame]), power, now=time.time(), monotonic=1.0)) == 1
    assert power.bus_silent_for(now=1.0) is None


# -- the connection ---------------------------------------------------------


class Collecting:
    def __init__(self, path: Path, *, maxsize: int = 0) -> None:
        self.queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue(maxsize=maxsize)
        self.stop = asyncio.Event()
        self.states: list[dict[str, Any]] = []
        self.stats: list[CanReceiveStats] = []
        self.spec = CanReceiverConfig(mode="process", socket=path, backlog_seconds=60.0)

    async def run(self) -> None:
        await collect_can_from_receiver(
            self.spec,
            self.queue,
            self.stop,
            reconnect_policy=RETRY_AT_ONCE,
            on_receive_stats=self.stats.append,
            on_state=self.states.append,
            power=VehiclePower(),
        )

    def ids(self) -> list[int]:
        records = [self.queue.get_nowait() for _ in range(self.queue.qsize())]
        return [int(str(record.metadata["can_id"])) for record in records]


@asynccontextmanager
async def collecting(path: Path, *, maxsize: int = 0) -> AsyncIterator[Collecting]:
    run = Collecting(path, maxsize=maxsize)
    task = asyncio.create_task(run.run())
    try:
        yield run
    finally:
        run.stop.set()
        await asyncio.wait_for(task, HANG_GUARD_SECONDS)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "rx.sock"


async def test_frames_are_queued_in_order_and_then_acknowledged(path: Path) -> None:
    receiver = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        assert await receiver.subscription(packet([], pending=3)) == 60_000
        await receiver.send(packet(_frames(range(3))))
        assert await receiver.acknowledged() == 3
        await receiver.send(packet(_frames(range(3, 5)), first_seq=3))
        assert await receiver.acknowledged() == 5
        assert run.ids() == [0x100, 0x101, 0x102, 0x103, 0x104]
    assert (run.stats[-1].frames, run.stats[-1].handoff.dropped) == (5, 0)
    receiver.close()


async def test_a_full_queue_leaves_the_frames_with_the_receiver(path: Path) -> None:
    receiver = AcquisitionServer(PROGRAM, path)
    async with collecting(path, maxsize=20) as run:
        await receiver.subscription(packet([]))
        await receiver.send(packet(_frames(range(8))))
        assert await receiver.acknowledged() == 8
        # Half the queue is this collector's; eight more would pass it.
        await receiver.send(packet(_frames(range(8, 16)), first_seq=8))
        await asyncio.sleep(0.1)
        assert run.queue.qsize() == 8
        assert not receiver.unread(), "acknowledged frames it had not queued"
        first = run.ids()
        assert await receiver.acknowledged() == 16
        assert [*first, *run.ids()] == [0x100 + i for i in range(16)]
    receiver.close()


async def test_a_reconnect_asks_for_everything_still_owed(path: Path) -> None:
    receiver = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        assert await receiver.subscription(packet([], lost_reading=40, overrun=9)) == 60_000
        receiver.hang_up()
        assert await receiver.subscription(packet([], lost_reading=42, overrun=10)) == ANY_AGE
        await receiver.send(packet([], lost_reading=45, overrun=10))
        await wait_until(
            lambda: run.stats[-1].socket_dropped == 5, what="the receiver's losses counted"
        )
        # What it had lost before this daemon subscribed is not in there.
        assert run.stats[-1].handoff.dropped == 1
        assert run.stats[-1].reconnects == 1
        # A new run of the receiver counts from zero again.
        receiver.hang_up()
        await receiver.subscription(packet([], lost_reading=2, instance=2))
        await wait_until(lambda: run.stats[-1].reconnects == 2, what="the second reconnect")
        assert run.stats[-1].socket_dropped == 7
    receiver.close()


async def test_a_missing_receiver_is_named_and_waited_for(path: Path) -> None:
    async with collecting(path) as run:
        await wait_until(lambda: len(run.states) > 2, what="a few attempts")
        assert run.states[-1]["connected"] is False
        assert "FileNotFoundError" in run.states[-1]["error"]
        receiver = AcquisitionServer(PROGRAM, path)
        await receiver.subscription(packet([], link_up=False, expired=12))
        await wait_until(lambda: run.states[-1]["connected"], what="the connection")
        assert run.states[-1]["error"] is None
        assert run.states[-1]["link_up"] is False
        assert run.states[-1]["expired_total"] == 12
    receiver.close()


async def test_a_receiver_that_goes_silent_is_given_up_on(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acquisition_client, "SILENT_SECONDS", 0.05)
    receiver = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        await receiver.subscription(packet([]))
        await wait_until(
            lambda: any("nothing from" in str(state["error"]) for state in run.states),
            what="the silence noticed",
        )
    receiver.close()


async def test_a_stall_of_the_daemon_is_not_taken_for_the_receivers_silence(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acquisition_client, "SILENT_SECONDS", 0.2)
    receiver = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        await receiver.subscription(packet([]))
        await wait_until(lambda: run.states[-1]["connected"], what="the connection")
        for first in (0, 3):
            await receiver.send(packet(_frames(range(first, first + 3)), first_seq=first))
        time.sleep(0.5)  # the whole event loop, as a garbage collection does
        assert await receiver.acknowledged() == 3
        assert await receiver.acknowledged() == 6
        assert run.ids() == [0x100 + i for i in range(6)]
        assert run.stats[-1].reconnects == 0
        assert not any(state["error"] for state in run.states)
    receiver.close()


async def test_a_batch_that_went_missing_is_asked_for_again(path: Path) -> None:
    receiver = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        await receiver.subscription(packet([]))
        await receiver.send(packet(_frames(range(3))))
        assert await receiver.acknowledged() == 3
        # Four were overwritten before they could be sent: that is said, and
        # nothing is missing without a word.
        await receiver.send(packet(_frames(range(7, 9)), first_seq=7, overrun=4))
        assert await receiver.acknowledged() == 9
        await receiver.send(packet(_frames(range(12, 14)), first_seq=12, overrun=4))
        assert await receiver.subscription(packet([], first_seq=9, overrun=4)) == ANY_AGE
        assert any("from record 9 to 12" in str(state["error"]) for state in run.states)
        assert run.ids() == [0x100, 0x101, 0x102, 0x107, 0x108]
    receiver.close()


async def test_another_protocol_is_reported_not_guessed_at(path: Path) -> None:
    receiver = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        await receiver.subscription(packet([]), version=2)
        await wait_until(
            lambda: any("protocol 2" in str(state["error"]) for state in run.states),
            what="the version refused",
        )
    receiver.close()


async def test_stopping_does_not_wait_for_the_receiver(path: Path) -> None:
    receiver = AcquisitionServer(PROGRAM, path)
    async with collecting(path) as run:
        await receiver.subscription(packet([]))
        await wait_until(lambda: run.states[-1]["connected"], what="the connection")
        began = time.monotonic()
    # The receiver has said nothing since; a stop is not held up by that.
    assert time.monotonic() - began < acquisition_client.SILENT_SECONDS / 2
    receiver.close()


# -- the OBD loop beside it -------------------------------------------------


class _Bus:
    """Records its filters, and hears one module when it listens to everything."""

    def __init__(self) -> None:
        self.filters: list[Any] = []
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def set_filters(self, filters: Any) -> None:
        self.filters.append(filters)

    def recv(self, timeout: float | None = None) -> can.Message:
        return can.Message(arbitration_id=0x1F9, data=b"\x01", timestamp=time.time())

    def shutdown(self) -> None:
        self.socket.close()

    def priority(self) -> int:
        return self.socket.getsockopt(socket.SOL_SOCKET, socket.SO_PRIORITY)


async def test_the_obd_loop_stores_no_broadcast_and_still_hears_the_engine_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = _Bus()
    stop = asyncio.Event()
    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue()
    power = VehiclePower()
    power.note(12.6)
    loop = asyncio.get_running_loop()
    filters_while_polling: list[Any] = []
    priorities: list[int] = []

    def poll(bus: Any, _spec: Any, *, on_frame: Any, stop_event: Any, **_: Any) -> None:
        filters_while_polling.append(bus.filters[-1])
        priorities.append(bus.priority())
        on_frame(can.Message(arbitration_id=0x7E8, data=b"\x03"))
        loop.call_soon_threadsafe(stop.set)
        stop_event.wait(HANG_GUARD_SECONDS)

    monkeypatch.setattr(can_obd_collector, "run_can_obd_loop", poll)
    await asyncio.wait_for(
        can_obd_collector.collect_can_obd_from_config(
            SimpleNamespace(can=SimpleNamespace(interface="x", channel="y")),  # type: ignore[arg-type]
            queue,
            stop,
            factory=lambda _spec: bus,  # type: ignore[arg-type,return-value]
            power=power,
            sleeps_with_bus=True,
            records_broadcast=False,
        ),
        HANG_GUARD_SECONDS,
    )
    # Asleep, it listened to everything, and what it heard woke it; polling,
    # it takes diagnostic frames only. Neither was stored.
    assert bus.filters[0] is None
    assert filters_while_polling == [DIAGNOSTIC_FILTERS]
    # So that the receiver can leave the loop's own requests out, and no others.
    assert priorities == [POLLING_PRIORITY]
    silent = power.bus_silent_for()
    assert silent is not None and silent < ASLEEP_SECONDS + HANG_GUARD_SECONDS
    assert queue.empty()


def test_both_sides_know_the_obd_loop_by_the_same_mark() -> None:
    source = Path("rust/canary_acq/src/can.rs").read_text()
    assert f"const POLLING_PRIORITY: u32 = {POLLING_PRIORITY};" in source
    plain = _Bus()
    assert plain.priority() != POLLING_PRIORITY
    mark_as_polling(plain)  # type: ignore[arg-type]
    assert plain.priority() == POLLING_PRIORITY
    plain.shutdown()


@pytest.mark.parametrize("can_id", [0x7DF, 0x7E0, 0x7E8, 0x7EF, 0x745, 0x765])
def test_the_filter_passes_every_diagnostic_id(can_id: int) -> None:
    (rule,) = DIAGNOSTIC_FILTERS
    assert can_id & rule["can_mask"] == rule["can_id"]


# -- configuration ----------------------------------------------------------


def _hardware(**changes: Any) -> HardwareConfig:
    base: dict[str, Any] = {
        "elm327_port": "/dev/null",
        "can": {"interface": "socketcan", "channel": "can0", "bitrate": 500_000},
    }
    return HardwareConfig.model_validate({**base, **changes})


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where the Rust programs would be on this machine: empty."""
    directory = tmp_path / "installed"
    directory.mkdir()
    monkeypatch.setattr(acquisition_programs, "INSTALLED", directory)
    return directory


def _install(directory: Path) -> None:
    program = directory / "canary-can-rx"
    program.write_text("")
    program.chmod(0o755)


def test_by_default_the_receiver_takes_the_bus_where_it_is_installed(installed: Path) -> None:
    uses = acquisition_programs.uses_can_receiver
    assert _hardware().can_receiver.mode == "auto"
    assert not uses(_hardware()), "a desk, or a Pi that could not build it"
    assert uses(_hardware(can_receiver={"mode": "process"})), "asked for: its absence is an error"

    _install(installed)
    assert uses(_hardware())
    assert not uses(_hardware(can_receiver={"mode": "daemon"}))
    # Its service receives can0 and nothing else.
    for bus in (("slcan", "/dev/ttyACM0"), ("virtual", "can0"), ("socketcan", "vcan0")):
        can = {"interface": bus[0], "channel": bus[1], "bitrate": 500_000}
        assert not uses(_hardware(can=can)), bus


def test_the_receiver_needs_a_socketcan_interface() -> None:
    slcan = {"interface": "slcan", "channel": "/dev/ttyACM0", "bitrate": 500_000}
    _hardware(can=slcan)
    with pytest.raises(ValidationError, match="receives a SocketCAN interface"):
        _hardware(can=slcan, can_receiver={"mode": "process"})


def test_only_a_config_that_uses_the_receiver_asks_for_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = EXAMPLE_YAML.read_text()
    config = tmp_path / "canary.yaml"
    config.write_text(text)
    assert acquisition_programs.main([str(config)]) == 0
    assert capsys.readouterr().out == ""
    data = load_yaml(text)
    data["hardware"]["can"].update(interface="socketcan", channel="can0")
    for mode, wanted, required in (
        ("auto", "canary-can-rx\n", ""),
        ("process", "canary-can-rx\n", "canary-can-rx\n"),
        ("daemon", "", ""),
    ):
        data["hardware"]["can_receiver"] = {"mode": mode}
        config.write_text(yaml.safe_dump(data))
        assert acquisition_programs.main([str(config)]) == 0
        assert capsys.readouterr().out == wanted, mode
        assert acquisition_programs.main([str(config), "--required"]) == 0
        assert capsys.readouterr().out == required, mode


def test_a_new_pi_gets_the_receiver(capsys: pytest.CaptureFixture[str]) -> None:
    assert acquisition_programs.main([str(EXAMPLE_YAML.with_name("canary.pi.example.yaml"))]) == 0
    assert capsys.readouterr().out == "canary-can-rx\n"


@pytest.mark.parametrize("obd_source", ["canable", "disabled"])
@pytest.mark.parametrize("mode", ["daemon", "process", "auto", "auto, installed"])
async def test_exactly_one_collector_records_the_bus(
    obd_source: str, mode: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, installed: Path
) -> None:
    recording: list[str] = []
    mode, _, there = mode.partition(", ")
    if there:
        _install(installed)

    async def receiver(*_: Any, **__: Any) -> None:
        recording.append("receiver")

    async def passive(*_: Any, **__: Any) -> None:
        recording.append("daemon")

    async def obd(*_: Any, records_broadcast: bool, **__: Any) -> None:
        if records_broadcast:
            recording.append("daemon")

    monkeypatch.setattr(collectors, "collect_can_from_receiver", receiver)
    monkeypatch.setattr(collectors, "collect_can_from_config", passive)
    monkeypatch.setattr(collectors, "collect_can_obd_from_config", obd)
    config = isolated_config(tmp_path)
    config = config.model_copy(
        update={
            "hardware": config.hardware.model_copy(
                update={
                    "can_receiver": CanReceiverConfig(mode=mode),  # type: ignore[arg-type]
                    "can": _hardware().can,
                }
            ),
            "collection": config.collection.model_copy(update={"obd_source": obd_source}),
        }
    )
    for start in collectors.default_collectors(config):
        await start(asyncio.Queue(), asyncio.Event())
    assert recording == ["receiver" if mode == "process" or there else "daemon"]
