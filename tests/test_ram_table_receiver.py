"""CANary's link to its own ROM, against the compiled receiver (W12.C).

The bus is simulated down to the ISO-TP frames; the code answering is the one in the ECM.
"""

from __future__ import annotations

import dataclasses
import json
import struct
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import can
import pytest

from src.analysis import ram_tables as rt
from src.analysis.ecm_receiver import (
    CONFIG_SIZE,
    MAX_TABLES,
    receiver_config,
    receiver_layout,
    same_layout,
    table_sum,
)
from src.analysis.rom_editor import (
    SIM_OTHER_PROGRAM,
    SimRequest,
    export_edits,
    preview_edits,
    simulate_edits,
)
from src.analysis.sim_contract import SimulationRefusalError
from src.collection import private_traffic, tx_gate
from src.collection.can_obd_client import CanObdClient
from src.control import ram_table_job as rj
from src.control import ram_table_receiver as rr
from src.control.audit import ControlAuditLogger
from src.control.nonvolatile_write import NonvolatileWriteSignals
from src.control.ram_table_writer import TableChangeOutcome, TableLinkError
from src.paths import DATA_DIR
from tests.ecu_flash_builders import signals
from tests.receiver_builders import (
    CANARY_MAP,
    CONFIG,
    LAYOUT,
    LIMITS,
    REQUEST_ID,
    STAGE,
    USE,
    Ecm,
    R,
    ReceiverBus,
    base_image,
    checksum,
    flashed_window,
    lean_inputs,
    named,
    offset_of,
    patched,
    recipe,
    session,
)
from tests.waits import HANG_GUARD_SECONDS

FUEL, K = offset_of("fuel_targets"), offset_of("k_constant")
TRIM_A, COMP = offset_of("timing_trim_a"), offset_of("fuel_compensation")
TRUCK = DATA_DIR / "nissan-xterra-2008"


IMAGE = patched(named(base_image()))
FLASHED = flashed_window(IMAGE)
LEAN_INPUTS = lean_inputs(IMAGE)


def edited(table: bytes, cells: dict[int, int]) -> bytes:
    out = bytearray(table)
    for offset, raw in cells.items():
        out[offset] = raw
    return bytes(out)


#: What the ROM of 2026-12-29 was built with: CANary's own numbers in the ECM too.
_ENDS = set(rt.CellLimits.model_fields)
FIRST_ROM_LIMITS = LIMITS.model_copy(
    update={
        "tables": [
            t.model_copy(update={"ecm": rt.CellLimits(**t.model_dump(include=_ENDS))})
            for t in LIMITS.tables
        ]
    }
)
#: CANary's own fuel target step loosened, as it may be without a flash.
LOOSENED = receiver_layout(
    R,
    LIMITS.model_copy(
        update={
            "tables": [
                t.model_copy(update={"max_increase": 40}) if t.table == "fuel_targets" else t
                for t in LIMITS.tables
            ]
        }
    ),
    CANARY_MAP,
)

#: Every table at once: a fuel cell, all of trim A, a few of Fuel Comp, and K.
FIRST = edited(
    FLASHED,
    {FUEL + 5: FLASHED[FUEL + 5] + 3}
    | {TRIM_A + k: FLASHED[TRIM_A + k] - 1 for k in range(256)}
    | {COMP + k: FLASHED[COMP + k] + 1 for k in range(0, 256, 50)}
    | dict(zip((K, K + 1), (28_900).to_bytes(2, "big"), strict=True)),
)


@pytest.fixture(autouse=True)
def free_ecm() -> Iterator[None]:
    def clean() -> None:
        tx_gate.reset_ecm_session_claims()
        tx_gate.set_passive(False, source="test")
        private_traffic.reset()

    clean()
    yield
    clean()


@pytest.fixture
def bus() -> ReceiverBus:
    return ReceiverBus(Ecm(IMAGE))


@pytest.fixture
def audit(tmp_path: Path) -> ControlAuditLogger:
    return ControlAuditLogger(tmp_path / "audit.jsonl")


def idling(**changes: Any) -> NonvolatileWriteSignals:
    return dataclasses.replace(signals("engine_running", 650.0), **changes)


def plan(target: bytes, live: bytes = FLASHED) -> rt.TableChangePlan:
    return rt.plan_table_change(
        layout=LAYOUT, flashed=FLASHED, live=live, target=target, lean_inputs=LEAN_INPUTS
    )


def send(
    bus: ReceiverBus,
    audit: ControlAuditLogger,
    made: rt.TableChangePlan,
    read_signals: Callable[[], NonvolatileWriteSignals] = idling,
) -> TableChangeOutcome:
    with session(bus) as link:
        return rr.change_tables(made, link, read_signals=read_signals, audit=audit)


def results(audit: ControlAuditLogger) -> list[str]:
    return [json.loads(line)["result"] for line in audit.path.read_text().splitlines()]


# --- the layout ------------------------------------------------------------------------


def test_the_layout_is_what_the_ecm_starts_with(bus: ReceiverBus) -> None:
    assert bus.ecm.live == FLASHED == rt.flashed_table(IMAGE, LAYOUT)
    assert (LAYOUT.address, LAYOUT.size) == (R.live, R.size)
    with session(bus) as link:
        link.require_receiver()
        assert (link.read_live(), link.read_flashed()) == (FLASHED, FLASHED)
        assert link.status().live_sum == table_sum(FLASHED)


def test_the_sum_is_the_receivers() -> None:
    assert table_sum(FIRST).to_bytes(4, "big") == checksum(FIRST)


def test_a_request_never_spans_two_tables() -> None:
    """Fuel targets end where K starts, and the trims touch. The ECM refuses the join."""
    last_fuel, last_a, first_b = FUEL + 63, TRIM_A + 255, TRIM_A + 256
    cells = {at: FLASHED[at] - 1 for at in (last_fuel, last_a, first_b)}
    writes = plan(edited(FLASHED, cells | {K + 1: FLASHED[K + 1] + 1})).writes
    assert [w.address - R.live for w in writes] == [last_fuel, K, last_a, first_b]


# --- a change --------------------------------------------------------------------------


def test_a_change_to_every_table_lands_whole(bus: ReceiverBus, audit: ControlAuditLogger) -> None:
    outcome = send(bus, audit, plan(FIRST))
    assert (outcome.outcome, outcome.table_id) == ("applied", rt.table_id(FIRST)), outcome.detail
    assert bus.ecm.live == FIRST
    assert results(audit) == ["applied"]


def test_the_default_session_is_handed_back(bus: ReceiverBus, audit: ControlAuditLogger) -> None:
    """In session FB this ECM answers no Mode 01, so CANary's polling would stay silent."""
    send(bus, audit, plan(FIRST))
    assert bus.requests[-1] == b"\x10\x81"
    assert bus.closed
    assert tx_gate.ecm_session_owner() == "can_diagnostics"


def test_a_slow_ecm_gets_the_frames_it_asked_for(
    bus: ReceiverBus, audit: ControlAuditLogger
) -> None:
    bus.flow = bytes([0x30, 3, 0xF1])  # three frames at a time, 100 us apart
    assert send(bus, audit, plan(FIRST)).outcome == "applied"
    assert bus.ecm.live == FIRST


def test_nothing_is_live_before_the_last_request(
    bus: ReceiverBus, audit: ControlAuditLogger
) -> None:
    seen: list[bytes] = []

    def watch(request: bytes) -> bool:
        if request[:1] == b"\xba":
            seen.append(bus.ecm.live)
        return True

    bus.on_request = watch
    send(bus, audit, plan(FIRST))
    assert set(seen) == {FLASHED}


# --- what stops one --------------------------------------------------------------------


def test_the_cable_pulled_halfway_changes_nothing(
    bus: ReceiverBus, audit: ControlAuditLogger
) -> None:
    staged = 0

    def pulled(request: bytes) -> bool:
        nonlocal staged
        staged += request[:2] == bytes([0xBA, STAGE])
        return staged < 3

    bus.on_request = pulled
    with pytest.raises(TableLinkError, match="the ECM is silent"):
        send(bus, audit, plan(FIRST))
    assert bus.ecm.live == FLASHED
    assert results(audit) == ["refused"]
    assert tx_gate.ecm_session_owner() == "can_diagnostics"


def test_a_lost_reply_is_asked_for_again(bus: ReceiverBus, audit: ControlAuditLogger) -> None:
    lost: set[bytes] = set()

    def lose_each_once(request: bytes) -> bool | None:
        if request[:2] == bytes([0xBA, USE]) or request in lost or len(lost) > 6:
            return True
        lost.add(request)
        return None

    bus.on_request = lose_each_once
    assert send(bus, audit, plan(FIRST)).outcome == "applied"
    assert len(lost) > 6


def test_a_lost_reply_to_the_change_itself_is_settled_by_reading(
    bus: ReceiverBus, audit: ControlAuditLogger
) -> None:
    """It is not sent again: the vehicle was seen parked for that request alone."""
    bus.on_request = lambda request: None if request[:2] == bytes([0xBA, USE]) else True
    assert send(bus, audit, plan(FIRST)).outcome == "applied"
    assert bus.ecm.live == FIRST
    assert sum(request[:2] == bytes([0xBA, USE]) for request in bus.requests) == 1


def test_the_change_never_arriving_leaves_the_old_tables(
    bus: ReceiverBus, audit: ControlAuditLogger
) -> None:
    bus.on_request = lambda request: request[:2] != bytes([0xBA, USE])
    outcome = send(bus, audit, plan(FIRST))
    assert (outcome.outcome, outcome.table_id) == ("restored", rt.table_id(FLASHED))
    assert "the change was not made" in outcome.detail


def test_silence_after_the_change_is_unknown_not_a_guess(
    bus: ReceiverBus, audit: ControlAuditLogger
) -> None:
    alive = True

    def dies(request: bytes) -> bool | None:
        nonlocal alive
        if request[:2] == bytes([0xBA, USE]):
            alive = False
            return None
        return alive

    bus.on_request = dies
    outcome = send(bus, audit, plan(FIRST))
    assert (outcome.outcome, outcome.table_id) == ("unknown", None)
    assert "Do not drive" in outcome.detail


@pytest.mark.parametrize(("rpm", "km_h"), [(1500, 0), (650, 4)])
def test_the_ecm_refuses_a_vehicle_canary_thinks_is_parked(
    bus: ReceiverBus, audit: ControlAuditLogger, rpm: float, km_h: int
) -> None:
    bus.ecm.set(rpm=rpm, km_h=km_h)
    outcome = send(bus, audit, plan(FIRST))
    assert outcome.outcome == "restored"
    assert "does not consider the vehicle parked" in outcome.detail
    assert bus.ecm.live == FLASHED


def test_driving_off_during_a_change_stops_it(bus: ReceiverBus, audit: ControlAuditLogger) -> None:
    readings = iter([idling()] * 4)
    moving = idling(vehicle_speed_kph=6.0)
    with pytest.raises(rt.RamTableRefusalError, match="moving"):
        send(bus, audit, plan(FIRST), lambda: next(readings, moving))
    assert not any(request[:2] == bytes([0xBA, USE]) for request in bus.requests)
    assert bus.ecm.live == FLASHED


def test_tables_that_moved_since_they_were_read_are_refused(
    bus: ReceiverBus, audit: ControlAuditLogger
) -> None:
    send(bus, audit, plan(FIRST))
    bus.ecm.start()  # the ECM restarted
    second = edited(FIRST, {FUEL: FIRST[FUEL] + 1})
    with pytest.raises(rt.RamTableRefusalError, match="table_moved"):
        send(bus, audit, plan(second, live=FIRST))
    assert bus.ecm.live == FLASHED


def test_a_stricter_ecm_wins_and_names_the_cell(
    bus: ReceiverBus, audit: ControlAuditLogger
) -> None:
    """The ROM proven on 2026-12-29 holds CANary's own limits of that day. It is still this
    receiver, and what it will not take is a refusal, not an ECM in an unknown state."""
    bus.ecm = Ecm(patched(named(base_image()), limits=FIRST_ROM_LIMITS))
    assert receiver_config(R, FIRST_ROM_LIMITS, CANARY_MAP) != CONFIG
    with session(bus) as link:
        link.require_receiver()
    target = edited(FLASHED, {FUEL + 9: FLASHED[FUEL + 9] + 30})
    made = rt.plan_table_change(
        layout=LOOSENED, flashed=FLASHED, live=FLASHED, target=target, lean_inputs=LEAN_INPUTS
    )
    with pytest.raises(rt.RamTableRefusalError, match=r"fuel_targets row 1, column 1") as caught:
        send(bus, audit, made)
    assert caught.value.reason == rr.PAST_ECM_LIMITS
    assert bus.ecm.live == FLASHED
    assert results(audit) == ["refused"]


def test_the_new_rom_takes_what_the_first_one_refuses(
    bus: ReceiverBus, audit: ControlAuditLogger
) -> None:
    target = edited(FLASHED, {FUEL + 9: FLASHED[FUEL + 9] + 30})
    made = rt.plan_table_change(
        layout=LOOSENED, flashed=FLASHED, live=FLASHED, target=target, lean_inputs=LEAN_INPUTS
    )
    assert send(bus, audit, made).outcome == "applied"


# --- the wrong ECM ---------------------------------------------------------------------


def test_a_program_without_the_receiver_is_named(bus: ReceiverBus) -> None:
    bus.ecm.has_receiver = False
    with session(bus) as link, pytest.raises(rt.RamTableRefusalError, match="no_receiver"):
        link.require_receiver()


def test_a_rom_that_keeps_a_table_elsewhere_is_refused(bus: ReceiverBus) -> None:
    moved = bytearray(CONFIG)
    first_table = CONFIG_SIZE - MAX_TABLES * 24
    offset = struct.unpack_from(">H", moved, first_table + 4)[0]
    struct.pack_into(">H", moved, first_table + 4, offset + 2)
    with (
        session(bus, bytes(moved)) as link,
        pytest.raises(rt.RamTableRefusalError, match="other_receiver"),
    ):
        link.require_receiver()


def test_limits_may_differ_from_the_ecms_and_nothing_else_may() -> None:
    first_table = CONFIG_SIZE - MAX_TABLES * 24
    for at in range(len(CONFIG)):
        other = edited(CONFIG, {at: CONFIG[at] ^ 1})
        in_limits = at >= first_table and (at - first_table) % 24 >= 12
        assert same_layout(other, CONFIG) == in_limits, hex(at)


# --- sharing the ECM -------------------------------------------------------------------


@pytest.mark.parametrize(("hold", "why"), [("passive", "passive mode"), ("rom_backup", "in use")])
def test_nothing_is_sent_while_the_ecm_is_spoken_for(bus: ReceiverBus, hold: str, why: str) -> None:
    if hold == "passive":
        tx_gate.set_passive(True, source="test")
    else:
        tx_gate.claim_ecm_session("rom_backup")
    with pytest.raises(rt.RamTableRefusalError, match=why), session(bus):
        pytest.fail("the conversation started")
    assert bus.requests == []
    assert not tx_gate.claim_held("ram_tables")


def test_a_read_waits_behind_another_short_turn(bus: ReceiverBus) -> None:
    """R31.2: a verify or a format read is over in a moment, so it is no refusal."""
    verify = tx_gate.take_turn("memory_verify", why="t", expected_seconds=1, ttl_seconds=30)
    ending = threading.Timer(0.1, verify.release)
    ending.start()
    with session(bus) as link:
        assert verify.problem() is not None  # it had ended
        link.status()
    ending.join()


class SharedEcm:
    """The job on an ECM that others take turns on. The road speed is polled, so it is new
    while questions go out and 5 s old once another turn has held them back."""

    def __init__(self, bus: ReceiverBus, tmp_path: Path) -> None:
        self.bus = bus
        self.wanted = rom_with({FUEL + 5: FLASHED[FUEL + 5] + 3})
        self.speed_age = 0.1
        #: Runs when the change has been checked and is about to ask for its turn.
        self.before_its_turn: Callable[[], Any] = lambda: None
        self.job = rj.RamTableJob(
            vehicle=lambda: rj.over_can(LAYOUT, self.session),
            image_for=lambda _sha: self.wanted,
            flashed_images=lambda: [("on the ECM", IMAGE)],
            signals=self.signals,
            audit=ControlAuditLogger(tmp_path / "audit.jsonl"),
            ledger=tmp_path / rj.RAM_TABLES_LEDGER,
            session_dir=lambda: None,
            publish=lambda *_: None,
        )
        self.job.start_read()
        self.job.join(HANG_GUARD_SECONDS)
        self.asked = len(bus.requests)

    def session(self, wait_seconds: float) -> Any:
        self.before_its_turn()
        return rr.receiver_session(
            open_bus=lambda: self.bus,  # type: ignore[arg-type, return-value]
            spec=R,
            layout=LAYOUT,
            config=CONFIG,
            recipe=recipe(),
            wait_seconds=wait_seconds,
        )

    def signals(self) -> NonvolatileWriteSignals:
        if tx_gate.quiet_reason() is None:
            self.speed_age = 0.1
        elif not tx_gate.claim_held("ram_tables"):
            self.speed_age = 5.0
        return idling(vehicle_speed_freshness_seconds=self.speed_age)

    def change(self) -> dict[str, Any]:
        self.job.start_apply("1" * 64, self.job.preview("1" * 64)["target_id"])
        self.job.join(HANG_GUARD_SECONDS)
        return self.job.state()


def _another_turn(holder: Any) -> tx_gate.Turn:
    return tx_gate.take_turn(holder, why="t", expected_seconds=5, ttl_seconds=60)


def test_a_change_outlasts_another_turn_and_its_old_road_speed(
    bus: ReceiverBus, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change behind a 2.6 s channel check was refused for its road speed (2026-12-31): it
    stood in line for it, which keeps polling stopped. Here the other turn also outlasts the
    whole wait for a road speed."""
    ecm = SharedEcm(bus, tmp_path)
    monkeypatch.setattr(rj, "SPEED_WAIT_S", 0.1)
    verify = _another_turn("memory_verify")
    ending = threading.Timer(0.4, verify.release)
    ending.start()
    assert ecm.change()["last"]["outcome"] == "applied"
    assert bus.ecm.live == rt.flashed_table(ecm.wanted, LAYOUT)
    ending.join()


def test_a_change_that_finds_the_ecm_just_taken_names_who_has_it(
    bus: ReceiverBus, tmp_path: Path
) -> None:
    """It may not stand in line for long, and must not blame the road speed for it."""
    ecm = SharedEcm(bus, tmp_path)
    taken: list[tx_gate.Turn] = []

    def take_it() -> None:
        taken.append(_another_turn("memory_verify"))
        ending.start()  # far later than the change may wait

    ending = threading.Timer(3.0, lambda: taken[0].release())
    ecm.before_its_turn = take_it
    state = ecm.change()
    ending.cancel()
    last = state["last"]
    assert (last["outcome"], last["reason"]) == ("refused", "line_unavailable"), last
    assert "held by memory_verify" in last["detail"]
    assert state["tables"] is not None and len(bus.requests) == ecm.asked
    taken[0].release()
    ecm.before_its_turn = lambda: None
    assert ecm.change()["last"]["outcome"] == "applied"


def test_a_change_during_a_backup_is_refused_by_name(
    bus: ReceiverBus, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ecm = SharedEcm(bus, tmp_path)
    monkeypatch.setattr(rj, "SPEED_WAIT_S", 0.1)
    with (
        _another_turn("rom_backup"),
        pytest.raises(rt.RamTableRefusalError, match="held by rom_backup"),
    ):
        ecm.change()
    assert len(bus.requests) == ecm.asked


def test_canarys_polling_waits_and_a_scan_tool_ends_it(bus: ReceiverBus) -> None:
    with session(bus) as link:
        assert tx_gate.is_passive()  # the poll loop's frames are held back
        link.status()
        tx_gate.claim_ecm_session("foreign")
        with pytest.raises(TableLinkError, match="went to foreign"):
            link.status()
        tx_gate.release_ecm_session("foreign")


def test_a_bus_that_will_not_open_is_a_refusal_and_lets_go() -> None:
    def broken() -> can.BusABC:
        raise OSError("no such device: can0")

    opened = rr.receiver_session(
        open_bus=broken, spec=R, layout=LAYOUT, config=CONFIG, recipe=recipe()
    )
    with pytest.raises(rt.RamTableRefusalError, match="no such device"), opened:
        pytest.fail("the conversation started")
    assert tx_gate.ecm_session_owner() == "can_diagnostics"


def test_a_first_frame_nobody_answers_is_silence_not_a_hang(bus: ReceiverBus) -> None:
    bus.send = lambda message: None  # type: ignore[method-assign]
    client = CanObdClient(bus, request_id=REQUEST_ID, timeout_seconds=0.02)  # type: ignore[arg-type]
    assert client.query_body_or_nrc(service=0xBA, body=bytes(20)) == (None, None)


# --- the tuning loop -------------------------------------------------------------------


def rom_with(cells: dict[int, int], base: bytes = IMAGE) -> bytes:
    """What the ROM Editor exports for ``cells`` of the live tables: the next tune."""
    winner = edited(rt.flashed_table(base, LAYOUT), cells)
    edits = rt.flash_edits(layout=LAYOUT, flashed=rt.flashed_table(base, LAYOUT), winner=winner)
    made = export_edits(base, {"status": "no_match"}, "next", edits, TRUCK)
    assert rt.flashed_table(made.image, LAYOUT) == winner
    return made.image


def test_send_drive_send_again_go_back_and_flash_the_winner(
    bus: ReceiverBus, tmp_path: Path
) -> None:
    fuel = rom_with({FUEL + 5: FLASHED[FUEL + 5] + 3})
    winner = rom_with({TRIM_A + 9: FLASHED[TRIM_A + 9] - 2}, fuel)
    library = {"1" * 64: fuel, "2" * 64: winner}
    job = rj.RamTableJob(
        vehicle=lambda: rj.over_can(LAYOUT, lambda _wait: session(bus)),
        image_for=library.__getitem__,
        flashed_images=lambda: [("on the ECM", IMAGE)],
        signals=idling,
        audit=ControlAuditLogger(tmp_path / "audit.jsonl"),
        ledger=tmp_path / rj.RAM_TABLES_LEDGER,
        session_dir=lambda: None,
        publish=lambda *_: None,
    )

    def finished() -> dict[str, Any]:
        job.join(HANG_GUARD_SECONDS)
        return job.state()

    def apply(sha: str | None) -> dict[str, Any]:
        job.start_apply(sha, job.preview(sha)["target_id"])
        return finished()

    job.start_read()
    assert finished()["tables"]["runs_flashed_table"]
    for sha in ("1" * 64, "2" * 64):
        state = apply(sha)
        assert (state["last"]["outcome"], state["tables"]["image_sha256"]) == ("applied", sha)
        assert state["last"]["warnings"] == []  # it carries nothing RAM cannot
    assert bus.ecm.live == rt.flashed_table(winner, LAYOUT)
    assert apply(None)["tables"]["runs_flashed_table"]
    assert bus.ecm.live == FLASHED
    # The winner is a calibration edit: one erase sector, not a new program.
    changed = [
        sector.index
        for sector in CANARY_MAP.erase_sectors
        if IMAGE[sector.start : sector.end + 1] != winner[sector.start : sector.end + 1]
    ]
    assert changed == [8]


def test_the_rom_editor_reads_canarys_rom_at_its_own_addresses() -> None:
    """The profile's map puts these tables in a slot that is blank in this ROM."""
    edit = {"table": "fuel_targets", "cells": [[0, 5]], "set_raw": 150}
    shown = preview_edits(IMAGE, {"status": "no_match"}, "one cell", [edit], TRUCK)
    (cell,) = shown["provenance"]["cells"]
    assert (cell["old"], cell["new"]) == (FLASHED[FUEL + 5], 150)
    assert shown["sim_base"]["reason"] == SIM_OTHER_PROGRAM
    assert shown["export"]["ok"]


def test_the_simulator_does_not_model_this_made_up_program() -> None:
    """CANary's id is not enough: tests/test_rom_sim_base.py has the ROM it does model."""
    match = {"status": "matched", "revision": "x"}
    request = SimRequest.model_construct(rpm_edges=(1000, 2000), load_edges=(10, 20), draws=1)
    with pytest.raises(SimulationRefusalError, match="CANary's own ROM") as caught:
        simulate_edits(IMAGE, match, request, TRUCK)
    assert caught.value.reason == SIM_OTHER_PROGRAM
