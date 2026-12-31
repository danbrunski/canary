"""H10.12 / H10.13 — sending pressure ratio and charge temperature on the bus.

The program that sends is Rust and tested there (``rust/canary_acq/tests/feed.rs``
on a real socket, ``feed.rs`` and ``feed_values.rs`` beside the code). Here
``FakeProgram`` stands in for it, and does what it does with a permission: send
until it runs out, is withdrawn or the connection closes. Both sides are held to
``tests/fixtures/acq_wire/feed_*_v1.txt``.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import cache, partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import can
import httpx
import pytest
from pydantic import ValidationError

from src.collection import measurement_feed, private_traffic, tx_gate
from src.collection.can_bus import broadcast_tap
from src.collection.can_receiver import records_from, wake_tap
from src.collection.measurement_feed import (
    BARO_CHANNEL,
    OWNER,
    FeedLink,
    FeedOrder,
    FeedRefusedError,
    MeasurementFeed,
    _adc_lines,
    order_for,
    setup_text,
)
from src.collection.process_state import reset_process_state_for_tests
from src.collection.queueing import threadsafe_enqueue
from src.collection.vehicle_power import VehiclePower
from src.config import CanaryConfig
from src.daemon import build_components, run_daemon
from src.daemon.ingress import LiveIngress
from src.dashboard.api import create_app
from src.decode.hat_adc_board import CODES, load_hat_adc_board
from src.paths import DATA_DIR, REPO_ROOT
from src.session import format_session_timestamp
from src.storage.parquet_writer import write_records_to_parquet
from src.telemetry import REPLAY_SOURCE_AT_KEY, TelemetryRecord
from src.vehicle.charge_air import ChargeAirSensor, absolute_kpa_from_ratio, charge_temp_c
from src.vehicle.measurement_feed import (
    FeedFrame,
    FeedFrameError,
    FeedReader,
    FeedStatus,
    VehicleCanIds,
    crc8_j1850,
    load_feed_frame,
)
from src.vehicle.profiles import VehicleProfile, scope_config
from src.yaml_load import load_yaml
from tests.acquisition_fake import packet
from tests.builders import AUTH, TOKEN, scoped_config
from tests.configs import isolated_config
from tests.waits import HANG_GUARD_SECONDS, settle, wait_until
from tools import count_can_ids, feed_age
from tools.feed_age import Outcome

PLATFORM = DATA_DIR / "platforms" / "nissan-xterra-n50"
WIRE = REPO_ROOT / "tests" / "fixtures" / "acq_wire"
FRAME = FeedFrame.model_validate(load_yaml((PLATFORM / "measurement_feed.yaml").read_text()))
IDS = VehicleCanIds.model_validate(load_yaml((PLATFORM / "can_ids.yaml").read_text()))

#: A pressure line and an NTC of the fixture's own, so that a new calibration of
#: the truck's sensor does not change it.
SLOPE, OFFSET = 68.0, -17.0
TABLE = [(9400.0, -10.0), (2500.0, 20.0), (830.0, 50.0), (320.0, 80.0)]


def until(predicate: Callable[[], bool], what: str) -> None:
    give_up = time.monotonic() + HANG_GUARD_SECONDS
    while not predicate():
        assert time.monotonic() < give_up, f"hung: {what}"
        time.sleep(0.005)


class FakeProgram:
    """``canary-adc``'s feed socket. ``sent`` is when each frame would have gone
    out: every 10 ms for as long as it is permitted."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.requests: list[str] = []
        self.sent: list[float] = []
        self.held: list[float] = []
        self.refuse: str | None = None
        #: The answer to a hold waits for this.
        self.answer_holds = threading.Event()
        self.answer_holds.set()
        self.state: dict[str, str] = {}
        #: As the Rust side's: a hold is answered only once no later frame can go.
        self._lock = threading.Lock()
        self._deadline = 0
        self._client: socket.socket | None = None
        self._closed = threading.Event()
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self._listener.bind(str(path))
        self._listener.listen(1)
        self._threads = [
            threading.Thread(target=run, daemon=True) for run in (self._serve, self._send)
        ]
        for thread in self._threads:
            thread.start()

    def _send(self) -> None:
        while not self._closed.wait(0.01):
            with self._lock:
                if time.monotonic_ns() < self._deadline:
                    self.sent.append(time.monotonic())

    def _serve(self) -> None:
        while not self._closed.is_set():
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            self._client = client
            with client:
                while request := self._receive(client):
                    self._handle(client, request)
            self._allow(0)  # what the Rust side does when a connection ends

    def _allow(self, deadline: int) -> None:
        with self._lock:
            self._deadline = deadline

    def allowed(self) -> bool:
        return self._deadline != 0

    @staticmethod
    def _receive(client: socket.socket) -> str:
        try:
            return client.recv(4096).decode()
        except OSError:
            return ""

    def _handle(self, client: socket.socket, request: str) -> None:
        kind, _, body = request.partition("\n")
        if self.refuse is not None:
            client.sendall(f"refused {self.refuse}".encode())
            return
        if kind == "permit":
            self._allow(int(body.splitlines()[0].split()[1]))
        elif kind == "hold":
            self._allow(0)
            self.held.append(time.monotonic())
        self.requests.append(request)
        if kind == "hold":
            self.answer_holds.wait(HANG_GUARD_SECONDS)
        state = {"running": "1", "sent": str(len(self.sent)), "error": "", **self.state}
        client.sendall("\n".join(["ok", *(f"{k} {v}" for k, v in state.items())]).encode())

    def hang_up(self) -> None:
        assert self._client is not None
        self._client.shutdown(socket.SHUT_RDWR)

    def permits(self) -> list[str]:
        return [r for r in self.requests if r.startswith("permit")]

    def close(self) -> None:
        self._closed.set()
        self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        if self._client is not None:
            self._client.close()
        for thread in self._threads:
            thread.join(HANG_GUARD_SECONDS)


@pytest.fixture
def program(tmp_path: Path) -> Iterator[FakeProgram]:
    fake = FakeProgram(tmp_path / "feed.sock")
    yield fake
    fake.close()


@pytest.fixture
def awake() -> Iterator[VehiclePower]:
    """A bus other modules are talking on, all the time."""
    power, done = VehiclePower(), threading.Event()

    def talk() -> None:
        while not done.wait(0.01):
            power.note_bus_frame()

    power.note_bus_frame()
    thread = threading.Thread(target=talk, daemon=True)
    thread.start()
    yield power
    done.set()
    thread.join()


@pytest.fixture
def feed() -> Iterator[MeasurementFeed]:
    one = MeasurementFeed()
    yield one
    one.disarm("test over")


def never() -> bool:
    """No replay is running."""
    return False


def _order(program: FakeProgram) -> FeedOrder:
    return FeedOrder(setup_text(FRAME, "can0", None), program.path, FRAME.frame.id, "synthetic")


def _silent(program: FakeProgram, *, since: float) -> bool:
    """No frame from ``since`` on, watched for 0.3 s: longer than a permission
    lasts, and six renewals."""
    time.sleep(0.3)
    return not [at for at in program.sent if at > since]


# --------------------------------------------------------------- when it sends


def test_armed_it_sends_and_disarmed_it_has_stopped(
    program: FakeProgram, awake: VehiclePower, feed: MeasurementFeed
) -> None:
    assert feed.snapshot() == {"armed": False, "sending": False, "last_end": None}
    assert not program.requests, "nothing happens before the operator arms it"
    feed.arm(_order(program), replaying=never, power=awake)
    assert program.requests[0] == f"setup\n{setup_text(FRAME, 'can0', None)}"
    until(lambda: len(program.sent) > 40, "sending for longer than one permission")
    assert feed.snapshot()["sending"] is True

    assert feed.disarm("test") is True
    stopped = time.monotonic()
    assert _silent(program, since=stopped)
    assert feed.snapshot() == {"armed": False, "sending": False, "last_end": "test"}


def _hold_the_ecm(holder: Any) -> Callable[[], None]:
    """What each of ``tx_gate``'s holders does, through its own door."""
    kind = tx_gate.HOLDERS[holder].kind
    if kind == "wire":
        tx_gate.claim_ecm_session(holder)
        return lambda: tx_gate.release_ecm_session(holder)
    if kind == "kept":
        tx_gate.keep_for_repair()
        return tx_gate.end_repair
    turn = tx_gate.take_turn(holder, why="test", expected_seconds=1.0, ttl_seconds=None)
    return turn.release


def _passive() -> Callable[[], None]:
    tx_gate.set_passive(True, source="test", persist=False)
    return _end_passive


def _end_passive() -> None:
    tx_gate.set_passive(False, source="test", persist=False)


REASONS: dict[str, Callable[[], Callable[[], None]]] = {
    "passive": _passive,
    **{holder: partial(_hold_the_ecm, holder) for holder in tx_gate.HOLDERS},
}


@pytest.mark.parametrize("reason", REASONS)
def test_nothing_is_sent_while_canary_must_not_transmit(
    reason: str, program: FakeProgram, awake: VehiclePower, feed: MeasurementFeed
) -> None:
    """Passive, a flash, a repair and everything else that has the ECM."""
    feed.arm(_order(program), replaying=never, power=awake)
    until(lambda: bool(program.sent), "sending")
    held = len(program.held)

    end = REASONS[reason]()
    try:
        until(lambda: len(program.held) > held, "told to hold")
        assert _silent(program, since=program.held[held])
        assert feed.snapshot()["armed"] is True and feed.snapshot()["sending"] is False
        assert feed.snapshot()["holding"] in ("passive", f"ecm_session:{reason}")
    finally:
        end()
    before = len(program.sent)
    until(lambda: len(program.sent) > before, "sending again")


@pytest.mark.parametrize("reason", ["passive", "ecu_flash", "ecu_repair"])
def test_armed_while_it_must_not_transmit_it_never_sends(
    reason: str, program: FakeProgram, awake: VehiclePower, feed: MeasurementFeed
) -> None:
    end = REASONS[reason]()
    try:
        feed.arm(_order(program), replaying=never, power=awake)
        until(lambda: bool(program.held), "told to hold")
        assert _silent(program, since=0.0)
        assert not program.permits()
    finally:
        end()


def test_it_does_not_keep_a_sleeping_bus_awake(program: FakeProgram, feed: MeasurementFeed) -> None:
    power = VehiclePower()
    feed.arm(_order(program), replaying=never, power=power)
    until(lambda: feed.snapshot()["holding"] == "bus_quiet", "holding: never heard anyone")
    assert program.held and not program.sent
    power.note_bus_frame()
    until(lambda: bool(program.sent), "sending once a module talks")
    until(lambda: feed.snapshot()["holding"] == "bus_quiet", "the last module went quiet")
    assert _silent(program, since=time.monotonic())


def test_it_holds_while_a_replay_runs(
    program: FakeProgram, awake: VehiclePower, feed: MeasurementFeed
) -> None:
    replaying = threading.Event()
    feed.arm(_order(program), replaying=replaying.is_set, power=awake)
    until(lambda: bool(program.sent), "sending")
    replaying.set()
    until(lambda: feed.snapshot()["holding"] == "replay", "holding for the replay")
    assert _silent(program, since=time.monotonic())
    replaying.clear()
    before = len(program.sent)
    until(lambda: len(program.sent) > before, "sending again")


def test_a_renewal_cannot_land_after_the_feed_was_ended(program: FakeProgram) -> None:
    link = FeedLink(program.path, setup_text(FRAME, "can0", None))
    link.permit(0.2, None)
    program.answer_holds.clear()
    ending = threading.Thread(target=link.end)
    ending.start()
    until(lambda: program.requests[-1] == "hold", "the hold")
    refused: list[str] = []

    def renew() -> None:
        try:
            link.permit(1.0, None)
        except FeedRefusedError as exc:
            refused.append(exc.reason)

    # They queue up behind the hold, and it has not been answered.
    renewals = [threading.Thread(target=renew) for _ in range(20)]
    for thread in renewals:
        thread.start()
    program.answer_holds.set()
    for thread in (ending, *renewals):
        thread.join(HANG_GUARD_SECONDS)
    assert program.requests[-1] == "hold" and not program.allowed()
    assert refused == ["ended"] * 20


@pytest.mark.parametrize("path", ["wake_tap", "broadcast_tap", "receiver"])
def test_an_error_frame_is_no_module_talking(path: str) -> None:
    """The controller reports one when nobody acknowledges what this host sends.
    Counted as a module, it kept the feed sending on a bus that had gone to sleep."""
    power = VehiclePower()

    def hear(can_id: int, *, error: bool) -> None:
        if path == "receiver":
            word = can_id | (0x2000_0000 if error else 0)
            batch = packet([(time.time_ns(), word, 8, bytes(8))])
            records = records_from(batch, power, now=time.time(), monotonic=time.monotonic())
            assert len(records) == 1, "recorded all the same"
            return
        tap = wake_tap(power) if path == "wake_tap" else broadcast_tap(power, lambda _record: None)
        tap(can.Message(arbitration_id=can_id, is_error_frame=error, data=bytes(8)))

    hear(0x004, error=True)
    hear(0x020, error=True)
    assert power.bus_silent_for() is None
    hear(0x1F9, error=False)
    assert power.bus_silent_for() is not None


def test_our_own_frames_are_no_module_talking() -> None:
    power = VehiclePower()
    tap = wake_tap(power)
    private_traffic.hold(OWNER, {FRAME.frame.id})
    try:
        tap(can.Message(arbitration_id=FRAME.frame.id, data=b"1", timestamp=time.time()))
        assert power.bus_silent_for() is None
        tap(can.Message(arbitration_id=0x1F9, data=b"1", timestamp=time.time()))
        assert power.bus_silent_for() is not None
    finally:
        private_traffic.release(OWNER)


def test_a_daemon_that_stalls_or_dies_has_stopped_it(
    program: FakeProgram,
    awake: VehiclePower,
    feed: MeasurementFeed,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stalled, go_on = threading.Event(), threading.Event()

    def stall() -> bool:
        if len(program.sent) > 5:
            stalled.set()
            go_on.wait(HANG_GUARD_SECONDS)
        return False

    feed.arm(_order(program), replaying=stall, power=awake)
    try:
        assert stalled.wait(HANG_GUARD_SECONDS)
        time.sleep(measurement_feed.PERMIT_SECONDS + 0.05)
        assert _silent(program, since=time.monotonic())
    finally:
        go_on.set()


# ------------------------------------------------------------- how it ends


def test_a_program_that_goes_away_ends_the_arming(
    program: FakeProgram, awake: VehiclePower, feed: MeasurementFeed
) -> None:
    feed.arm(_order(program), replaying=never, power=awake)
    until(lambda: bool(program.sent), "sending")
    program.hang_up()
    until(lambda: not feed.snapshot()["armed"], "disarmed")
    assert "canary-adc" in str(feed.snapshot()["last_end"])
    until(lambda: not program.allowed(), "the program saw the connection end")
    stopped = time.monotonic()
    assert _silent(program, since=stopped), "it does not start again by itself"


@pytest.mark.parametrize(
    ("state", "why"),
    [({"id_in_use": "1"}, "id_in_use"), ({"running": "0"}, "the sending thread ended")],
)
def test_the_program_saying_it_cannot_go_on_ends_the_arming(
    state: dict[str, str],
    why: str,
    program: FakeProgram,
    awake: VehiclePower,
    feed: MeasurementFeed,
) -> None:
    feed.arm(_order(program), replaying=never, power=awake)
    until(lambda: bool(program.sent), "sending")
    program.state = state
    until(lambda: not feed.snapshot()["armed"], "disarmed")
    assert feed.snapshot()["last_end"] == why


def test_a_program_that_refuses_or_is_not_there_is_named(
    program: FakeProgram, tmp_path: Path, feed: MeasurementFeed
) -> None:
    program.refuse = "can0: No such device"
    with pytest.raises(FeedRefusedError, match="No such device"):
        feed.arm(_order(program), replaying=never)
    missing = FeedOrder("", tmp_path / "nothing.sock", 0x6FF, "synthetic")
    with pytest.raises(FeedRefusedError, match=r"nothing\.sock"):
        feed.arm(missing, replaying=never)
    assert not feed.snapshot()["armed"]
    assert not private_traffic.is_private(0x6FF, time.time() + 1.0), "nothing left held"


def test_no_test_leaves_a_feed_running_into_the_next(
    program: FakeProgram, awake: VehiclePower
) -> None:
    measurement_feed.MEASUREMENT_FEED.arm(_order(program), replaying=never, power=awake)
    reset_process_state_for_tests()
    off = {"armed": False, "sending": False, "last_end": None}
    assert measurement_feed.MEASUREMENT_FEED.snapshot() == off


def test_its_frames_stay_out_of_recordings_while_it_is_armed(
    program: FakeProgram, awake: VehiclePower, feed: MeasurementFeed
) -> None:
    feed.arm(_order(program), replaying=never, power=awake)
    assert private_traffic.is_private(0x6FF, time.time())
    assert not private_traffic.is_private(0x1F9, time.time())
    feed.disarm("test")
    assert not private_traffic.is_private(0x6FF, time.time() + 1.0)


def _baro(kpa: Any, *, age: float = 0.0, **metadata: Any) -> TelemetryRecord:
    """The ECM's answer ``age`` seconds ago, in a poll round that began 2 s before."""
    at = time.time() - age
    return TelemetryRecord.from_epoch(
        at - 2.0,
        source="obd",
        channel=BARO_CHANNEL,
        value=kpa,
        unit="kPa",
        metadata={"acquired_at": at, **metadata},
    )


def _permitted_kpa(program: FakeProgram) -> list[float]:
    """The barometer in each permission so far, 0 where there was none."""
    lines = [permit.split("baro ")[1:] for permit in program.permits()]
    return [float(found[0].split()[0]) if found else 0.0 for found in lines]


def test_the_barometer_goes_along_with_its_age(
    program: FakeProgram, awake: VehiclePower, feed: MeasurementFeed
) -> None:
    feed.note(_baro(81.0, age=30.0))
    feed.arm(_order(program), replaying=never, power=awake)
    until(lambda: bool(program.permits()), "a permission")
    _, sent_until, baro = program.permits()[0].split("\n")
    kpa, at = baro.removeprefix("baro ").split()
    assert float(kpa) == 81.0
    asked_at = int(sent_until.removeprefix("until ")) - measurement_feed.PERMIT_SECONDS * 1e9
    assert (asked_at - int(at)) / 1e9 == pytest.approx(30.0, abs=1.0)
    for impossible in (0.0, 200.0, math.nan, 10**400, "81", None):
        feed.note(_baro(81.0))
        until(lambda: _permitted_kpa(program)[-1] == 81.0, "a reading")
        feed.note(_baro(impossible))
        until(lambda: _permitted_kpa(program)[-1] == 0.0, f"none for {impossible}")


def test_a_replayed_reading_is_no_barometer(
    program: FakeProgram, awake: VehiclePower, feed: MeasurementFeed
) -> None:
    """A daemon started on a stored session puts it through the collectors' door."""
    feed.note(_baro(81.0))
    feed.note(_baro(63.0, **{REPLAY_SOURCE_AT_KEY: 1_750_000_000.0}))
    feed.arm(_order(program), replaying=never, power=awake)
    until(lambda: len(program.permits()) > 2, "permissions")
    assert set(_permitted_kpa(program)) == {81.0}


async def test_what_the_listener_raises_costs_no_telemetry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Through the collectors' real hand-off. It ended the drain, and recording
    with it, while the statistics said that nothing was dropped."""
    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue()
    forwarded: list[int] = []

    def note(_record: TelemetryRecord) -> None:
        forwarded.append(queue.qsize())
        raise RuntimeError("a listener's own fault")

    ingress = LiveIngress(queue, note=note)
    handoff = threadsafe_enqueue(asyncio.get_running_loop(), ingress, max_batch=10)
    for _ in range(30):
        handoff(_baro(81.0))
    await wait_until(lambda: queue.qsize() == 30, what="all of them")
    await ingress.put(_baro(81.0))
    assert forwarded == list(range(1, 32)), "each was on the queue before it was told"
    assert handoff.stats().dropped == 0
    assert caplog.text.count("a listener on the live records failed") == 1


@pytest.mark.usefixtures("no_trip_end_digest_child")
async def test_the_daemon_gives_it_the_collectors_barometer_and_stops_it_last(
    daemon_config: CanaryConfig, program: FakeProgram, awake: VehiclePower
) -> None:
    """The daemon's own wiring, with a drive at 63 kPa replayed while the ECM says 81. The hold
    is left out here (``never``): the reading must be right without it."""
    config = daemon_config
    name = format_session_timestamp(datetime.now(UTC) - timedelta(hours=1))
    then = time.time() - 3600
    pass_at_63 = [TelemetryRecord.obd(then + i / 4, BARO_CHANNEL, 63.0, "kPa") for i in range(40)]
    write_records_to_parquet(pass_at_63, config.collection.storage_path / name, max_rows=1000)

    async def ecm(queue: asyncio.Queue[TelemetryRecord], stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            queue.put_nowait(_baro(81.0))
            await asyncio.sleep(0.02)

    components = build_components(config)
    stop = asyncio.Event()
    daemon = asyncio.create_task(run_daemon(config, stop, collectors=[ecm], components=components))
    feed = measurement_feed.MEASUREMENT_FEED
    try:
        await wait_until(
            lambda: components.replay_controller is not None and components.live_source is not None,
            what="the daemon starting",
        )
        controller, live = components.replay_controller, components.live_source
        assert controller is not None and live is not None
        feed.arm(_order(program), replaying=never, power=awake)
        await wait_until(lambda: 81.0 in _permitted_kpa(program), what="the ECM's reading")
        await controller.start(name, speed=1.0, loop=True)

        def replayed() -> bool:
            newest = live.latest_observation(f"obd:{BARO_CHANNEL}")
            return newest is not None and newest[0] == 63.0

        await wait_until(replayed, what="the daemon showing the stored drive's as the newest")
        during = len(program.permits())
        await wait_until(lambda: len(program.permits()) > during + 5, what="renewals")
        assert set(_permitted_kpa(program)) <= {0.0, 81.0}
        assert feed.snapshot()["armed"] is True
    finally:
        stop.set()
        await settle(daemon)
    assert feed.snapshot() == {"armed": False, "sending": False, "last_end": "daemon stopping"}


# ------------------------------------------------------------ what it may use


def test_the_id_is_one_nothing_on_the_vehicle_uses() -> None:
    assert FRAME.frame.id == 0x6FF
    assert IDS.refusal(FRAME.frame.id) is None
    bound = re.findall(r"can_id: (0x[0-9A-Fa-f]+)", (DATA_DIR / "bindings.yaml").read_text())
    assert bound and {int(i, 16) for i in bound} <= IDS.known(), "a bound id is a known one"


def test_no_known_id_can_be_chosen() -> None:
    known = IDS.known()
    assert {0x1F9, 0x742, 0x743, 0x745, 0x762, 0x765, 0x7DF, 0x7E0, 0x7E8} <= known
    assert [can_id for can_id in known if IDS.refusal(can_id) is None] == []


def test_an_id_that_would_go_ahead_of_the_ecm_is_refused() -> None:
    assert "would go ahead of" in str(IDS.refusal(0x001))
    assert "would go ahead of" in str(IDS.refusal(0x6F6))
    assert IDS.refusal(0x6F8) is None


def _vehicle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **files: str | None) -> CanaryConfig:
    """The real vehicle, with some of its files replaced (``None``: missing)."""

    class Found:
        def __init__(self, name: str) -> None:
            self.path = tmp_path / name

    def find(_config: CanaryConfig, name: str) -> Found:
        text = files.get(name.removesuffix(".yaml"), (PLATFORM / name).read_text())
        if text is None:
            raise FileNotFoundError(f"no {name}")
        (tmp_path / name).write_text(text)
        return Found(name)

    monkeypatch.setattr("src.vehicle.measurement_feed.config_data_file", find)
    return scoped_config(tmp_path)


def test_the_loader_refuses_a_frame_the_vehicle_cannot_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = (PLATFORM / "measurement_feed.yaml").read_text()
    assert load_feed_frame(_vehicle(tmp_path, monkeypatch)) == FRAME
    for can_id in (0x1F9, 0x7E0, 0x743, 0x233):
        taken = text.replace("id: 0x6FF", f"id: {can_id:#x}")
        with pytest.raises(FeedFrameError, match=f"0x{can_id:03X} is one of the ids"):
            load_feed_frame(_vehicle(tmp_path, monkeypatch, measurement_feed=taken))
    with pytest.raises(FileNotFoundError, match="can_ids"):
        load_feed_frame(_vehicle(tmp_path, monkeypatch, can_ids=None))


def test_a_vehicle_nobody_has_counted_is_refused_and_told_how(tmp_path: Path) -> None:
    """The 2013 and every new profile inherit the generation's files."""
    base = _with_feed(isolated_config(tmp_path, keep=("afr_calibration",)), "synthetic")

    def scoped(slug: str, year: int) -> CanaryConfig:
        profile = VehicleProfile(slug=slug, vin="", make="Nissan", model="Xterra", year=year)
        return scope_config(base, profile)

    for counted in ("nissan-xterra-2008", "5n1an08w28c539868"):
        assert load_feed_frame(scoped(counted, 2008)) == FRAME
    for other, year in (("nissan-xterra-2013", 2013), ("somebody-elses", 2008)):
        with pytest.raises(FeedRefusedError, match=rf"not on {other}.*count_can_ids") as refused:
            order_for(scoped(other, year))
        assert refused.value.reason == "frame_refused"
        assert "under counted_on" in refused.value.detail
    with pytest.raises(FeedFrameError, match="names no vehicle"):
        load_feed_frame(isolated_config(tmp_path, vehicle={"make": "Nissan", "model": "Xterra"}))


def test_a_daemon_that_replays_a_stored_session_refuses(tmp_path: Path) -> None:
    config = _scoped_with_feed(tmp_path, "synthetic")
    config.collection.replay_session = "2026-12-29T150000"
    with pytest.raises(FeedRefusedError, match="replays a stored session"):
        order_for(config)


@pytest.mark.parametrize(
    ("was", "now", "why"),
    [
        ("counter: {byte: 5}", "counter: {byte: 4}", "each needs its own"),
        ("checksum: {byte: 6}", "checksum: {byte: 7}", "each needs its own"),
        ("stale: 2", "stale: 1", "share a code"),
        ("synthetic: 4", "synthetic: 0", "greater than or equal to 1"),
        ("id: 0x6FF", "id: 0x18FF", "less than or equal to 2047"),
        ("silence_ms: 25", "silence_ms: 20", "over two periods"),
    ],
)
def test_a_layout_that_could_be_misread_is_refused(was: str, now: str, why: str) -> None:
    text = (PLATFORM / "measurement_feed.yaml").read_text()
    assert was in text
    with pytest.raises(ValidationError, match=why):
        FeedFrame.model_validate(load_yaml(text.replace(was, now)))


# ------------------------------------------------------------------ the config


def _with_feed(config: CanaryConfig, source: str, **hat_adc: Any) -> CanaryConfig:
    data = config.model_dump(mode="python", exclude_unset=False)
    data["hardware"]["can"]["interface"] = "socketcan"
    data["hardware"]["measurement_feed"] = {"enabled": True, "source": source}
    data["hardware"]["hat_adc"].update(hat_adc)
    return CanaryConfig.model_validate(data)


def test_the_source_must_exist_and_only_a_bench_may_make_readings_up(tmp_path: Path) -> None:
    config = scoped_config(tmp_path)
    assert config.hardware.measurement_feed.enabled is False
    _with_feed(config, "synthetic")
    _with_feed(config, "adc", enabled=True, reader="process")
    with pytest.raises(ValidationError, match="reader: process"):
        _with_feed(config, "adc", enabled=True, reader="thread")
    with pytest.raises(ValidationError, match="for a bench without the ADC"):
        _with_feed(config, "synthetic", enabled=True, reader="process")
    with pytest.raises(ValidationError, match="SocketCAN"):
        data = _with_feed(config, "synthetic").model_dump(mode="python", exclude_unset=False)
        data["hardware"]["can"]["interface"] = "virtual"
        CanaryConfig.model_validate(data)


_TRUCK = VehicleProfile(slug="nissan-xterra-2008", vin="", make="Nissan", model="Xterra", year=2008)


def _scoped_with_feed(tmp_path: Path, source: str, **hat_adc: Any) -> CanaryConfig:
    """The truck, and its generation's files."""
    config = _with_feed(isolated_config(tmp_path, keep=("afr_calibration",)), source, **hat_adc)
    return scope_config(config, _TRUCK)


def test_what_the_truck_would_send(tmp_path: Path) -> None:
    order = order_for(_scoped_with_feed(tmp_path, "adc", enabled=True, reader="process"))
    assert order.can_id == 0x6FF
    assert "source adc" in order.setup and "source synthetic" not in order.setup
    assert set(order.scale_status) == {"pressure", "temperature"}


def test_a_config_without_it_refuses_to_arm(tmp_path: Path) -> None:
    with pytest.raises(FeedRefusedError, match="enabled is false"):
        order_for(scoped_config(tmp_path))


# ------------------------------------------------------------------- the route


async def test_only_the_route_arms_it_and_a_restart_forgets(
    tmp_path: Path, program: FakeProgram, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CANARY_CONTROL_TOKEN", TOKEN)
    config = _scoped_with_feed(tmp_path, "synthetic")
    config.hardware.measurement_feed.socket = program.path
    feed = MeasurementFeed()
    monkeypatch.setattr("src.dashboard.routes.control.bus.MEASUREMENT_FEED", feed)
    controller = SimpleNamespace(running=False, replay_id="replay-x")
    controller.status = lambda: controller
    app = create_app(config, anomalies_dir=tmp_path / "an", replay_controller=cast(Any, controller))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://daemon", headers=AUTH
    ) as client:

        async def armed_now() -> bool:
            got = await client.get("/control/measurement-feed")
            return bool(got.json()["measurement_feed"]["armed"])

        assert await armed_now() is False
        armed = await client.post("/control/measurement-feed", json={"armed": True})
        assert armed.status_code == 200, armed.text
        assert armed.json()["measurement_feed"]["source"] == "synthetic"
        again = await client.post("/control/measurement-feed", json={"armed": True})
        assert again.status_code == 409 and again.json()["detail"]["error"] == "already_armed"
        assert await armed_now() is True
        assert feed.snapshot()["holding"] != "replay"
        controller.running = True
        until(lambda: feed.snapshot()["holding"] == "replay", "holding for the replay")
        off = await client.post("/control/measurement-feed", json={"armed": False})
        assert off.json()["measurement_feed"]["armed"] is False
    # What a restarted daemon starts from, with this one's files still there.
    assert MeasurementFeed().snapshot()["armed"] is False
    left = [p for p in tmp_path.rglob("*") if p.is_file() and "measurement_feed" in p.read_text()]
    assert not left


# --------------------------------------------------- the same values on both sides


def _fixture(name: str, text: str) -> None:
    if os.environ.get("UPDATE_ACQ_WIRE"):
        (WIRE / name).write_text(text)
    assert (WIRE / name).read_text() == text


def _calibrated() -> tuple[Any, Any]:
    path = DATA_DIR / "nissan-xterra-2008" / "charge_air_sensor.yaml"
    sensor = ChargeAirSensor.model_validate(load_yaml(path.read_text()))
    temperature = sensor.temperature.model_copy(update={"table_ohm_degc": TABLE})
    board = load_hat_adc_board(DATA_DIR / "hat_adc_rev2_1.yaml")
    return board, sensor.model_copy(update={"temperature": temperature})


def test_the_setup_is_the_one_the_program_is_tested_with() -> None:
    board, sensor = _calibrated()
    adc = _adc_lines(board, sensor, SLOPE, OFFSET)
    text = "\n\n".join(
        f"[{name}]\n{setup_text(FRAME, 'can0', lines)}"
        for name, lines in (("synthetic", None), ("adc", adc))
    )
    _fixture("feed_setup_v1.txt", text + "\n")


def test_the_program_sends_what_the_daemon_would_have_worked_out() -> None:
    """``feed.rs`` (Rust) writes this file from ADC codes; here the same codes go
    through the converters the dashboard uses."""
    board, sensor = _calibrated()
    lsb = board.full_scale_volts / CODES
    [v1] = [p for p in board.voltage_ports if p.name == "V1"]
    [r1] = [p for p in board.resistive_ports if p.name == "R1"]
    seen = []
    for line in (WIRE / "feed_frames_v1.txt").read_text().splitlines():
        codes, baro, age_ms, counter, frame = line.split()
        by_input = dict(enumerate(int(code) for code in codes.split(",")))
        volts = {at: code * lsb for at, code in by_input.items()}
        supply = board.sensor_supply_volts(volts[board.sensor_supply.input])
        node = board.node_volts(
            volts[v1.input], series_ohms=v1.series_ohms, match_ohms=v1.match_ohms
        )
        node_r = board.node_volts(
            volts[r1.input], series_ohms=r1.series_ohms, match_ohms=r1.match_ohms
        )
        kpa = absolute_kpa_from_ratio(node / supply, slope_kpa_per_v=SLOPE, offset_kpa=OFFSET)
        degc = charge_temp_c(board.resistance(r1, node_r, supply), TABLE)
        if supply < board.sensor_supply.min_volts:
            kpa = degc = None

        can_id, _, data = frame.partition("#")
        assert int(can_id, 16) == FRAME.frame.id
        values = FRAME.read(bytes.fromhex(data))
        for sent, expected, step in (
            (values.pressure_ratio, None if kpa is None else kpa / float(baro), 1 / 8192),
            (values.charge_temp_c, degc, 1 / 128),
        ):
            if expected is None:
                assert sent is None, line
            else:
                assert sent == pytest.approx(expected, abs=0.51 * step), line
        fault = kpa is None or degc is None
        late = float(age_ms) > FRAME.stale_after_ms
        assert values.status == ("sensor_fault" if fault else "stale" if late else "measured")
        assert values.counter == int(counter)
        seen.append(values.status)
    assert set(seen) == {"measured", "stale", "sensor_fault"}


def test_a_changed_byte_is_not_read() -> None:
    assert crc8_j1850(b"123456789") == 0x4B
    line = (WIRE / "feed_frames_v1.txt").read_text().splitlines()[0]
    data = bytes.fromhex(line.partition("#")[2])
    FRAME.read(data)
    for at in range(len(data)):
        changed = bytes(b ^ (at == i) for i, b in enumerate(data))
        with pytest.raises(ValueError, match="checksum"):
            FRAME.read(changed)


def test_a_listener_discards_what_comes_right_after_a_silence() -> None:
    """It may have waited in the controller since the bus went to sleep, and still
    says measured."""

    def used(reader: FeedReader, heard: dict[float, int]) -> list[float]:
        return [at for at, count in heard.items() if reader.take(_frame(count)[:7], at)]

    reader = FeedReader(FRAME)
    start = {0.0: 1, 0.01: 2, 0.02: 3, 0.03: 4, 0.05: 6}  # one missing is no silence
    assert used(reader, start) == [0.03, 0.05]
    # A module wakes. Two old frames back to back, then new ones.
    woken = {3600.0: 6, 3600.0003: 7, 3600.012: 8, 3600.022: 9, 3600.032: 10, 3600.042: 10}
    assert used(reader, woken) == [3600.032], "the last one's counter stood still"
    for status in ("stale", "sensor_fault", "synthetic"):
        reader = FeedReader(FRAME)
        taken = [reader.take(_frame(i, status)[:7], i / 100) for i in range(9)]
        assert taken == [None] * 9, status
    reader = FeedReader(FRAME)
    reader.take(bytes(7), 0.0)
    assert used(reader, {0.03: 1, 0.04: 2}) == [], "what is none of these ends no silence"


# --------------------------------------------------------- the measuring tool


def _frame(counter: int, status: str = "measured") -> bytes:
    return _frame_of(counter % 256, status)


@cache
def _frame_of(counter: int, status: str) -> bytes:
    data = bytearray(7)
    data[0:2], data[2:4] = (8192).to_bytes(2, "big"), (12_800).to_bytes(2, "big")
    data[4], data[5] = FRAME.status.codes()[cast(FeedStatus, status)], counter
    data[6] = FRAME.checksum_of(bytes(data))
    return bytes(data) + b"\0"


def _run(
    ages_ms: list[float],
    *,
    status: str = "measured",
    without: dict[int, Outcome | None] | None = None,
) -> list[feed_age.Sent]:
    """A moment per age. ``without``: what became of a moment instead (``None``:
    there is no record of it, and its number was not used)."""
    records: list[feed_age.Sent] = []
    for slot, age in enumerate(ages_ms):
        outcome = (without or {}).get(slot, Outcome.ON_THE_BUS)
        if outcome is None:
            continue
        on_the_bus = outcome is Outcome.ON_THE_BUS
        records.append(
            feed_age.Sent(
                stamp_ns=1_800_000_000_000_000_000 + slot * 10_000_000,
                age_ns=round(age * 1e6) if on_the_bus else -1,
                seq=len(records),
                slot=slot,
                late_us=100,
                wait_us=200,
                outcome=outcome,
                data=_frame(slot, status)
                if on_the_bus or outcome is Outcome.GIVEN_UP
                else bytes(8),
            )
        )
    return records


def _judge(records: list[feed_age.Sent], seconds: float = 0.0) -> feed_age.Report:
    return feed_age.report(records, FRAME, seconds)


def test_the_tool_judges_the_ages() -> None:
    good = _judge(_run([3.0] * 2_000))
    assert good.passed and "PASS: at 100.000 % of the moments" in good.text
    assert "2000 measured" in good.text and "ADC readings" in good.text
    # One in five hundred late is too many; a single one over 50 ms as well.
    assert not _judge(_run([3.0] * 1_996 + [25.0] * 4)).passed
    assert _judge(_run([3.0] * 1_999 + [25.0])).passed
    late = _judge(_run([3.0] * 1_999 + [51.0]))
    assert not late.passed and "1 frames over 50 ms or lost" in late.text


@pytest.mark.parametrize("outcome", [*feed_age.WITHOUT, None])
def test_a_moment_without_a_frame_never_improves_the_verdict(outcome: Outcome | None) -> None:
    """19 of 20 moments without a frame printed PASS, 100 % of what was left."""
    most: dict[int, Outcome | None] = {slot: outcome for slot in range(4_000) if slot % 20}
    sparse = _judge(_run([2.0] * 4_000, without=most))
    assert not sparse.passed and "at 5.0" in sparse.text
    few: dict[int, Outcome | None] = {slot: outcome for slot in (100, 1_000, 2_000)}
    passed = _judge(_run([2.0] * 4_000, without=few)).passed
    # Three in 4,000 is allowed, unless the frame was sent and never got through.
    assert passed is (outcome is not Outcome.GIVEN_UP)
    # A silence is not, however many good frames there are around it.
    quiet: dict[int, Outcome | None] = dict.fromkeys(range(100, 106), outcome)
    silent = _judge(_run([2.0] * 8_000, without=quiet))
    assert not silent.passed and "1 times the next was over 50 ms overdue" in silent.text


def test_a_silence_is_five_moments_in_a_row() -> None:
    for length, passed in ((4, True), (5, False)):
        run = _run([2.0] * 8_000, without=dict.fromkeys(range(100, 100 + length)))
        assert _judge(run).passed is passed, length
    # Four and then a late one is as long, whatever the age of that one.
    for waited_ms, passed in ((8, True), (18, False)):
        run = _run([2.0] * 8_000, without=dict.fromkeys(range(100, 104)))
        after = next(i for i, record in enumerate(run) if record.slot == 104)
        run[after] = replace(run[after], age_ns=19_000_000, wait_us=waited_ms * 1_000)
        assert _judge(run).passed is passed, waited_ms
    # One frame that came late is judged by its age.
    late = _run([2.0] * 8_000, without=dict.fromkeys(range(101, 105), Outcome.HELD_BACK))
    late[100] = replace(late[100], age_ns=44_000_000, wait_us=43_000)
    assert _judge(late).passed


def test_a_frame_that_never_got_through_counts_as_over_the_limit() -> None:
    given_up = _judge(_run([2.0] * 9_000, without={50: Outcome.GIVEN_UP}))
    assert not given_up.passed
    assert "1 handed over and never seen on the bus" in given_up.text
    assert "1 frames over 50 ms or lost" in given_up.text


def test_a_hold_is_not_held_against_it() -> None:
    held: dict[int, Outcome | None] = {500: Outcome.HELD, **dict.fromkeys(range(501, 1_500))}
    result = _judge(_run([2.0] * 2_000, without=held), 20)
    assert result.passed and "1000 moments of 10 ms were due in 20.0 s" in result.text
    assert "1 holds, in which nothing was due" in result.text


@pytest.mark.parametrize("status", ["stale", "sensor_fault"])
def test_a_frame_without_a_usable_reading_is_not_a_good_one(status: str) -> None:
    """However young. All of a run like that printed PASS."""
    whole = _judge(_run([2.0] * 1_000, status=status))
    assert not whole.passed and "at 0.000 % of the moments" in whole.text
    records = _run([2.0] * 20_000)
    for slot in range(100, 106):
        records[slot] = replace(records[slot], data=_frame(slot, status))
    part = _judge(records)
    assert not part.passed and "1 times the next was over 50 ms overdue" in part.text


@pytest.mark.parametrize("at", ["the start", "the end", "before a hold", "after a hold"])
@pytest.mark.parametrize("outcome", [Outcome.REFUSED, Outcome.LAPSED, None])
def test_a_silence_counts_wherever_it_is(at: str, outcome: Outcome | None) -> None:
    hold = (
        {} if at.startswith("the") else {5_000: Outcome.HELD, **dict.fromkeys(range(5_001, 5_100))}
    )
    first = {"the start": 0, "the end": 9_994, "before a hold": 4_994, "after a hold": 5_100}[at]
    missing: dict[int, Outcome | None] = {**hold, **dict.fromkeys(range(first, first + 6), outcome)}
    if outcome is None:
        # Only a record shows that anything was due there.
        missing[{"the start": 0, "the end": 9_999, "after a hold": 5_100}.get(at, 4_994)] = (
            Outcome.LAPSED
        )
    result = _judge(_run([2.0] * 10_000, without=missing))
    assert not result.passed and "1 times the next was over 50 ms overdue" in result.text


def test_a_run_that_ended_early_is_no_verdict() -> None:
    """Asked 12 s, and the feed ended after 3: it passed on those."""
    ended = _run([2.0] * 301, without={300: Outcome.HELD})
    for records in (ended, ended[:300]):
        assert _judge(records, 3).passed
        with pytest.raises(feed_age.MeasurementError, match=r"cover 3\.0 s of 12"):
            _judge(records, 12)
    # Held for the rest of it is no better: nothing says that it would go on.
    resumed = _run([2.0] * 1_200, without={300: Outcome.HELD, **dict.fromkeys(range(301, 1_199))})
    with pytest.raises(feed_age.MeasurementError, match=r"due for only 3\.0 s of 12"):
        _judge(resumed, 12)
    taken = _run([2.0] * 1_300, without={700: Outcome.ID_TAKEN})
    with pytest.raises(feed_age.MeasurementError, match="another node"):
        _judge(taken, 12)


def test_a_frame_left_waiting_is_followed_to_its_end() -> None:
    records = _run([2.0] * 1_000, without={500: None, 501: Outcome.HELD, 502: None})
    [held] = [i for i, record in enumerate(records) if record.outcome is Outcome.HELD]
    records[held] = replace(records[held], data=_frame(500), wait_us=10_000)
    lost = _judge(records)
    assert not lost.passed and "1 frames still waiting for the bus" in lost.text
    # It arrives during the hold, or after it.
    came = replace(records[0], slot=500, data=_frame(500), age_ns=15_000_000)
    found = [*records[: held + 1], came, *records[held + 1 :]]
    assert _judge([replace(record, seq=i) for i, record in enumerate(found)]).passed
    # At the end: one that had waited 10 ms is undecided, 60 ms is over the limit.
    for waited, passed in ((10_000, True), (60_000, False)):
        last = replace(records[0], outcome=Outcome.HELD_BACK, age_ns=-1, wait_us=waited)
        run = _run([2.0] * 2_000)
        assert _judge([*run, replace(last, slot=2_000, seq=2_000)]).passed is passed


def test_there_is_no_verdict_on_an_incomplete_run() -> None:
    whole = _run([2.0] * 1_000)
    with pytest.raises(feed_age.MeasurementError, match="1 records are missing"):
        _judge(whole[:500] + whole[501:])
    with pytest.raises(feed_age.MeasurementError, match="started again"):
        _judge(whole + whole)
    for outcome, why in ((Outcome.CLOCK_SET, "clock was set"), (Outcome.NO_STAMP, "no time")):
        with pytest.raises(feed_age.MeasurementError, match=why):
            _judge(_run([2.0] * 1_000, without={9: outcome}))
    with pytest.raises(feed_age.MeasurementError, match="armed"):
        _judge([])


def test_the_tool_never_passes_made_up_readings_off_as_real_ones() -> None:
    bench = _judge(_run([2.0] * 500, status="synthetic"))
    assert "made-up readings" in bench.text and "little evidence" in bench.text
    mixed = _run([2.0] * 2)
    mixed[1] = replace(mixed[1], data=_frame(1, "synthetic"))
    with pytest.raises(feed_age.MeasurementError, match="made-up and real"):
        _judge(mixed)


def test_frames_that_hold_no_reading_count_against_it() -> None:
    records = _run([2.0] * 1_000, status="sensor_fault")
    records[10:20] = [replace(record, age_ns=-1) for record in records[10:20]]
    result = _judge(records)
    assert not result.passed and "10 frames held no reading" in result.text
    assert not _judge(records[10:20]).passed


def test_the_tool_reads_the_programs_records() -> None:
    """The Rust side writes the file (``the_records_are_the_ones_the_tool_...``)."""
    lines = (WIRE / "feed_sent_v1.txt").read_text().splitlines()
    names = [line.split()[0].lower() for line in lines]
    assert names == [outcome.name.replace("_", "").lower() for outcome in Outcome]
    for seq, line in enumerate(lines, 7):
        raw = bytes.fromhex(line.split()[1])
        assert feed_age.Sent.unpack(feed_age.PROGRAM.record.unpack(raw)) == feed_age.Sent(
            stamp_ns=1_800_000_000_000_000_001,
            age_ns=1_234_567 if seq == 7 else -1,
            seq=seq,
            slot=123_456_789_012,
            late_us=11,
            wait_us=22,
            outcome=Outcome(seq - 7),
            data=bytes([1, 2, 3, 4, 5, 6, 7, 0]),
        )


def test_the_count_of_a_vehicles_ids_names_the_new_ones(tmp_path: Path) -> None:
    records = [TelemetryRecord.can(time.time(), i, b"1") for i in (0x1F9, 0x1F9, 0x6FE)]
    records.append(TelemetryRecord.can(time.time(), 0x004, b"1", frame_kind="error"))
    write_records_to_parquet(records, tmp_path / "2026-12-29T150000", max_rows=1000)
    counts = count_can_ids.count([tmp_path])
    text = count_can_ids.report(counts, IDS)
    assert "4 CAN rows in 1 recordings" in text
    assert re.search(r"^0x1F9 +2 in +1$", text, re.M)
    assert re.search(r"^0x6FE +1 in +1  NEW$", text, re.M)
    assert re.search(r"^0x004 +1 in +1  error frame$", text, re.M)


@pytest.mark.parametrize(
    ("link", "kind"),
    [
        ('[{"ifname": "can0", "linkinfo": {"info_kind": "can"}}]', None),
        ('[{"ifname": "can0"}]', None),
        ('[{"ifname": "vcan0", "linkinfo": {"info_kind": "vcan"}}]', "vcan"),
    ],
)
def test_the_tool_starts_a_feed_of_its_own_on_a_virtual_bus_only(
    link: str, kind: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ip = tmp_path / "ip"
    ip.write_text(f"#!/bin/sh\necho '{link}'\n")
    ip.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    assert feed_age.virtual_kind("x") == kind
    if kind is None:
        started = tmp_path / "started"
        fake = tmp_path / "canary-adc"
        fake.write_text(f"#!/bin/sh\ntouch {started}\n")
        fake.chmod(0o755)
        with (
            pytest.raises(feed_age.MeasurementError, match="not a virtual"),
            feed_age.virtual_feed(fake, "can0", FRAME),
        ):
            pass
        assert not started.exists()
