"""W10 step C: the flash job's ordering, against the in-memory ECU.

Two properties this job exists to enforce, and both are asserted from the
recorded order of events rather than by reading the code:

* nothing is authorized until every read-only step has succeeded, so a run that
  was always going to be refused never reaches a flash cell;
* nothing is reset until every planned block has read back, because a reset onto
  a half-written calibration is how an ECU becomes unrecoverable.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from src.analysis.rom_map import load_rom_map
from src.collection import tx_gate
from src.config import EcuFlashConfig, NonvolatileWriteConfig
from src.control import ecu_flash as ef
from src.control.audit import ControlAuditLogger
from src.control.ecu_flash_job import EcuFlashJob, FlashRefusedError
from src.control.flash_wear import FlashWearLedger
from src.control.nonvolatile_write import (
    NonvolatileWriteSignals,
    SupplyVoltageReading,
)
from src.control.rom_backup import VehicleReading
from src.control.rom_flash_recipe import load_flash_recipe
from src.vehicle.platforms import vehicle_data_file
from src.vehicle.tune_revisions import TuneRevision
from src.vehicle_state import VehicleState
from tests.ecu_flash_builders import FakeEcu, FakeLink, blank_image, erase_sectors, populated_image
from tests.rom_fixtures import PROFILE

KERNEL = b"\xde\xad\xbe\xef" * 8
KERNEL_SHA = hashlib.sha256(KERNEL).hexdigest()
#: The calibration the shipped N50 rom_map describes. Not a label: the job
#: refuses a flash through a map that does not list the ECU's own id.
ECU = "1ZS44A00000"
#: The bench ECM, which that map does NOT describe -- it keeps its fuel targets
#: in the block-8 cal copy where the truck keeps them in a block-15 map slot.
BENCH_ECU = "1ZS02C"


def _recipe() -> Any:
    found = vehicle_data_file(PROFILE, "rom_flash.yaml", make="Nissan", model="Xterra", year=2008)
    return load_flash_recipe(found.path, None)


def _signals(state: str = "ignition_only", rpm: float = 0.0) -> NonvolatileWriteSignals:
    return NonvolatileWriteSignals(
        vehicle_state=VehicleState(
            state=state,  # type: ignore[arg-type]
            rpm=rpm,
            broadcast_rpm=rpm,
            coolant_temp=20.0,
            run_time=0.0,
            obd_freshness_seconds=0.1,
            can_freshness_seconds=0.1,
        ),
        vehicle_speed_kph=0.0,
        vehicle_speed_freshness_seconds=0.1,
        battery_voltage=SupplyVoltageReading(
            volts=12.6, source="sensor:SUPPLY_VOLTAGE", age_seconds=0.2
        ),
        ups_soc_percent=95.0,
        ups_runtime_seconds=3600.0,
    )


def _vehicle(state: str = "ignition_only") -> VehicleReading:
    return VehicleReading(
        state=state,
        rpm=0.0,
        broadcast_rpm=0.0,
        watch_unavailable=None,
    )


class Recorder:
    """The ECU plus the order of everything that happened to it."""

    def __init__(self, image: bytes) -> None:
        self.ecu = FakeEcu(image, erase_sectors())
        self.events: list[str] = []

    def link(self) -> FakeLink:
        recorder = self

        class Watched(FakeLink):
            def xfer(self, payload: bytes, timeout: float = 0.8) -> bytes:
                if payload[:2] == bytes([0xBC, 0x01]):
                    recorder.events.append(f"erase:{payload[2]}")
                elif payload[:2] == bytes([0xBC, 0x02]):
                    recorder.events.append("program")
                elif payload[:1] == b"\x11":
                    recorder.events.append("reset")
                return super().xfer(payload, timeout)

        return Watched(self.ecu)


def _job(
    tmp_path: Path,
    recorder: Recorder,
    *,
    image: bytes,
    signals: NonvolatileWriteSignals | None = None,
    vehicle: VehicleReading | None = None,
    config: EcuFlashConfig | None = None,
    revisions: list[TuneRevision] | None = None,
    kernel_file: Path | None = None,
    wear: FlashWearLedger | None = None,
    stored: list[bytes] | None = None,
    store_fails: bool = False,
) -> EcuFlashJob:
    kernel = kernel_file or (tmp_path / "npk.bin")
    if not kernel.exists():
        kernel.write_bytes(KERNEL)
    link = recorder.link()

    def bring_up(transport: str, kernel_bytes: bytes) -> ef.KernelLink:
        recorder.events.append(
            f"bringup:{transport}:{hashlib.sha256(kernel_bytes).hexdigest()[:8]}"
        )
        return link

    def signal_reader() -> NonvolatileWriteSignals:
        recorder.events.append("signals")
        return signals or _signals()

    return EcuFlashJob(
        recipe=_recipe,
        rom_map=lambda: load_rom_map(PROFILE),
        image_for=lambda sha: image,
        flash_config=config
        or EcuFlashConfig(kernel_path=kernel, kernel_sha256=KERNEL_SHA, transport="kline"),
        policy=NonvolatileWriteConfig(),
        audit=ControlAuditLogger(tmp_path / "audit.jsonl"),
        bring_up=bring_up,
        signals=signal_reader,
        vehicle=lambda: vehicle or _vehicle(),
        capture_active=lambda: None,
        ecu_calibration_id=lambda: ECU,
        sidecar_dir=tmp_path / "flash_jobs",
        store_image=None if stored is None else _store(stored, fails=store_fails),
        wear=wear,
        record_revision=(revisions.append if revisions is not None else None),
    )


def _store(stored: list[bytes], *, fails: bool = False) -> Callable[[bytes], str]:
    """A ROM library stand-in: keeps the bytes and returns their sha256."""

    def store(data: bytes) -> str:
        if fails:
            raise RuntimeError("the library is full")
        stored.append(data)
        return hashlib.sha256(data).hexdigest()

    return store


@pytest.fixture(autouse=True)
def _clean_gate() -> Any:
    tx_gate.reset_ecm_session_claims()
    yield
    tx_gate.reset_ecm_session_claims()


def _edited_image() -> bytes:
    """A full image whose calibration block differs from a blank ECU."""
    image = blank_image()
    image[0x8000:0x8400] = bytes((i * 7) & 0xFF for i in range(0x400))
    selector = load_rom_map(PROFILE).map_selector
    assert selector is not None
    image[selector.offset : selector.offset + 4] = selector.stock_pointer.to_bytes(4, "big")
    return bytes(image)


def _run(job: EcuFlashJob, **kw: Any) -> dict[str, Any]:
    sha = kw.pop("image_sha256")
    job.start(
        image_sha256=sha,
        operator_confirmed_image_sha256=kw.pop("confirmed_sha", sha),
        operator_confirmed_ecu=kw.pop("confirmed_ecu", ECU),
        **kw,
    )
    assert job.wait(10.0)
    return job.state()


# --- the happy path ---------------------------------------------------------


def test_a_verified_flash_writes_then_resets_and_records(tmp_path: Path) -> None:
    image = _edited_image()
    sha = hashlib.sha256(image).hexdigest()
    recorder = Recorder(image)  # the ECU already holds it, so the stock plan resolves
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400  # ... but the block differs
    revisions: list[TuneRevision] = []
    job = _job(tmp_path, recorder, image=image, revisions=revisions)

    state = _run(job, image_sha256=sha, revision="test-1", notes="unit")

    assert state["status"] == "ok", state["detail"]
    assert state["verified"] == [8]
    assert bytes(recorder.ecu.mem[0x8000:0x8400]) == image[0x8000:0x8400]
    # The reset is last: after the erase, the pages and the read-back.
    assert recorder.events.index("reset") > recorder.events.index("erase:8")
    assert recorder.events[-1] == "reset"
    assert [r.revision for r in revisions] == ["test-1"]
    assert revisions[0].image_sha256 == sha
    assert revisions[0].flashed_at_precision == "exact"
    sidecars = list((tmp_path / "flash_jobs").glob("flash-*.json"))
    assert len(sidecars) == 1


def test_permission_is_requested_only_after_the_read_only_phase(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image)
    _run(job, image_sha256=hashlib.sha256(image).hexdigest())

    # The gate reads the live signals when it mints the authorization. That must
    # come after bring-up and the pre-flight read, and before the first erase.
    first_signals = recorder.events.index("signals")
    assert recorder.events[0].startswith("bringup:")
    assert first_signals < recorder.events.index("erase:8")
    assert "program" not in recorder.events[:first_signals]


def test_the_session_is_claimed_and_released(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image)
    _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert tx_gate.ecm_session_owner() == "can_diagnostics"  # released


# --- the refusals, none of which may write ----------------------------------


def test_a_kernel_that_does_not_match_its_pinned_hash_is_refused(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    kernel = tmp_path / "tampered.bin"
    kernel.write_bytes(b"not the pinned kernel")
    job = _job(tmp_path, recorder, image=image, kernel_file=kernel)
    with pytest.raises(FlashRefusedError, match="not the pinned"):
        job.start(
            image_sha256=hashlib.sha256(image).hexdigest(),
            operator_confirmed_image_sha256=hashlib.sha256(image).hexdigest(),
            operator_confirmed_ecu=ECU,
        )
    assert recorder.events == []  # nothing was sent at all


def test_a_transport_the_recipe_does_not_allow_is_refused(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    (tmp_path / "npk.bin").write_bytes(KERNEL)
    config = EcuFlashConfig(
        kernel_path=tmp_path / "npk.bin", kernel_sha256=KERNEL_SHA, transport="can"
    )
    # The shipped N50 recipe allows both buses, so `can` is fine against it ...
    allowed = _job(tmp_path, recorder, image=image, config=config)
    assert [c["id"] for c in allowed.preconditions() if not c["ok"]] == []

    # ... and refused against a vehicle whose recipe allows only K-line.
    kline_only = _job(tmp_path, recorder, image=image, config=config)
    kline_only._recipe = lambda: _recipe().model_copy(update={"transports": ["kline"]})
    rows = {c["id"]: c for c in kline_only.preconditions()}
    assert rows["transport"]["ok"] is False
    assert "does not allow" in rows["transport"]["detail"]
    assert recorder.events == []


def test_an_engine_that_is_running_is_refused_without_writing(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(
        tmp_path,
        recorder,
        image=image,
        signals=_signals(state="engine_running", rpm=800.0),
        vehicle=_vehicle(),  # the precondition row passes; the gate is the backstop
    )
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert state["status"] == "failed"
    assert "engine" in state["detail"].lower()
    assert "erase:8" not in recorder.events  # nothing was erased
    assert "reset" not in recorder.events


def test_an_image_whose_sha_does_not_match_its_bytes_is_refused(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image)
    state = _run(job, image_sha256="0" * 64)
    assert state["status"] == "failed"
    assert "sha256" in state["detail"]
    assert recorder.events == []


def test_a_vehicle_that_is_not_key_on_engine_off_is_refused(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image, vehicle=_vehicle(state="engine_running"))
    with pytest.raises(FlashRefusedError, match="ignition_only"):
        job.start(
            image_sha256=hashlib.sha256(image).hexdigest(),
            operator_confirmed_image_sha256=hashlib.sha256(image).hexdigest(),
            operator_confirmed_ecu=ECU,
        )
    assert recorder.events == []


def test_a_mismatched_operator_confirmation_is_refused(tmp_path: Path) -> None:
    # The gate's whole point: the operator restates the image from the file. A
    # confirmation that does not match is refused, and nothing is written.
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image)
    state = _run(
        job,
        image_sha256=hashlib.sha256(image).hexdigest(),
        confirmed_sha="f" * 64,
    )
    assert state["status"] == "failed"
    assert "erase:8" not in recorder.events


# --- the rule that matters most ---------------------------------------------


def test_a_block_that_does_not_read_back_leaves_the_kernel_running(tmp_path: Path) -> None:
    # No reset until every planned block has read back. A reset here would boot
    # a half-written calibration, and the bench ECU has no boot-mode recovery;
    # the kernel is what can re-flash the block, so it stays up.
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    recorder.ecu.corrupt[0x8200] = 0x5A  # a byte that will not land
    job = _job(tmp_path, recorder, image=image)

    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())

    assert state["status"] == "failed"
    assert state["kernel_left_running"] is True
    assert "reset" not in recorder.events
    assert "LEFT RUNNING" in state["detail"]
    sidecar = next((tmp_path / "flash_jobs").glob("flash-*.json")).read_text()
    assert '"kernel_left_running": true' in sidecar
    assert '"reset": false' in sidecar


def test_a_failed_run_still_writes_its_sidecar(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image)
    _run(job, image_sha256="0" * 64)
    sidecars = list((tmp_path / "flash_jobs").glob("flash-*.json"))
    assert len(sidecars) == 1
    assert '"ok": false' in sidecars[0].read_text()


def test_preconditions_report_every_cause_not_just_the_first(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(
        tmp_path,
        recorder,
        image=image,
        vehicle=_vehicle(state="parked"),
        config=EcuFlashConfig(),  # no kernel either
    )
    failed = {c["id"] for c in job.preconditions() if not c["ok"]}
    assert {"kernel", "vehicle_state"} <= failed


def test_an_install_with_no_kernel_configured_cannot_flash(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image, config=EcuFlashConfig())
    rows = {c["id"]: c for c in job.preconditions()}
    assert rows["kernel"]["ok"] is False
    assert "cannot flash" in rows["kernel"]["detail"]


def test_the_datetime_recorded_is_timezone_aware(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    revisions: list[TuneRevision] = []
    job = _job(tmp_path, recorder, image=image, revisions=revisions)
    _run(job, image_sha256=hashlib.sha256(image).hexdigest(), revision="tz-1")
    assert revisions[0].flashed_at.tzinfo is not None
    assert revisions[0].flashed_at <= datetime.now(UTC)


# --- step D: the erase-cycle budget and the patched (block 15 + 8) plan ------


def _patched_image() -> bytes:
    """A full image whose selector says the ECM reads the block-15 map slot.

    This is the shape a tuned truck ROM has: the map-slot block *and* the
    calibration block both get written, in that order.
    """
    image = bytearray(_edited_image())
    selector = load_rom_map(PROFILE).map_selector
    assert selector is not None
    image[selector.offset : selector.offset + 4] = selector.patched_pointer.to_bytes(4, "big")
    image[0xE0000:0xE0400] = bytes((i * 11) & 0xFF for i in range(0x400))
    return bytes(image)


def test_a_patched_rom_writes_the_map_slot_then_the_calibration(tmp_path: Path) -> None:
    image = _patched_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    recorder.ecu.mem[0xE0000:0xE0400] = b"\x00" * 0x400
    wear = FlashWearLedger(tmp_path / "wear.json", budget=100)
    job = _job(tmp_path, recorder, image=image, wear=wear)

    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())

    assert state["status"] == "ok", state["detail"]
    assert state["verified"] == [15, 8]  # map slot first, then the checksum sector
    assert bytes(recorder.ecu.mem[0xE0000:0xE0400]) == image[0xE0000:0xE0400]
    assert bytes(recorder.ecu.mem[0x8000:0x8400]) == image[0x8000:0x8400]
    # Both erases are counted, each against its own sector.
    assert (wear.wear(15).observed, wear.wear(8).observed) == (1, 1)
    assert recorder.events.index("erase:15") < recorder.events.index("erase:8")
    assert recorder.events[-1] == "reset"


def test_an_exhausted_sector_refuses_before_anything_is_sent(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    wear = FlashWearLedger(tmp_path / "wear.json", budget=5)
    wear.seed_from_revisions(sectors=[8], flashes=5)
    job = _job(tmp_path, recorder, image=image, wear=wear)

    # The precondition catches it, so the refusal happens at `start` -- earlier
    # than the in-sequence check, which stays as the authoritative one against
    # the plan the live selector actually produces.
    with pytest.raises(FlashRefusedError, match=r"sector 8 \(5/5\)"):
        job.start(
            image_sha256=hashlib.sha256(image).hexdigest(),
            operator_confirmed_image_sha256=hashlib.sha256(image).hexdigest(),
            operator_confirmed_ecu=ECU,
        )
    assert recorder.events == []
    assert wear.wear(8).observed == 0


def test_a_sector_exhausted_only_in_the_plan_refuses_before_permission(tmp_path: Path) -> None:
    # The authoritative check: the plan is not known until the live map selector
    # is read, so the budget is re-checked against it -- still before any
    # permission exists, so the live signals are never even read.
    image = _patched_image()
    recorder = Recorder(image)
    wear = FlashWearLedger(tmp_path / "wear.json", budget=5)
    job = _job(tmp_path, recorder, image=image, wear=wear)
    # Exhaust sector 15 after the preconditions have been taken, as a flash
    # sitting at the budget edge would.
    original = job.preconditions

    def preconditions() -> list[dict[str, Any]]:
        rows = original()
        wear.seed_from_revisions(sectors=[15], flashes=5)
        return rows

    job.preconditions = preconditions  # type: ignore[method-assign]

    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())

    assert state["status"] == "failed"
    assert "sector 15 has been erased 5 times" in state["detail"]
    assert "signals" not in recorder.events
    assert not any(e.startswith("erase") for e in recorder.events)


def test_the_erase_is_counted_even_when_the_write_then_fails(tmp_path: Path) -> None:
    # An erase that was issued and then failed still spent the cycle. A ledger
    # that undercounts wear is the direction that ends in a dead module.
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    recorder.ecu.corrupt[0x8200] = 0x5A
    wear = FlashWearLedger(tmp_path / "wear.json", budget=100)
    job = _job(tmp_path, recorder, image=image, wear=wear)

    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())

    assert state["status"] == "failed"
    assert state["kernel_left_running"] is True
    assert wear.wear(8).observed == 1


def test_a_worn_sector_is_reported_but_does_not_refuse(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    wear = FlashWearLedger(tmp_path / "wear.json", budget=10)
    wear.seed_from_revisions(sectors=[8], flashes=9)
    job = _job(tmp_path, recorder, image=image, wear=wear)
    rows = {c["id"]: c for c in job.preconditions()}
    assert rows["flash_wear"]["ok"] is True
    assert "worn but usable" in rows["flash_wear"]["detail"]


def test_an_exhausted_sector_shows_in_the_preconditions(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    wear = FlashWearLedger(tmp_path / "wear.json", budget=10)
    wear.seed_from_revisions(sectors=[8], flashes=10)
    job = _job(tmp_path, recorder, image=image, wear=wear)
    rows = {c["id"]: c for c in job.preconditions()}
    assert rows["flash_wear"]["ok"] is False
    assert "sector 8 (10/10)" in rows["flash_wear"]["detail"]


# --- the map must describe the ECU on the bus (W10 D) -----------------------


def test_a_map_that_does_not_describe_this_ecu_refuses(tmp_path: Path) -> None:
    """The real bench case, and why flashing a truck ROM there is not a tooling gap.

    A map's table offsets, checksum range and map-slot base are facts about one
    program. The bench ECM (1ZS02C) keeps its fuel targets in the block-8 cal
    copy; the truck (1ZS44A00000) keeps them in a block-15 map slot. Flashing
    the bench through the truck's map would write the right bytes to the wrong
    places, so it needs its own rom_map rather than a flash against this one.
    """
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image)
    job._ecu_calibration_id = lambda: BENCH_ECU

    rows = {c["id"]: c for c in job.preconditions()}
    assert rows["calibration"]["ok"] is False
    assert "1ZS02C" in rows["calibration"]["detail"]
    assert "needs its own rom_map" in rows["calibration"]["detail"]
    with pytest.raises(FlashRefusedError, match="does not describe"):
        job.start(
            image_sha256=hashlib.sha256(image).hexdigest(),
            operator_confirmed_image_sha256=hashlib.sha256(image).hexdigest(),
            operator_confirmed_ecu=BENCH_ECU,
        )
    assert recorder.events == []


def test_an_ecu_that_reports_no_calibration_id_refuses(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image)
    job._ecu_calibration_id = lambda: None
    rows = {c["id"]: c for c in job.preconditions()}
    assert rows["calibration"]["ok"] is False
    assert "has not reported a calibration id" in rows["calibration"]["detail"]


def test_the_matching_calibration_passes(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image)
    rows = {c["id"]: c for c in job.preconditions()}
    assert rows["calibration"]["ok"] is True
    assert "1ZS44A00000" in rows["calibration"]["detail"]


# --- whole_image: changing which program the ECM runs (W10.E) ---------------
# Loading an UpRev tune onto the stock bench ECM, reverting that ECM to stock,
# and giving the truck a format of our own are one operation: make this flash
# equal this image. It writes erase sectors a calibration flash cannot reach,
# so it is asked for in its own words.


def _whole_image_pair() -> tuple[bytes, bytes]:
    """(what the ECU holds, what it should hold) differing in sectors 10 and 14."""
    current = bytes(populated_image())
    target = bytearray(current)
    for sector in (10, 14):
        (span,) = [s for s in load_rom_map(PROFILE).erase_sectors if s.index == sector]
        target[span.start] ^= 0xFF
    return current, bytes(target)


def test_a_whole_image_flash_writes_only_the_sectors_that_differ(tmp_path: Path) -> None:
    current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    recorder = Recorder(current)
    stored: list[bytes] = []
    job = _job(tmp_path, recorder, image=target, stored=stored)

    state = _run(job, image_sha256=sha, operation="whole_image")

    assert state["status"] == "ok", state["detail"]
    assert state["verified"] == [10, 14]
    assert [e for e in recorder.events if e.startswith("erase:")] == ["erase:10", "erase:14"]
    assert bytes(recorder.ecu.mem) == target


def test_the_module_is_read_and_kept_before_anything_is_erased(tmp_path: Path) -> None:
    """The way back. A conversion whose return path was never captured is one
    this tool does not perform, so the store happens before the plan exists."""
    current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    recorder = Recorder(current)
    stored: list[bytes] = []
    job = _job(tmp_path, recorder, image=target, stored=stored)

    state = _run(job, image_sha256=sha, operation="whole_image")

    assert state["status"] == "ok", state["detail"]
    assert stored == [current], "the stored image is the flash as it was, byte for byte"
    assert hashlib.sha256(current).hexdigest() in state["detail"]


def test_a_whole_image_flash_with_nowhere_to_keep_the_way_back_is_refused(
    tmp_path: Path,
) -> None:
    current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=target, stored=None)

    state = _run(job, image_sha256=sha, operation="whole_image")

    assert state["status"] == "failed", state["detail"]
    assert "way back" in state["detail"]
    assert not [e for e in recorder.events if e.startswith("erase:")]


def test_a_store_that_fails_refuses_before_any_erase(tmp_path: Path) -> None:
    current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=target, stored=[], store_fails=True)

    state = _run(job, image_sha256=sha, operation="whole_image")

    assert state["status"] == "failed", state["detail"]
    assert "would not be reversible" in state["detail"]
    assert not [e for e in recorder.events if e.startswith("erase:")]


def test_a_difference_in_the_boot_block_is_refused(tmp_path: Path) -> None:
    """The recipe protects sectors 0-7: the code that accepts a kernel upload
    sits behind them, so a failed write there has no way back."""
    current = bytes(populated_image())
    target = bytearray(current)
    target[0] ^= 0xFF
    sha = hashlib.sha256(bytes(target)).hexdigest()
    recorder = Recorder(current)
    stored: list[bytes] = []
    job = _job(tmp_path, recorder, image=bytes(target), stored=stored)

    state = _run(job, image_sha256=sha, operation="whole_image")

    assert state["status"] == "failed", state["detail"]
    assert "protected erase sector 0" in state["detail"]
    assert not [e for e in recorder.events if e.startswith("erase:")]
    assert stored == [current], "the way back was still captured before the refusal"


def test_a_module_that_already_holds_the_image_is_refused(tmp_path: Path) -> None:
    image = bytes(populated_image())
    sha = hashlib.sha256(image).hexdigest()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image, stored=[])

    state = _run(job, image_sha256=sha, operation="whole_image")

    assert state["status"] == "failed", state["detail"]
    assert "already equals this image" in state["detail"]


def test_the_wear_ledger_charges_the_sectors_a_conversion_erases(tmp_path: Path) -> None:
    """Not the calibration sectors: a conversion spends cycles elsewhere."""
    current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    recorder = Recorder(current)
    ledger = FlashWearLedger(tmp_path / "erase_cycles.json")
    job = _job(tmp_path, recorder, image=target, stored=[], wear=ledger)

    state = _run(job, image_sha256=sha, operation="whole_image")

    assert state["status"] == "ok", state["detail"]
    observed = {s["index"]: s["observed"] for s in ledger.snapshot()["sectors"]}
    assert observed.get(10) == 1
    assert observed.get(14) == 1
    assert observed.get(8, 0) == 0, "a conversion that does not touch sector 8 does not charge it"


def test_the_default_operation_is_the_calibration_flash(tmp_path: Path) -> None:
    """A request that says nothing gets the operation that cannot change which
    program runs -- and its plan, which is the active calibration's sector."""
    image = _edited_image()
    sha = hashlib.sha256(image).hexdigest()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image, stored=[])

    state = _run(job, image_sha256=sha)

    assert state["status"] == "ok", state["detail"]
    assert state["verified"] == [8]
    assert state["detail"] and "library as" not in state["detail"]
