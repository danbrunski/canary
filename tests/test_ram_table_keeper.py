"""What CANary does when the ECM restarts under a RAM table change (W11.C5, W12.C4).

The ECM is the compiled receiver, so a restart really refills its tables; time, the key and
the vehicle are the test's.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.analysis import ram_tables as rt
from src.collection import private_traffic, tx_gate
from src.control import ram_table_job as rj
from src.control.audit import ControlAuditLogger
from src.control.nonvolatile_write import NonvolatileWriteSignals
from src.control.ram_table_keeper import MAX_FAILURES, QUIET_S, TICK_S, RamTableKeeper
from src.features.bus_freshness import BusFreshness
from src.telemetry import TelemetryRecord
from tests.ecu_flash_builders import signals
from tests.receiver_builders import (
    HOMES,
    LAYOUT,
    STAGE,
    Ecm,
    ReceiverBus,
    base_image,
    flashed_window,
    named,
    offset_of,
    patched,
    session,
)
from tests.waits import HANG_GUARD_SECONDS

IMAGE = patched(named(base_image()))
FLASHED = flashed_window(IMAGE)
ECM_ID, OTHER_ID = 0x23D, 0x354


def image_with(raise_by: int) -> bytes:
    """``IMAGE`` with one fuel target cell raised, at its flashed address."""
    image = bytearray(IMAGE)
    image[HOMES["fuel_targets"][0] + 5] += raise_by
    return bytes(image)


FIRST, SECOND = image_with(3), image_with(5)
LIBRARY = {"1" * 64: FIRST, "2" * 64: SECOND}
APPROVED = rt.flashed_table(FIRST, LAYOUT)


@pytest.fixture(autouse=True)
def free_ecm() -> Iterator[None]:
    def clean() -> None:
        tx_gate.reset_ecm_session_claims()
        tx_gate.set_passive(False, source="test")
        private_traffic.reset()

    clean()
    yield
    clean()


class Truck:
    """The ECM on its bus, the key, the driver, and CANary with its own clock."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        self.now = datetime(2026, 12, 29, 20, tzinfo=UTC)
        self.bus = ReceiverBus(Ecm(IMAGE))
        self.on, self.speed, self.rpm = True, 0.0, 650.0
        self.speed_age = 0.2
        self.engine_starts = self.now
        self.replaying, self.unasked = False, True
        self.events: list[tuple[str, str, str]] = []
        self.session = "a"
        self.boot_canary()

    def boot_canary(self) -> None:
        self.heard = BusFreshness(frozenset({ECM_ID, OTHER_ID}), ecm_can_id=ECM_ID)
        self.job = rj.RamTableJob(
            vehicle=lambda: dataclasses.replace(
                rj.over_can(LAYOUT, lambda: session(self.bus)), unasked=self.unasked
            ),
            image_for=LIBRARY.__getitem__,
            flashed_images=lambda: [("on the ECM", IMAGE)],
            signals=self.signals,
            audit=ControlAuditLogger(self.root / "audit.jsonl"),
            ledger=self.root / rj.RAM_TABLES_LEDGER,
            session_dir=lambda: self.root / self.session,
            publish=lambda *_: None,
        )
        self.keeper = RamTableKeeper(
            self.job,
            ecm_heard=lambda: self.heard.ecm,
            replaying=lambda: self.replaying,
            signals=self.signals,
            publish=lambda action, result, said: self.events.append(
                (action, result, said["message"])
            ),
            now=lambda: self.now,
            monotonic=lambda: self.now.timestamp(),
        )

    def signals(self) -> NonvolatileWriteSignals:
        rpm = self.rpm if self.now >= self.engine_starts else 0.0
        return dataclasses.replace(
            signals("engine_running" if rpm else "ignition_only", rpm),
            vehicle_speed_kph=self.speed,
            vehicle_speed_freshness_seconds=self.speed_age,
        )

    def frame(self, can_id: int) -> None:
        self.heard.observe(TelemetryRecord(self.now, "can", f"0x{can_id:X}", ""))

    def run(self, seconds: float) -> None:
        """Let time pass: frames every 0.1 s, and CANary's own tick."""
        for step in range(1, round(seconds * 10) + 1):
            self.now += timedelta(seconds=0.1)
            self.frame(OTHER_ID)  # another module, awake with the key off too
            if self.on:
                self.frame(ECM_ID)
            if step % round(TICK_S * 10) == 0:
                self.keeper.tick()

    def key_off(self, seconds: float) -> None:
        """Long enough for the ECM to stop. It starts again on its flashed tables, and the
        engine a second after it."""
        self.on = False
        self.run(seconds)
        self.bus.ecm.start()
        self.on, self.engine_starts = True, self.now + timedelta(seconds=1)

    def start_up_without_speed(self) -> None:
        """The engine starts before the first road speed is polled."""
        self.speed_age = 60.0
        self.run(2)
        self.speed_age = 0.2

    def lose_frames(self, seconds: float) -> None:
        """A stall long enough to overflow the socket: the ECM never stopped."""
        self.now += timedelta(seconds=seconds)

    def drive(self, seconds: float = 60.0) -> None:
        self.speed, self.rpm = 60.0, 2200.0
        self.run(seconds)
        self.speed, self.rpm = 0.0, 650.0

    def approve(self, sha256: str | None) -> dict[str, Any]:
        self.job.start_apply(sha256, self.job.preview(sha256)["target_id"])
        self.job.join(HANG_GUARD_SECONDS)
        return self.job.state()["last"]  # type: ignore[no-any-return]

    @property
    def status(self) -> str:
        return str(self.keeper.state()["status"])

    @property
    def requests(self) -> int:
        return len(self.bus.requests)

    def record(self, name: str | None = None) -> list[dict[str, Any]]:
        path = self.root / (name or self.session) / rj.RAM_TABLES_LEDGER
        return [json.loads(line) for line in path.read_text().splitlines()]

    def recorded_at(self, when: datetime) -> str | None:
        """The rule the record promises: the newest row at or before ``when``."""
        ran = [r for r in self.record() if datetime.fromisoformat(r["at"]) <= when]
        return ran[-1]["table_id"]  # type: ignore[no-any-return]


@pytest.fixture
def truck(tmp_path: Path) -> Truck:
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    return Truck(tmp_path)


@pytest.fixture
def tuned(truck: Truck, monkeypatch: pytest.MonkeyPatch) -> Truck:
    """Parked, idling, with the operator's change live and the drive begun."""
    monkeypatch.setattr(rj, "_now", lambda: truck.now.isoformat())
    truck.run(1)
    assert truck.approve("1" * 64)["outcome"] == "applied"
    truck.run(1)
    assert (truck.status, truck.events) == ("loaded", [])
    truck.drive()
    return truck


def said(truck: Truck) -> list[tuple[str, str]]:
    return [(action, result) for action, result, _ in truck.events]


def test_a_fuel_stop_reloads_the_approved_tables_and_the_record_says_what_ran(
    tuned: Truck,
) -> None:
    before = tuned.now
    tuned.key_off(300)
    assert tuned.status == "ecm_off"
    assert tuned.bus.ecm.live == FLASHED
    back = tuned.now
    tuned.speed_age = 60.0  # no road speed for the first seconds after key-on
    tuned.run(5)
    assert (tuned.status, tuned.bus.ecm.live) == ("waiting", FLASHED)
    assert "no fresh road speed" in tuned.keeper.state()["detail"]
    tuned.speed_age = 0.2
    tuned.run(1)
    assert (tuned.status, tuned.bus.ecm.live) == ("loaded", APPROVED)
    assert said(tuned) == [("ram_tables.restarted", "flashed"), ("ram_tables.reload", "applied")]
    tuned.drive()
    assert len(tuned.events) == 2
    # The record: tuned until the ECM stopped, flashed from then, tuned from the reload.
    first, flashed = rt.table_id(APPROVED), rt.table_id(FLASHED)
    assert tuned.recorded_at(before - timedelta(seconds=0.05)) == first  # its last frame
    assert tuned.recorded_at(before + timedelta(seconds=1)) == flashed
    assert tuned.recorded_at(back + timedelta(seconds=4)) == flashed
    assert tuned.recorded_at(tuned.now) == first


def test_a_short_key_off_is_not_a_restart(tuned: Truck) -> None:
    """The ECM runs on for 3.7 s after key-off, sending as before (bench, W12.D3)."""
    sent = tuned.requests
    tuned.run(30)
    assert (tuned.requests, tuned.events, tuned.status) == (sent, [], "loaded")


def test_the_shortest_stop_counts_though_no_tick_saw_it(tuned: Truck) -> None:
    tuned.key_off(0.3)
    tuned.run(3)
    assert (tuned.status, tuned.bus.ecm.live) == ("loaded", APPROVED)
    assert ("ram_tables.restarted", "flashed") in said(tuned)


def test_a_daemon_that_fell_behind_is_not_a_restart(tuned: Truck) -> None:
    """The frames are stamped as they arrive, so late reading leaves no gap in them."""
    sent = tuned.requests
    tuned.now += timedelta(seconds=QUIET_S + 1)
    tuned.keeper.tick()
    assert not tuned.keeper.ecm_talking
    tuned.heard.ecm = dataclasses.replace(tuned.heard.ecm, last_at=tuned.now)
    tuned.run(5)
    assert (tuned.requests, tuned.events, tuned.status) == (sent, [], "loaded")


def test_once_the_vehicle_moves_nothing_is_sent_until_the_next_restart(tuned: Truck) -> None:
    tuned.key_off(10)
    tuned.speed_age = 60.0
    tuned.run(3)
    tuned.speed_age = 0.2
    tuned.drive(2)
    tuned.run(60)  # standing at a light
    assert (tuned.status, tuned.bus.ecm.live) == ("not_reloaded", FLASHED)
    assert said(tuned)[-1] == ("ram_tables.reload", "not_reloaded")
    assert "moved" in tuned.events[-1][2]
    assert len(tuned.events) == 2  # said once
    assert not any(request[:2] == bytes([0xBA, STAGE]) for request in tuned.bus.requests[-20:])
    tuned.key_off(10)
    tuned.run(3)
    assert tuned.status == "loaded"


def test_the_last_thing_said_stays_readable_with_its_age(tuned: Truck) -> None:
    """For a page that was closed when it was said (``/status.ram_tables``)."""
    assert tuned.keeper.news()["news"] is None
    tuned.key_off(10)
    tuned.run(3)
    told = tuned.keeper.news()
    assert (told["status"], told["news"]["result"]) == ("loaded", "applied")
    assert told["news"]["message"] == "Your RAM tables are loaded again."
    age = told["news"]["age_seconds"]
    tuned.run(7)
    assert tuned.keeper.news()["news"]["age_seconds"] == pytest.approx(age + 7, abs=0.6)


def test_lost_frames_are_not_a_restart(tuned: Truck) -> None:
    """An 8 s freeze loses seconds of frames (seen on the bench Pi, 2026-12-29). The ECM is
    asked, still runs the change, and is sent nothing."""
    tuned.lose_frames(8)
    tuned.run(5)
    assert (tuned.status, tuned.events, tuned.bus.ecm.live) == ("loaded", [], APPROVED)
    assert not any(request[:2] == bytes([0xBA, STAGE]) for request in tuned.bus.requests[-9:])
    assert tuned.recorded_at(tuned.now) == rt.table_id(APPROVED)


def test_lost_frames_at_a_light_do_not_make_it_parked(tuned: Truck) -> None:
    tuned.key_off(10)
    tuned.speed_age = 60.0
    tuned.run(3)
    tuned.speed_age = 0.2
    tuned.drive(20)
    assert tuned.status == "not_reloaded"
    tuned.lose_frames(8)
    tuned.run(30)
    assert (tuned.status, tuned.bus.ecm.live) == ("not_reloaded", FLASHED)


def test_it_does_not_wait_for_the_engine(tuned: Truck) -> None:
    tuned.key_off(10)
    tuned.run(0.5)
    assert tuned.signals().vehicle_state.state == "ignition_only"
    assert tuned.status == "loaded"


def test_a_raised_idle_after_the_start_is_waited_out(tuned: Truck) -> None:
    tuned.key_off(10)
    tuned.start_up_without_speed()
    tuned.rpm = 1600.0
    tuned.run(2)
    assert (tuned.status, tuned.bus.ecm.live) == ("waiting", FLASHED)
    sent = tuned.requests
    tuned.run(5)
    assert tuned.requests == sent  # waiting is not asking: polling goes on
    tuned.rpm = 700.0
    tuned.run(1)
    assert tuned.status == "loaded"


@pytest.mark.parametrize(("rpm", "status"), [(650.0, "not_reloaded"), (0.0, "loaded")])
def test_canary_starting_after_the_ecm_sends_only_with_the_engine_off(
    tuned: Truck, rpm: float, status: str
) -> None:
    """With the engine already running, nothing shows the vehicle has not been moved."""
    tuned.bus.ecm.start()
    tuned.boot_canary()
    tuned.rpm = rpm
    tuned.run(5)
    assert tuned.status == status
    assert (tuned.bus.ecm.live == APPROVED) == (status == "loaded")
    assert tuned.events[-1][1] == {"loaded": "applied"}.get(status, status)


def test_canary_starting_before_the_ecm_saw_it_start(tuned: Truck) -> None:
    tuned.on = False
    tuned.bus.ecm.start()
    tuned.boot_canary()
    tuned.run(20)
    assert tuned.status == "ecm_off"
    tuned.key_off(1)
    tuned.run(3)
    assert (tuned.status, tuned.bus.ecm.live) == ("loaded", APPROVED)


def test_canary_restarting_alone_finds_the_change_still_there(tuned: Truck) -> None:
    tuned.boot_canary()
    tuned.run(5)
    assert (tuned.status, tuned.events, tuned.bus.ecm.live) == ("loaded", [], APPROVED)


@pytest.mark.parametrize("how", ["went back", "said stop", "said stop, CANary restarted"])
def test_it_ends_when_the_operator_ends_it(tuned: Truck, how: str) -> None:
    if how == "went back":
        assert tuned.approve(None)["outcome"] == "applied"
    else:
        tuned.job.stop_reloading()
        assert tuned.bus.ecm.live == APPROVED  # what runs now is left alone
    if how.endswith("restarted"):
        tuned.boot_canary()
        tuned.run(1)
    tuned.key_off(10)
    tuned.run(10)
    assert (tuned.status, tuned.bus.ecm.live) == ("nothing_approved", FLASHED)
    assert tuned.events == []
    seen = tuned.job.state()["tables"]
    assert seen["runs_flashed_table"]  # it still looked, so the record is right


@pytest.mark.parametrize("restarted", [False, True])
def test_a_newer_change_that_did_not_land_leaves_nothing_approved(
    tuned: Truck, restarted: bool
) -> None:
    """Which of the two they would want back is theirs to say."""

    tuned.bus.on_request = lambda request: request[:2] != bytes([0xBA, STAGE])
    assert tuned.approve("2" * 64)["outcome"] == "failed"
    tuned.bus.on_request = lambda _request: True
    if restarted:
        tuned.boot_canary()
    tuned.key_off(10)
    tuned.run(5)
    assert (tuned.status, tuned.bus.ecm.live) == ("nothing_approved", FLASHED)


def test_a_change_the_ecm_holds_too_wide_leaves_what_runs_known(tuned: Truck) -> None:
    """The ROM's own limits are narrower than CANary's: refused, with nothing put in doubt."""
    answer = tuned.bus._answer

    def narrow(request: bytes) -> bytes:
        refused = request[:2] == bytes([0xBA, STAGE])
        return bytes([0x7F, 0xBA, 0x31]) if refused else answer(request)

    tuned.bus._answer = narrow  # type: ignore[method-assign]
    last = tuned.approve("2" * 64)
    assert (last["outcome"], last["operation"]) == ("refused", "apply")
    assert "limits of its own" in last["detail"]
    seen = tuned.job.state()["tables"]
    assert seen["live_id"] == rt.table_id(APPROVED)
    assert tuned.recorded_at(tuned.now) == rt.table_id(APPROVED)
    # What was approved before still is, and says why it can't come back either.
    tuned.key_off(10)
    tuned.run(5)
    assert tuned.status == "not_reloaded"
    assert "limits of its own" in tuned.keeper.state()["detail"]


def test_the_newest_approval_is_the_one_sent(tuned: Truck) -> None:
    assert tuned.approve("2" * 64)["outcome"] == "applied"
    tuned.key_off(10)
    tuned.run(3)
    assert tuned.bus.ecm.live == rt.flashed_table(SECOND, LAYOUT)


def test_it_never_goes_onto_other_flashed_tables(tuned: Truck) -> None:
    """A flash in between makes the approved change a change to something else."""
    tuned.bus = ReceiverBus(Ecm(SECOND))
    tuned.key_off(10)
    tuned.run(5)
    assert (tuned.status, tuned.bus.ecm.live) == (
        "not_reloaded",
        rt.flashed_table(SECOND, LAYOUT),
    )
    assert "was approved on" in tuned.events[-1][2]


def test_a_temporary_tune_that_was_flashed_is_not_one_any_more(tuned: Truck) -> None:
    kept = LIBRARY["1" * 64]
    tuned.bus = ReceiverBus(Ecm(kept))
    tuned.key_off(10)
    tuned.run(5)
    assert (tuned.status, tuned.events) == ("nothing_approved", [])
    assert tuned.bus.ecm.live == rt.flashed_table(kept, LAYOUT)
    tuned.boot_canary()  # and CANary restarting does not bring it back
    assert tuned.job.approved is None


def test_the_operator_acting_first_is_left_to_it(tuned: Truck) -> None:
    tuned.key_off(10)
    tuned.start_up_without_speed()
    tuned.rpm = 1600.0
    tuned.run(3)
    assert tuned.status == "waiting"
    tuned.rpm = 650.0
    assert tuned.approve("2" * 64)["outcome"] == "applied"
    sent = tuned.requests
    tuned.run(5)
    assert (tuned.requests, tuned.status) == (sent, "loaded")
    assert said(tuned) == [("ram_tables.restarted", "flashed")]


def test_passive_mode_is_waited_out_and_nothing_is_sent_in_it(tuned: Truck) -> None:
    tuned.key_off(10)
    tx_gate.set_passive(True, source="test")
    sent = tuned.requests
    tuned.run(120)
    assert (tuned.requests, tuned.status) == (sent, "waiting")
    # Not known is on record, so the drive is not credited to the change meanwhile.
    assert tuned.recorded_at(tuned.now) is None
    tx_gate.set_passive(False, source="test")
    tuned.run(40)
    assert tuned.status == "loaded"


def test_an_ecm_that_never_answers_is_given_up_on_and_said(tuned: Truck) -> None:
    tuned.key_off(10)
    tuned.bus.on_request = lambda _request: False
    tuned.run(60)
    assert tuned.status == "read_again"
    assert said(tuned) == [("ram_tables.reload", "not_reloaded")]
    sent = tuned.requests
    tuned.run(60)
    assert tuned.requests == sent, f"still asking after {MAX_FAILURES} tries"


@pytest.mark.parametrize("restarted", [False, True])
def test_a_reload_that_breaks_off_is_not_tried_again(tuned: Truck, restarted: bool) -> None:
    tuned.key_off(10)
    tuned.bus.on_request = lambda request: request[:2] != bytes([0xBA, STAGE])
    tuned.run(20)
    assert (tuned.status, tuned.bus.ecm.live) == ("not_reloaded", FLASHED)
    assert said(tuned) == [
        ("ram_tables.restarted", "flashed"),
        ("ram_tables.reload", "not_reloaded"),
    ]
    assert "a staged cell" in tuned.keeper.state()["detail"]
    assert tuned.recorded_at(tuned.now) == rt.table_id(FLASHED)
    sent = tuned.requests
    tuned.run(20)
    assert tuned.requests == sent
    # The approval stands: it was the line that failed, not the operator's decision.
    tuned.bus.on_request = lambda _request: True
    if restarted:
        tuned.boot_canary()
        tuned.run(1)
    tuned.key_off(10)
    tuned.run(5)
    assert tuned.status == "loaded"


def test_it_leaves_alone_a_table_it_does_not_know(tuned: Truck) -> None:
    """Something else changed the ECM's tables while CANary was not running."""
    tuned.bus.ecm.start()
    at = offset_of("fuel_targets") + 9
    assert isinstance(tuned.bus.ecm.change({at: FLASHED[at] + 2}), bytes)
    theirs = tuned.bus.ecm.live
    tuned.boot_canary()
    tuned.rpm = 0.0
    tuned.run(5)
    assert (tuned.status, tuned.bus.ecm.live) == ("not_reloaded", theirs)


def test_an_ecm_reached_over_the_kline_is_never_asked_unprompted(tuned: Truck) -> None:
    tuned.unasked = False
    sent = tuned.requests
    tuned.key_off(10)
    tuned.run(10)
    assert (tuned.requests, tuned.status) == (sent, "read_again")
    assert tuned.job.state()["tables"] is None
    assert said(tuned) == [("ram_tables.reload", "not_reloaded")]


def test_a_replay_is_not_the_ecm(tuned: Truck) -> None:
    sent = tuned.requests
    tuned.replaying = True
    tuned.on = False
    tuned.run(5)
    tuned.on = True
    tuned.run(5)
    assert (tuned.requests, tuned.events) == (sent, [])


def test_every_session_begins_with_the_table_that_was_running(tuned: Truck) -> None:
    tuned.session = "b"
    tuned.run(5)
    (row,) = tuned.record("b")
    assert (row["event"], row["table_id"], row["by"]) == (
        "running",
        rt.table_id(APPROVED),
        "canary",
    )
    assert row["image_sha256"] == "1" * 64


def test_a_record_from_before_this_existed_still_reads(tuned: Truck) -> None:
    ledger = tuned.root / rj.RAM_TABLES_LEDGER
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    old = [
        {k: v for k, v in row.items() if k not in ("by", "noted_at")}
        for row in rows
        if row["event"] in ("read", "applied")
    ]
    ledger.write_text("".join(json.dumps(row) + "\n" for row in old))
    found = rj.approved_tables(ledger)
    assert found is not None
    assert (found.table, found.image_sha256) == (APPROVED, "1" * 64)


def test_only_the_ecms_own_silence_is_a_stop() -> None:
    heard = BusFreshness(frozenset({ECM_ID, OTHER_ID}), ecm_can_id=ECM_ID)
    start = datetime(2026, 12, 29, tzinfo=UTC)
    stops = []
    for at, can_id in [
        (0.0, ECM_ID), (0.01, ECM_ID), (0.05, OTHER_ID), (0.2, ECM_ID),  # 0.19 s: still going
        (1.0, OTHER_ID), (2.0, OTHER_ID), (2.0, ECM_ID), (2.01, ECM_ID),
    ]:  # fmt: skip
        stamp = start + timedelta(seconds=at)
        heard.observe(TelemetryRecord(stamp, "can", f"0x{can_id:X}", ""))
        stops.append(heard.ecm.stops)
    assert stops == [0, 0, 0, 0, 0, 0, 1, 1]
    assert heard.ecm.stopped_at == start + timedelta(seconds=0.2)
    assert heard.cleared().ecm_can_id == ECM_ID
    assert heard.cleared().ecm.last_at is None
