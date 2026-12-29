"""Sending a RAM table change over the K-line, and every way it can fail (W11)."""

from __future__ import annotations

import dataclasses
import itertools
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from src.analysis import ram_tables as rt
from src.collection.kline import protocol as kp
from src.control import ram_table_writer as rw
from src.control.audit import ControlAuditLogger
from src.control.nonvolatile_write import NonvolatileWriteSignals
from tests.ecu_flash_builders import signals
from tests.ram_table_builders import PatchedEcm, edited, flashed, link_to, rom_map, spec

FLASHED = flashed()
FUEL, TRIM_A = 0x220, 0x020
MARKER = 0xFFFFB004
#: Two tables apart, so the change is several requests.
FIRST = edited(
    FLASHED,
    {FUEL + k: FLASHED[FUEL + k] + 4 for k in (3, 4, 20)}
    | {TRIM_A + k: FLASHED[TRIM_A + k] - 1 for k in range(40, 60)},
)


def idling(rpm: float = 650.0, **changes: object) -> NonvolatileWriteSignals:
    return dataclasses.replace(signals("engine_running", rpm), **changes)  # type: ignore[arg-type]


def plan(target: bytes, live: bytes = FLASHED) -> rt.TableChangePlan:
    return rt.plan_table_change(
        spec=spec(), rom_map=rom_map(), flashed=FLASHED, live=live, target=target
    )


@pytest.fixture
def audit(tmp_path: Path) -> ControlAuditLogger:
    return ControlAuditLogger(tmp_path / "audit.jsonl")


def results(audit: ControlAuditLogger) -> list[str]:
    return [json.loads(line)["result"] for line in audit.path.read_text().splitlines()]


def send(
    ecm: PatchedEcm,
    audit: ControlAuditLogger,
    made: rt.TableChangePlan,
    read_signals: Callable[[], NonvolatileWriteSignals] = idling,
) -> rw.TableChangeOutcome:
    link, world = link_to(ecm)
    return rw.apply_table_change(
        made, link, read_signals=read_signals, audit=audit, monotonic=world.clock
    )


def test_a_change_lands_whole_with_the_engine_idling(audit: ControlAuditLogger) -> None:
    ecm = PatchedEcm(FLASHED)
    made = plan(FIRST)
    outcome = send(ecm, audit, made)
    assert (outcome.outcome, outcome.table_id) == ("applied", rt.table_id(FIRST))
    assert ecm.table == FIRST
    assert ecm.written[0] == (MARKER, bytes(4))  # before any table byte
    assert results(audit) == ["applied"]


def test_the_tuning_loop_drive_update_drive_then_flash(audit: ControlAuditLogger) -> None:
    """Write, drive, park, update with the engine running, drive, and flash the winner."""
    ecm = PatchedEcm(FLASHED)
    send(ecm, audit, plan(FIRST))

    # Parked again: the next change is planned from what the ECM is read to hold.
    link, _ = link_to(ecm)
    live = link.read_table()
    assert live == FIRST
    second = edited(live, {FUEL + 3: live[FUEL + 3] + 2, TRIM_A + 40: FLASHED[TRIM_A + 40]})
    assert send(ecm, audit, plan(second, live=live)).outcome == "applied"
    assert ecm.table == second

    # The engine is switched off between drives: the flashed tune is back, and the
    # change that was being driven can be sent again.
    ecm.restart(FLASHED)
    assert ecm.table == FLASHED
    assert send(ecm, audit, plan(second)).table_id == rt.table_id(second)

    edits = rt.flash_edits(spec=spec(), rom_map=rom_map(), flashed=FLASHED, winner=ecm.table)
    assert {edit["table"] for edit in edits} == {"fuel_targets", "timing_trim_a"}


def test_without_clearing_the_marker_a_restart_would_keep_the_change() -> None:
    """Why the marker is cleared first: the negative control for the test above."""
    ecm = PatchedEcm(FLASHED)
    ecm.poke(ecm.spec.window.address, FIRST)
    ecm.restart(FLASHED)
    assert ecm.table == FIRST


@pytest.mark.parametrize(
    ("reading", "why"),
    [
        (idling(vehicle_speed_kph=3.0), "moving"),
        (idling(vehicle_speed_freshness_seconds=5.0), "no fresh road speed"),
        (idling(vehicle_speed_kph=None), "no fresh road speed"),
        (idling(rpm=1800.0), "above the 1200 idle limit"),
        (signals("parked"), "vehicle state is parked"),
        (signals("unknown", 650.0), "vehicle state is unknown"),
        (signals("replay", 650.0), "vehicle state is replay"),
    ],
)
def test_nothing_is_sent_unless_parked(
    audit: ControlAuditLogger, reading: NonvolatileWriteSignals, why: str
) -> None:
    ecm = PatchedEcm(FLASHED)
    with pytest.raises(rt.RamTableRefusalError, match=why):
        send(ecm, audit, plan(FIRST), lambda: reading)
    assert ecm.written == []
    assert results(audit) == ["refused"]


def test_key_on_engine_off_is_parked_too() -> None:
    assert rw.parked_refusal(signals("ignition_only")) is None


def test_the_pause_in_our_own_polling_does_not_end_a_change_part_way() -> None:
    paused = signals("passive")
    assert rw.parked_refusal(paused) is None
    silent = dataclasses.replace(paused.vehicle_state, broadcast_rpm=None)
    why = rw.parked_refusal(dataclasses.replace(paused, vehicle_state=silent))
    assert why is not None
    assert "passive" in why


def test_driving_off_part_way_puts_the_old_table_back(audit: ControlAuditLogger) -> None:
    ecm = PatchedEcm(FLASHED)

    def read_signals() -> NonvolatileWriteSignals:
        return idling(vehicle_speed_kph=6.0 if len(ecm.written) >= 2 else 0.0)

    outcome = send(ecm, audit, plan(FIRST), read_signals)
    assert (outcome.outcome, outcome.table_id) == ("restored", rt.table_id(FLASHED))
    assert "moving" in outcome.detail
    assert ecm.table == FLASHED


def test_another_program_is_refused_before_anything_is_written(audit: ControlAuditLogger) -> None:
    ecm = PatchedEcm(FLASHED)
    ecm.identity = bytes(32)
    with pytest.raises(rt.RamTableRefusalError, match="does not identify"):
        send(ecm, audit, plan(FIRST))
    assert ecm.written == []


def test_the_factory_program_answers_not_supported_and_nothing_is_written(
    audit: ControlAuditLogger,
) -> None:
    ecm = PatchedEcm(FLASHED)
    ecm.answer = lambda request: bytes([0x7F, request[0], 0x11])  # type: ignore[method-assign]
    with pytest.raises(rw.TableLinkError, match="7f a1 11"):
        send(ecm, audit, plan(FIRST))
    assert ecm.written == []


def test_a_table_that_moved_since_the_plan_is_refused(audit: ControlAuditLogger) -> None:
    ecm = PatchedEcm(FIRST)
    with pytest.raises(rt.RamTableRefusalError, match="read it again"):
        send(ecm, audit, plan(FIRST))
    assert ecm.written == []


def test_a_marker_that_will_not_clear_stops_before_the_table(audit: ControlAuditLogger) -> None:
    ecm = PatchedEcm(FLASHED)
    ecm.corrupts = MARKER
    with pytest.raises(rt.RamTableRefusalError, match="no table byte was sent"):
        send(ecm, audit, plan(FIRST))
    assert ecm.table == FLASHED


@pytest.mark.parametrize("nth", [2, 3])
def test_a_lost_reply_is_undone_whether_or_not_the_write_landed(
    audit: ControlAuditLogger, nth: int
) -> None:
    ecm = PatchedEcm(FLASHED)
    ecm.loses_reply_of = nth  # the marker is the first write
    outcome = send(ecm, audit, plan(FIRST))
    assert outcome.outcome == "restored"
    assert ecm.table == FLASHED


def test_an_ecm_that_goes_silent_is_reported_unknown(audit: ControlAuditLogger) -> None:
    ecm = PatchedEcm(FLASHED)
    ecm.dies_after = 2
    outcome = send(ecm, audit, plan(FIRST))
    assert (outcome.outcome, outcome.table_id) == ("unknown", None)
    assert "Do not drive" in outcome.detail
    assert results(audit) == ["unknown"]


def test_a_byte_that_reads_back_wrong_is_never_called_applied(audit: ControlAuditLogger) -> None:
    ecm = PatchedEcm(FLASHED)
    ecm.corrupts = ecm.spec.window.address + FUEL + 3
    outcome = send(ecm, audit, plan(FIRST))
    # The way back is corrupted the same way, so the table is not confirmed either.
    assert outcome.outcome == "unknown"


@pytest.mark.parametrize("address", [0xFFFFB03F, 0xFFFFB83F, 0xFFFF8000, 0x000E0000, MARKER])
def test_the_link_itself_refuses_an_address_outside_the_window(address: int) -> None:
    ecm = PatchedEcm(FLASHED)
    link, _ = link_to(ecm)
    with pytest.raises(rw.TableLinkError, match="not inside the table window"):
        link.write(address, b"\x01\x02")
    assert ecm.written == []


def test_requests_keep_the_vehicles_spacing() -> None:
    ecm = PatchedEcm(FLASHED)
    link, world = link_to(ecm)
    link.open()
    link.read_table()
    sent = [entry for entry in world.log if entry[0] == "write" and entry[1][:1] == b"\x06"]  # type: ignore[index]
    assert len(sent) == 0x800 // 32
    assert kp.decode_length_frame(sent[0][1])[:2] == b"\xa1\x01"  # type: ignore[arg-type]
    times = [float(entry[2]) for entry in sent]  # type: ignore[arg-type]
    gaps = [after - before for before, after in itertools.pairwise(times)]
    assert min(gaps) == pytest.approx(0.055)
