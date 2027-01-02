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
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from src.analysis.rom_image import read_calibration_id
from src.analysis.rom_map import RomMap, load_rom_map
from src.collection import tx_gate
from src.collection.kline.profile import KlineProfile, load_kline_profile
from src.collection.kline.transport import KlineTimeoutError
from src.config import EcuFlashConfig, NonvolatileWriteConfig
from src.control import ecu_flash as ef
from src.control.audit import ControlAuditLogger
from src.control.ecu_flash_job import (
    HOLDER,
    REPAIR_HOLDER,
    EcuFlashJob,
    FlashRefusedError,
    UnverifiedWrite,
)
from src.control.flash_wear import FlashWearLedger
from src.control.nonvolatile_write import (
    NonvolatileWriteSignals,
)
from src.control.rom_backup import VehicleReading
from src.control.rom_flash_recipe import load_flash_recipe
from src.vehicle.platforms import vehicle_data_file
from src.vehicle.tune_revisions import TuneRevision
from tests.ecu_flash_builders import (
    KERNEL,
    KERNEL_SHA,
    FakeEcu,
    FakeLink,
    blank_image,
    erase_sectors,
    populated_image,
    stamp_checksums,
)
from tests.ecu_flash_builders import (
    kernel_signals as _kernel_signals,
)
from tests.ecu_flash_builders import (
    signals as _signals,
)
from tests.ecu_flash_builders import (
    vehicle_reading as _vehicle,
)
from tests.kline_builders import PROFILE as KLINE
from tests.rom_fixtures import PROFILE

#: The calibration the shipped N50 rom_map describes. Not a label: the job
#: refuses a flash through a map that does not list the ECU's own id.
ECU = "1ZS44A00000"
#: The bench ECM, which that map does NOT describe -- it keeps its fuel targets
#: in the block-8 cal copy where the truck keeps them in a block-15 map slot.
BENCH_ECU = "1ZS02C"


def _recipe() -> Any:
    found = vehicle_data_file(PROFILE, "rom_flash.yaml", make="Nissan", model="Xterra", year=2008)
    return load_flash_recipe(found.path, None)


class Recorder:
    """The ECU plus the order of everything that happened to it."""

    def __init__(self, image: bytes) -> None:
        self.ecu = FakeEcu(image, erase_sectors())
        self.events: list[str] = []
        #: One entry per time the job forgot the ECU's id: was the session held?
        self.forgotten: list[bool] = []

    @property
    def touched(self) -> list[str]:
        """Everything that reached the ECM; reading the vehicle's state does not."""
        return [event for event in self.events if not event.startswith("signals:")]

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
    kernel_signals: NonvolatileWriteSignals | None = None,
    vehicle: VehicleReading | None = None,
    config: EcuFlashConfig | None = None,
    revisions: list[TuneRevision] | None = None,
    kernel_file: Path | None = None,
    wear: FlashWearLedger | None = None,
    stored: list[bytes] | None = None,
    store_fails: bool = False,
    backup_for: Callable[[str, str | None], dict[str, Any] | None] | None = None,
    kline_profile: Callable[[], KlineProfile] | None = None,
    restarted: list[str] | None = None,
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
        """Fresh OBD until the kernel is uploaded, and none after, as on a vehicle."""
        if any(e.startswith("bringup:") for e in recorder.events):
            recorder.events.append("signals:kernel")
            return kernel_signals or _kernel_signals()
        recorder.events.append("signals:obd")
        return signals or _signals()

    return EcuFlashJob(
        recipe=_recipe,
        rom_map=lambda: load_rom_map(PROFILE),
        kline_profile=kline_profile or (lambda: KLINE),
        map_for_image=_described_by_the_profile,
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
        forget_calibration=lambda: recorder.forgotten.append(tx_gate.claim_held(HOLDER)),
        sidecar_dir=tmp_path / "flash_jobs",
        backup_for=backup_for,
        store_image=None if stored is None else _store(stored, fails=store_fails),
        wear=wear,
        record_revision=(None if revisions is None else _history(revisions)),
        image_name=lambda sha: f"library name of {sha[:4]}",
        ecm_restarted=(restarted if restarted is not None else []).append,
    )


def _history(revisions: list[TuneRevision]) -> Callable[[TuneRevision], str]:
    def record(revision: TuneRevision) -> str:
        revisions.append(revision)
        return f"{revision.revision}, as recorded"

    return record


def _described_by_the_profile(image: bytes) -> RomMap | None:
    rom_map = load_rom_map(PROFILE)
    return rom_map if read_calibration_id(image, rom_map) in rom_map.calibration_ids else None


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
    return stamp_checksums(bytes(image))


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
    restarted: list[str] = []
    job = _job(tmp_path, recorder, image=image, revisions=revisions, restarted=restarted)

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
    assert len(restarted) == 1  # a key-off is owed before the engine is started
    sidecars = list((tmp_path / "flash_jobs").glob("flash-*.json"))
    assert len(sidecars) == 1


def test_permission_is_requested_only_after_the_read_only_phase(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image)
    _run(job, image_sha256=hashlib.sha256(image).hexdigest())

    # The full check is the last thing before the kernel upload; permission is
    # asked for after it and the plan, and before the first erase.
    bringup = next(i for i, e in enumerate(recorder.events) if e.startswith("bringup:"))
    assert recorder.events[bringup - 1] == "signals:obd"
    asked = recorder.events.index("signals:kernel")
    assert bringup < asked < recorder.events.index("erase:8")
    assert "program" not in recorder.events[:asked]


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
    assert recorder.touched == []  # nothing was sent at all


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
    assert recorder.touched == []


def test_an_engine_that_is_running_is_refused_before_the_ecm_is_touched(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(
        tmp_path,
        recorder,
        image=image,
        signals=_signals(state="engine_running", rpm=800.0),
        vehicle=_vehicle(),  # the vehicle_state row passes; the write gate does not
    )
    with pytest.raises(FlashRefusedError, match="write_gate: engine is running"):
        _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert not any(e.startswith("bringup") for e in recorder.events)


@pytest.mark.parametrize(
    ("kernel_signals", "named"),
    [
        (_kernel_signals(broadcast_rpm=800.0), "engine is running"),
        (_kernel_signals(speed=4.0, speed_age=0.0), "vehicle speed is 4.00"),
        (_kernel_signals(volts=11.1), "11.10 V"),
    ],
)
def test_a_vehicle_that_changes_after_entry_is_refused_without_writing(
    tmp_path: Path, kernel_signals: NonvolatileWriteSignals, named: str
) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    restarted: list[str] = []
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image, kernel_signals=kernel_signals, restarted=restarted)
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert state["status"] == "failed"
    assert named in state["detail"]
    assert "erase:8" not in recorder.events  # nothing was erased
    # ... so the ECM gets its own program back instead of staying in the kernel.
    assert recorder.events[-1] == "reset"
    assert len(restarted) == 1
    assert state["kernel_left_running"] is False
    assert "Nothing was written" in state["detail"]


def test_an_image_whose_sha_does_not_match_its_bytes_is_refused(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image)
    state = _run(job, image_sha256="0" * 64)
    assert state["status"] == "failed"
    assert "sha256" in state["detail"]
    assert recorder.touched == []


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
    assert recorder.touched == []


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
    assert "does not name this image hash" in state["detail"]
    assert recorder.touched == []


# --- the rule that matters most ---------------------------------------------


def test_a_block_that_does_not_read_back_leaves_the_kernel_running(tmp_path: Path) -> None:
    # No reset until every planned block has read back. A reset here would boot
    # a half-written calibration, and the bench ECU has no boot-mode recovery;
    # the kernel is what can re-flash the block, so it stays up.
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    recorder.ecu.corrupt[0x8200] = 0x5A  # a byte that will not land
    restarted: list[str] = []
    job = _job(tmp_path, recorder, image=image, restarted=restarted)

    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())

    assert state["status"] == "failed"
    assert state["kernel_left_running"] is True
    assert "reset" not in recorder.events
    assert restarted == []  # the key stays on until the repair is done
    assert "LEFT RUNNING" in state["detail"]
    sidecar = next((tmp_path / "flash_jobs").glob("flash-*.json")).read_text()
    assert '"kernel_left_running": true' in sidecar
    assert '"reset": false' in sidecar


def test_a_failed_run_still_writes_its_sidecar(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    restarted: list[str] = []
    job = _job(tmp_path, recorder, image=image, restarted=restarted)
    _run(job, image_sha256="0" * 64)
    assert restarted == []  # it never left its own program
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


def test_missing_kline_facts_refuse_the_start_not_the_bring_up(tmp_path: Path) -> None:
    """2026-12-29, bench: every row passed, then the running job failed on this."""
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(
        tmp_path,
        recorder,
        image=image,
        kline_profile=lambda: load_kline_profile(tmp_path / "5n1an08w28c539868" / "kline.yaml"),
    )
    assert [c["id"] for c in job.preconditions() if not c["ok"]] == ["kline"]
    sha = hashlib.sha256(image).hexdigest()
    with pytest.raises(FlashRefusedError, match=r"kline: .*5n1an08w28c539868/kline.yaml"):
        job.start(image_sha256=sha, operator_confirmed_image_sha256=sha, operator_confirmed_ecu=ECU)
    assert not any(e.startswith("bringup:") for e in recorder.events)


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
    return stamp_checksums(bytes(image))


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
    assert recorder.touched == []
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
    assert "signals:kernel" not in recorder.events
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


def test_an_unreadable_wear_ledger_refuses_a_flash_before_the_ecm_is_touched(
    tmp_path: Path,
) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    path = tmp_path / "wear.json"
    path.write_text("{ torn")
    job = _job(tmp_path, recorder, image=image, wear=FlashWearLedger(path))

    row = {c["id"]: c for c in job.preconditions()}["flash_wear"]
    assert row["ok"] is False and str(path) in row["detail"]
    with pytest.raises(FlashRefusedError, match="flash_wear: the erase-cycle ledger"):
        _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert not any(e.startswith("bringup") for e in recorder.events)
    assert path.read_text() == "{ torn"


def test_a_ledger_that_fails_mid_write_does_not_stop_the_write(tmp_path: Path) -> None:
    """By then a block may already be erased, and stopping there is worse than a
    miscount. The outcome says so, and so does the next start: the history entry
    is not marked as counted, so the flash is counted from there."""
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    wear = FlashWearLedger(tmp_path / "wear.json", budget=100)

    def full(*_a: Any, **_k: Any) -> None:
        raise OSError(28, "No space left on device")

    wear.record_erase = full  # type: ignore[method-assign]
    revisions: list[TuneRevision] = []
    job = _job(tmp_path, recorder, image=image, wear=wear, revisions=revisions)

    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest(), revision="r-1")

    assert state["status"] == "ok", state["detail"]
    assert "1 erase(s) could not be counted" in state["detail"]
    assert "No space left" in state["detail"]
    assert bytes(recorder.ecu.mem) == image
    assert [r.revision for r in revisions] == ["r-1"]
    assert wear.noted_revisions() == frozenset()


def test_a_flash_nobody_named_is_in_the_tune_history_too(tmp_path: Path) -> None:
    """Left out, every later log was credited to the tune it replaced (bench, 2026-12-30)."""
    image = _edited_image()
    sha = hashlib.sha256(image).hexdigest()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    wear = FlashWearLedger(tmp_path / "wear.json", budget=100)
    revisions: list[TuneRevision] = []
    job = _job(tmp_path, recorder, image=image, wear=wear, revisions=revisions)

    assert _run(job, image_sha256=sha)["status"] == "ok"

    name = f"library name of {sha[:4]}"
    assert [(r.revision, r.image_sha256) for r in revisions] == [(name, sha)]
    # The wear ledger knows it by the name the history used, or it would count it twice.
    assert wear.noted_revisions() == {f"{name}, as recorded"}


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
    assert recorder.touched == []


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
    """(what the ECU holds, what it should hold) differing in sectors 10 and 14.

    The two differ by swapping a word between those sectors, which leaves the
    sum and the XOR alone, so both images are valid and sector 8 is not touched.
    """
    first, second = (erase_sectors()[sector][0] for sector in (10, 14))
    base = populated_image()
    base[first : first + 4] = b"\x12\x34\x56\x78"
    current = stamp_checksums(bytes(base))
    target = bytearray(current)
    target[first : first + 4] = current[second : second + 4]
    target[second : second + 4] = current[first : first + 4]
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


def test_a_whole_image_flash_reads_no_flash_out(tmp_path: Path) -> None:
    """Reading all of it first took 188 s of the 337 before the first erase
    (bench, 2026-12-29). What decides the plan is compared inside the kernel."""
    current, target = _whole_image_pair()
    recorder = Recorder(current)
    stored: list[bytes] = []
    job = _job(tmp_path, recorder, image=target, stored=stored)

    state = _run(job, image_sha256=hashlib.sha256(target).hexdigest(), operation="whole_image")

    assert state["status"] == "ok", state["detail"]
    assert stored == []
    # The 1 KiB the compare proves itself on, and the selector word.
    assert sum(recorder.ecu.seen_steps) == 1024 + 4


def test_a_conversion_ends_by_comparing_every_sector(tmp_path: Path) -> None:
    """Its promise is that the flash equals the image, not that the sectors it
    wrote do. Here writing sector 14 disturbs sector 12, which it never erased."""
    current, target = _whole_image_pair()
    recorder = Recorder(current)
    aside = erase_sectors()[12][0]
    flash = recorder.ecu._flash

    def disturbs(payload: bytes) -> bytes:
        reply = flash(payload)
        if payload[1:3] == bytes([0x01, 14]):
            recorder.ecu.mem[aside] ^= 0x01
        return reply

    recorder.ecu._flash = disturbs  # type: ignore[method-assign]
    job = _job(tmp_path, recorder, image=target)

    state = _run(job, image_sha256=hashlib.sha256(target).hexdigest(), operation="whole_image")

    assert state["status"] == "failed" and state["kernel_left_running"] is True
    assert "(12,) do not match the image" in state["detail"]
    assert state["verified"] == [10, 14]
    assert "reset" not in recorder.events
    owed = job.repair_owed()
    assert owed is not None and owed["whole_flash"], "so the repair may write sector 12"


@pytest.mark.parametrize("ending", ["written", "failed", "rehearsed", "refused"])
def test_a_flash_that_wrote_forgets_what_the_ecu_said_before(tmp_path: Path, ending: str) -> None:
    """The next flash takes its map and its ``confirm_ecu`` from that id. Dropped
    while the session is still held, so a poll cannot bring the old one back."""
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    if ending == "failed":
        recorder.ecu.corrupt[0x8200] = 0x5A
    volts = _kernel_signals(volts=11.1) if ending == "refused" else None
    job = _job(tmp_path, recorder, image=image, kernel_signals=volts)
    sha = hashlib.sha256(image).hexdigest()
    state = _run(job, image_sha256=sha, rehearsal=ending == "rehearsed")
    assert (state["status"] == "ok") is (ending in ("written", "rehearsed")), state["detail"]
    assert recorder.forgotten == ([True] if ending in ("written", "failed") else [])


# --- the backup: advised, never required --------------------------------------


def _backup(sha: str) -> dict[str, Any]:
    return {"sha256": sha, "label": "stock", "read_from_ecu": True, "added_at": "2026-12-28"}


@pytest.mark.parametrize("operation", ["active_calibration", "whole_image"])
def test_a_flash_with_no_backup_warns_and_goes_ahead(tmp_path: Path, operation: Any) -> None:
    """Operator, 2026-12-29: "warn the user that an existing backup should exist
    before running the flash", "but not block on it"."""
    if operation == "whole_image":
        current, target = _whole_image_pair()
    else:
        target = _edited_image()
        current = target[:0x8000] + bytes(0x400) + target[0x8400:]
    job = _job(tmp_path, Recorder(current), image=target, backup_for=lambda ecu, sha: None)
    (before,) = job.backup()["warnings"]
    assert ECU in before and "/control/rom/backup" in before and "not stop" in before
    assert all(c["ok"] for c in job.preconditions()), "a warning is not a refusal"

    state = _run(job, image_sha256=hashlib.sha256(target).hexdigest(), operation=operation)

    assert state["status"] == "ok", state["detail"]
    assert state["warnings"] == [before]
    sidecar = json.loads(next((tmp_path / "flash_jobs").glob("flash-*.json")).read_text())
    assert sidecar["warnings"] == [before] and sidecar["backup_sha256"] is None


def test_a_backup_in_the_library_is_named_and_is_never_the_image_itself(tmp_path: Path) -> None:
    current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    asked: list[tuple[str, str | None]] = []

    def backup_for(ecu: str, excluding: str | None) -> dict[str, Any]:
        asked.append((ecu, excluding))
        return _backup("c" * 64)

    job = _job(tmp_path, Recorder(current), image=target, backup_for=backup_for)
    state = _run(job, image_sha256=sha, operation="whole_image")
    assert state["status"] == "ok", state["detail"]
    assert state["backup_sha256"] == "c" * 64 and state["warnings"] == []
    assert asked == [(ECU, sha)]


def test_a_backup_lookup_that_fails_warns_too(tmp_path: Path) -> None:
    current, target = _whole_image_pair()

    def broken(ecu: str, excluding: str | None) -> dict[str, Any]:
        raise OSError("library unreadable")

    job = _job(tmp_path, Recorder(current), image=target, backup_for=broken)
    state = _run(job, image_sha256=hashlib.sha256(target).hexdigest(), operation="whole_image")
    assert state["status"] == "ok", state["detail"]
    assert "library unreadable" in state["warnings"][0]


def test_a_difference_in_the_boot_block_is_refused(tmp_path: Path) -> None:
    """The recipe protects sectors 0-7: the code that accepts a kernel upload
    sits behind them, so a failed write there has no way back."""
    current = stamp_checksums(bytes(populated_image()))
    target = bytearray(current)
    target[0] ^= 0xFF
    sha = hashlib.sha256(bytes(target)).hexdigest()
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=bytes(target))

    state = _run(job, image_sha256=sha, operation="whole_image")

    assert state["status"] == "failed", state["detail"]
    assert "protected erase sector 0" in state["detail"]
    assert not [e for e in recorder.events if e.startswith("erase:")]


def test_a_module_that_already_holds_the_image_is_refused(tmp_path: Path) -> None:
    image = stamp_checksums(bytes(populated_image()))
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


# --- found in review, 2026-12-29 --------------------------------------------


def test_a_confirmation_naming_another_ecu_is_refused(tmp_path: Path) -> None:
    """``confirm_ecu`` is compared with what the module reports. It used to be
    compared with itself, so any text at all passed."""
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image)
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest(), confirmed_ecu=BENCH_ECU)
    assert state["status"] == "failed"
    assert "does not name this ECU" in state["detail"]
    assert recorder.touched == []


@pytest.mark.parametrize("fails_on", [bytes([0xBC, 0x02]), b"\xbe\x03"])
def test_a_link_failure_after_the_erase_reports_the_kernel_left_running(
    tmp_path: Path, fails_on: bytes
) -> None:
    """A K-line timeout is not a ``KernelFlashError``, but once a block was
    erased it leaves the same unknown calibration, and must say so."""
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image)
    link = job._bring_up("kline", KERNEL)
    recorder.events.clear()
    send = link.xfer

    def xfer(payload: bytes, timeout: float = 0.8) -> bytes:
        if "erase:8" in recorder.events and payload.startswith(fails_on):
            raise KlineTimeoutError("no reply")
        return send(payload, timeout)

    link.xfer = xfer  # type: ignore[method-assign]
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert state["status"] == "failed"
    assert state["kernel_left_running"] is True
    assert state["blocks"] == [8]
    assert "reset" not in recorder.events


def _final_compare_says(monkeypatch: pytest.MonkeyPatch, answer: Callable[[], Any]) -> None:
    """Replace the compare after the last write, and no earlier one."""
    compare, write = ef.flash_difference, ef.FlashWriter.write_sector
    written: list[int] = []

    def writes(self: ef.FlashWriter, sector: ef.FlashSector) -> None:
        write(self, sector)
        written.append(sector.index)

    def compares(**kw: Any) -> ef.FlashDifference:
        return answer() if written else compare(**kw)

    monkeypatch.setattr(ef.FlashWriter, "write_sector", writes)
    monkeypatch.setattr(ef, "flash_difference", compares)


def test_a_link_failure_in_the_final_compare_reports_it_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image)

    def silent() -> Any:
        raise KlineTimeoutError("no reply")

    _final_compare_says(monkeypatch, silent)
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert state["kernel_left_running"] is True
    assert "could not be verified" in state["detail"]
    assert "reset" not in recorder.events


def test_an_image_whose_checksum_words_do_not_hold_is_refused(tmp_path: Path) -> None:
    image = bytearray(_edited_image())
    image[0x8300] ^= 0xFF
    recorder = Recorder(bytes(image))
    job = _job(tmp_path, recorder, image=bytes(image))
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert state["status"] == "failed"
    assert "checksum" in state["detail"]
    assert recorder.touched == []


def test_a_whole_image_flash_of_an_unclassified_layout_is_refused(tmp_path: Path) -> None:
    current, target = _whole_image_pair()
    selector = load_rom_map(PROFILE).map_selector
    assert selector is not None
    odd = bytearray(target)
    odd[selector.offset : selector.offset + 4] = b"\x00\x00\x12\x34"
    image = stamp_checksums(bytes(odd))
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=image, stored=[])
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest(), operation="whole_image")
    assert state["status"] == "failed"
    assert "no layout this map knows" in state["detail"]
    assert recorder.touched == []


def test_the_recorded_revision_names_the_written_images_calibration(tmp_path: Path) -> None:
    """After a conversion the daemon still holds the id it read before the
    flash, which names the program that was just replaced."""
    where = load_rom_map(PROFILE).calibration_id
    edited = bytearray(_edited_image())
    edited[where.offset : where.offset + where.length] = b"1ZS02C00000"
    image = stamp_checksums(bytes(edited))
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8200] = b"\x00" * 0x200
    revisions: list[TuneRevision] = []
    wear = FlashWearLedger(tmp_path / "wear.json")
    job = _job(tmp_path, recorder, image=image, revisions=revisions, wear=wear)
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest(), revision="conv-1")
    assert state["status"] == "ok", state["detail"]
    assert revisions[0].calibration_id == "1ZS02C00000"
    # Its erases are in the observed count, so the seed must leave it out.
    assert wear.noted_revisions() == {"conv-1, as recorded"}


# --- what each ending leaves the ECM running ---------------------------------


@pytest.mark.parametrize("cause", ["already_equal", "protected", "read_times_out"])
def test_every_whole_image_refusal_hands_the_ecm_back(tmp_path: Path, cause: str) -> None:
    """These refusals come after the kernel is up and before any erase. The ECM
    used to be left in the kernel, answering nothing, with nothing saying so."""
    current, target = _whole_image_pair()
    if cause == "already_equal":
        target = current
    elif cause == "protected":
        # Swapped words inside boot, so the checksums still hold.
        boot = bytearray(current)
        boot[0x100:0x104], boot[0x200:0x204] = b"\x01\x02\x03\x04", b"\x05\x06\x07\x08"
        current = stamp_checksums(bytes(boot))
        swapped = bytearray(current)
        swapped[0x100:0x104], swapped[0x200:0x204] = current[0x200:0x204], current[0x100:0x104]
        target = bytes(swapped)
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=target)
    if cause == "read_times_out":
        link = job._bring_up("kline", KERNEL)
        recorder.events.clear()
        send = link.xfer

        def xfer(payload: bytes, timeout: float = 0.8) -> bytes:
            if payload[:1] == b"\x23":
                raise KlineTimeoutError("no reply")
            return send(payload, timeout)

        link.xfer = xfer  # type: ignore[method-assign]

    state = _run(job, image_sha256=hashlib.sha256(target).hexdigest(), operation="whole_image")

    assert state["status"] == "failed"
    assert not any(e.startswith("erase") for e in recorder.events)
    assert recorder.events[-1] == "reset"
    assert state["kernel_left_running"] is False
    assert "told to restart" in state["detail"]


def test_a_refusal_before_the_entry_says_nothing_about_the_ecm(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image)
    state = _run(job, image_sha256="0" * 64)
    assert recorder.touched == []
    assert "key" not in state["detail"]


def test_a_restart_the_bus_cannot_carry_does_not_hide_the_refusal(tmp_path: Path) -> None:
    """python-can's errors are neither type ``reset_ecu`` treats as no answer."""
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image, kernel_signals=_kernel_signals(volts=11.1))
    link = job._bring_up("can", KERNEL)
    recorder.events.clear()
    send = link.xfer

    def xfer(payload: bytes, timeout: float = 0.8) -> bytes:
        if payload[:1] == b"\x11":
            raise OSError("network is down")
        return send(payload, timeout)

    link.xfer = xfer  # type: ignore[method-assign]
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert "11.10 V" in state["detail"]
    assert "cycle the key" in state["detail"]
    assert "told to restart" not in state["detail"]


def test_an_audit_failure_after_a_failed_write_still_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The warning comes from how far the run got, so an error raised while
    reporting the first error cannot turn it into "nothing was written"."""
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    recorder.ecu.corrupt[0x8200] = 0x5A
    job = _job(tmp_path, recorder, image=image)

    def unverified(*_args: object, **_kw: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(job, "_unverified", unverified)
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert state["kernel_left_running"] is True
    assert state["blocks"] == [8]
    assert "LEFT RUNNING" in state["detail"]
    assert "reset" not in recorder.events


@pytest.mark.parametrize("published", [True, False])
def test_an_ending_is_audited_once(tmp_path: Path, published: bool) -> None:
    """The daemon's publisher records the event itself; the bench's first attempt
    had two ``ecu_flash.finish`` rows, 0.1 ms apart (2026-12-29)."""
    current, target = _whole_image_pair()
    job = _job(tmp_path, Recorder(current), image=target, stored=[])
    if published:

        def publish(action: str, result: str, payload: dict[str, Any]) -> None:
            job._audit.record(action=action, result=result, payload=payload)

        job._publish = publish
    _run(job, image_sha256=hashlib.sha256(target).hexdigest(), operation="whole_image")
    actions = [json.loads(x)["action"] for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    for action in ("ecu_flash.preflight", "ecu_flash.finish"):
        assert actions.count(action) == 1, action


def test_a_failed_flash_ends_even_when_nothing_can_be_recorded(tmp_path: Path) -> None:
    """The hold's own audit row used to raise from the ending, so the job stayed
    "running" and no repair could start."""
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    recorder.ecu.corrupt[0x8200] = 0x5A
    job = _job(tmp_path, recorder, image=image)

    def full(*_args: object) -> None:
        raise OSError("disk full")

    job._publish = full
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert state["status"] == "failed" and state["kernel_left_running"] is True
    assert "LEFT RUNNING" in state["detail"]
    claims = tx_gate.snapshot()["ecm_session_claims"]
    assert "ecu_repair" in claims and "ecu_flash" not in claims


def _fail_mid_write(tmp_path: Path, recorder: Recorder, image: bytes) -> None:
    """One run that erases and then cannot verify, leaving the kernel up."""
    recorder.ecu.corrupt[0x8200] = 0x5A
    job = _job(tmp_path, recorder, image=image)
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert state["kernel_left_running"] is True
    recorder.ecu.corrupt.clear()
    recorder.events.clear()


@pytest.mark.parametrize("damage", [None, "{ not json"])
def test_a_later_refusal_never_restarts_onto_an_earlier_half_written_flash(
    tmp_path: Path, damage: str | None
) -> None:
    """The second run wrote nothing itself, but the ECU still holds what the
    first one left. A new job each time: a daemon restart must not forget."""
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    _fail_mid_write(tmp_path, recorder, image)
    if damage is not None:
        (tmp_path / "flash_jobs" / "unverified_write.json").write_text(damage)

    refused = _job(tmp_path, recorder, image=image, kernel_signals=_kernel_signals(volts=11.1))
    state = _run(refused, image_sha256=hashlib.sha256(image).hexdigest())

    assert "reset" not in recorder.events
    assert state["kernel_left_running"] is True
    assert "earlier flash was never verified" in state["detail"]


def test_a_verified_re_flash_clears_the_earlier_failure(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    _fail_mid_write(tmp_path, recorder, image)

    state = _run(
        _job(tmp_path, recorder, image=image), image_sha256=hashlib.sha256(image).hexdigest()
    )
    assert state["status"] == "ok", state["detail"]
    assert recorder.events[-1] == "reset"
    assert not (tmp_path / "flash_jobs" / "unverified_write.json").exists()


def test_a_re_flash_that_misses_a_sector_at_risk_does_not_restart(tmp_path: Path) -> None:
    """A conversion that died in sector 10 is not repaired by a calibration
    flash of sector 8, however well sector 8 verifies."""
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    marker = UnverifiedWrite(tmp_path / "flash_jobs")
    marker.mark((10, 8), image_sha256="a" * 64, at="2026-12-29T00:00:00+00:00", whole_flash=True)

    state = _run(
        _job(tmp_path, recorder, image=image), image_sha256=hashlib.sha256(image).hexdigest()
    )
    assert state["status"] == "failed"
    assert state["verified"] == [8]
    assert state["kernel_left_running"] is True
    assert "reset" not in recorder.events
    assert marker.at_risk() == frozenset({8, 10})


def test_a_verified_whole_image_flash_clears_every_sector(tmp_path: Path) -> None:
    """Its plan came from a compare of all of it, so what it left alone was equal."""
    current, target = _whole_image_pair()
    recorder = Recorder(current)
    marker = UnverifiedWrite(tmp_path / "flash_jobs")
    marker.mark((9,), image_sha256="a" * 64, at="2026-12-29T00:00:00+00:00", whole_flash=True)
    job = _job(tmp_path, recorder, image=target, stored=[])
    state = _run(job, image_sha256=hashlib.sha256(target).hexdigest(), operation="whole_image")
    assert state["status"] == "ok", state["detail"]
    assert recorder.events[-1] == "reset"
    assert marker.at_risk() == frozenset()


def test_a_marker_that_cannot_be_written_refuses_before_any_erase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400

    def full(*_args: object, **_kw: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(UnverifiedWrite, "mark", full)
    state = _run(
        _job(tmp_path, recorder, image=image), image_sha256=hashlib.sha256(image).hexdigest()
    )
    assert state["status"] == "failed"
    assert not any(e.startswith("erase") for e in recorder.events)
    assert recorder.events[-1] == "reset"


def test_a_full_compare_that_matches_clears_an_unverified_write(tmp_path: Path) -> None:
    """The earlier run wrote everything and lost the link verifying it."""
    current, _target = _whole_image_pair()
    recorder = Recorder(current)
    marker = UnverifiedWrite(tmp_path / "flash_jobs")
    marker.mark((8, 10), image_sha256="a" * 64, at="2026-12-29T00:00:00+00:00", whole_flash=True)
    job = _job(tmp_path, recorder, image=current, stored=[])
    state = _run(job, image_sha256=hashlib.sha256(current).hexdigest(), operation="whole_image")
    assert "already equals" in state["detail"]
    assert recorder.events[-1] == "reset"
    assert marker.at_risk() == frozenset()


@pytest.mark.parametrize("at_risk", [True, False])
def test_a_half_written_selector_sector_can_be_repaired(tmp_path: Path, at_risk: bool) -> None:
    """The selector is in sector 10, which a conversion erases: dying there
    leaves an ECU no layout matches. Only a known failed write excuses that."""
    _current, target = _whole_image_pair()
    start, end = erase_sectors()[10]
    half = bytearray(target)
    half[start : end + 1] = b"\xff" * (end + 1 - start)
    recorder = Recorder(bytes(half))
    if at_risk:
        UnverifiedWrite(tmp_path / "flash_jobs").mark(
            (10,), image_sha256="a" * 64, at="2026-12-29T00:00:00+00:00", whole_flash=True
        )
    job = _job(tmp_path, recorder, image=target, stored=[])
    state = _run(job, image_sha256=hashlib.sha256(target).hexdigest(), operation="whole_image")
    assert (state["status"] == "ok") is at_risk, state["detail"]
    assert (bytes(recorder.ecu.mem) == target) is at_risk
    assert recorder.events[-1] == "reset"


# --- the write gate, with an ECM that stops answering OBD -------------------


def test_a_kernel_that_stops_answering_between_blocks_stops_the_write(tmp_path: Path) -> None:
    """The kernel answering is the engine-off evidence, so losing it refuses the
    next block, and what was already erased keeps the ECM from a restart."""
    image = _patched_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    recorder.ecu.mem[0xE0000:0xE0400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image)
    link = job._bring_up("kline", KERNEL)
    recorder.events.clear()
    send = link.xfer
    asked = 0

    def xfer(payload: bytes, timeout: float = 0.8) -> bytes:
        nonlocal asked
        if payload == b"\x81" and "erase:15" in recorder.events:
            asked += 1
            raise KlineTimeoutError("no reply")
        return send(payload, timeout)

    link.xfer = xfer  # type: ignore[method-assign]
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert "did not answer" in state["detail"]
    assert "erase:8" not in recorder.events
    assert asked == 3  # one lost reply is not enough to stop a flash half-way
    assert state["kernel_left_running"] is True
    assert "reset" not in recorder.events


def test_the_age_of_the_engine_off_check_is_on_the_record(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    recorder.ecu.mem[0x8000:0x8400] = b"\x00" * 0x400
    job = _job(tmp_path, recorder, image=image)
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert state["status"] == "ok", state["detail"]
    assert state["engine_off_checked_at"]
    sidecar = json.loads(next((tmp_path / "flash_jobs").glob("flash-*.json")).read_text())
    assert sidecar["engine_off_checked_at"] == state["engine_off_checked_at"]
    entries = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    granted = next(e for e in entries if e["action"] == "nonvolatile_write.authorize")
    assert granted["result"] == "granted"
    assert granted["payload"]["pre_entry"]["age_seconds"] >= 0
    assert granted["payload"]["pre_entry"]["speed_rechecked"] is False


def test_another_holder_that_claims_after_the_preconditions_wins(tmp_path: Path) -> None:
    image = _edited_image()
    recorder = Recorder(image)
    job = _job(tmp_path, recorder, image=image)
    load = job._image_for

    def slow_load(sha: str) -> bytes:
        tx_gate.claim_ecm_session("rom_backup")
        return load(sha)

    job._image_for = slow_load
    state = _run(job, image_sha256=hashlib.sha256(image).hexdigest())
    assert "held by rom_backup" in state["detail"]
    assert not any(e.startswith("bringup") for e in recorder.events)
    assert not tx_gate.claim_held("ecu_flash")


# --- repairing a write that stopped part-way --------------------------------
#
# The operation exists because the alternative to a half-written module is not
# "no write" but "a module nothing can reach": a failed flash leaves the ECM in
# the RAM kernel or with an erased calibration, answering no OBD at all, which
# is exactly the evidence the ordinary gate needs. Operator decision 2026-12-29:
# a repair runs on an attested stationary vehicle with everything else still
# measured, and may erase past the wear budget rather than leave the module
# half-written.


def _image_ecu(image: bytes) -> str:
    """The calibration id the image carries.

    What a repair confirms its target by: the module may be too broken to
    report one, and this is the identity it will hold once the repair finishes.
    """
    found = read_calibration_id(image, load_rom_map(PROFILE))
    assert found is not None
    return found


def _marked(
    job: EcuFlashJob,
    tmp_path: Path,
    sha: str,
    sectors: tuple[int, ...],
    *,
    whole_flash: bool = True,
) -> None:
    """Leave the marker an interrupted write would have left."""
    UnverifiedWrite(tmp_path / "flash_jobs").mark(
        sectors, image_sha256=sha, at="2026-12-29T00:00Z", whole_flash=whole_flash
    )


def _described_pair() -> tuple[bytes, bytes]:
    """:func:`_whole_image_pair` carrying the calibration id the map names, as an
    image has to when nothing but the map vouches for it."""
    rom_map = load_rom_map(PROFILE)
    at, ours = rom_map.calibration_id.offset, rom_map.calibration_ids[0].encode()
    current, target = (
        stamp_checksums(image[:at] + ours + image[at + len(ours) :])
        for image in _whole_image_pair()
    )
    return current, target


def _unreadable_marker(tmp_path: Path) -> None:
    """A marker that says a write is unverified and nothing else."""
    directory = tmp_path / "flash_jobs"
    directory.mkdir(exist_ok=True)
    (directory / UnverifiedWrite.FILENAME).write_text("{")


def _changed(image: bytes, sector: int) -> bytes:
    """``image`` with the first bytes of ``sector`` different."""
    out = bytearray(image)
    start = erase_sectors()[sector][0]
    out[start : start + 16] = bytes(b ^ 0x5A for b in out[start : start + 16])
    return bytes(out)


def _repair(job: EcuFlashJob, image: bytes, **kw: Any) -> dict[str, Any]:
    return _run(
        job,
        image_sha256=hashlib.sha256(image).hexdigest(),
        operation="repair",
        confirmed_ecu=_image_ecu(image),
        stationary_attested_by="parked, key on",
        **kw,
    )


def _erased(recorder: Recorder) -> list[str]:
    return [e for e in recorder.events if e.startswith("erase:")]


def _half_written(target: bytes, sectors: tuple[int, ...]) -> bytes:
    """``target`` with ``sectors`` erased to 0xFF: a write that died mid-way."""
    rom_map = load_rom_map(PROFILE)
    out = bytearray(target)
    for sector in rom_map.erase_sectors:
        if sector.index in sectors:
            out[sector.start : sector.end + 1] = b"\xff" * (sector.end + 1 - sector.start)
    return bytes(out)


def test_a_repair_finishes_the_sectors_the_failed_write_left_erased(tmp_path: Path) -> None:
    _current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    erased = _half_written(target, (8,))
    recorder = Recorder(erased)
    job = _job(tmp_path, recorder, image=target)
    _marked(job, tmp_path, sha, (8, 9))

    state = _run(
        job,
        image_sha256=sha,
        operation="repair",
        confirmed_ecu=_image_ecu(target),
        stationary_attested_by="I am standing at the truck, key on, parked in the driveway",
    )

    assert state["status"] == "ok", state["detail"]
    assert bytes(recorder.ecu.mem) == target, "the module holds the image it was being given"
    assert not (tmp_path / "flash_jobs" / UnverifiedWrite.FILENAME).exists()


def test_a_repair_runs_on_a_module_that_never_answered_obd(tmp_path: Path) -> None:
    """The case the operation is for: the ECM is silent from the first read, so
    nothing measures rpm, speed or a calibration id. The peer review asked for
    this one by name."""
    _current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    recorder = Recorder(_half_written(target, (8,)))
    job = _job(
        tmp_path,
        recorder,
        image=target,
        signals=_kernel_signals(),  # silent before bring-up too, not only after
        vehicle=VehicleReading(
            state="no_data", rpm=None, broadcast_rpm=None, watch_unavailable=None
        ),
    )
    _marked(job, tmp_path, sha, (8,))

    state = _run(
        job,
        image_sha256=sha,
        operation="repair",
        confirmed_ecu=_image_ecu(target),
        stationary_attested_by="parked, key on",
    )

    assert state["status"] == "ok", state["detail"]
    assert bytes(recorder.ecu.mem) == target


def test_a_repair_whose_flash_already_matches_erases_nothing(tmp_path: Path) -> None:
    """The failed run wrote every block and only failed to read them back."""
    _current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    recorder = Recorder(target)
    job = _job(tmp_path, recorder, image=target)
    _marked(job, tmp_path, sha, (8, 9))

    state = _repair(job, target)

    assert state["status"] == "ok", state["detail"]
    assert "already equals the image" in state["detail"]
    assert not any(e.startswith("erase:") for e in recorder.events), recorder.events
    assert recorder.events.count("reset") == 1
    assert not (tmp_path / "flash_jobs" / UnverifiedWrite.FILENAME).exists()


def test_a_repair_needs_a_write_to_repair(tmp_path: Path) -> None:
    _current, target = _whole_image_pair()
    job = _job(tmp_path, Recorder(target), image=target)

    with pytest.raises(FlashRefusedError, match="nothing to repair"):
        _run(
            job,
            image_sha256=hashlib.sha256(target).hexdigest(),
            operation="repair",
            stationary_attested_by="parked, key on",
        )


def test_a_repair_needs_the_operator_to_state_the_vehicle_is_stationary(tmp_path: Path) -> None:
    _current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    job = _job(tmp_path, Recorder(_half_written(target, (8,))), image=target)
    _marked(job, tmp_path, sha, (8,))

    with pytest.raises(FlashRefusedError, match="stationary"):
        _run(job, image_sha256=sha, operation="repair")


def test_a_repair_refuses_an_image_the_failed_write_was_not_writing(tmp_path: Path) -> None:
    """Otherwise a repair is a conversion wearing a repair's permissions."""
    _current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    job = _job(tmp_path, Recorder(_half_written(target, (8,))), image=target)
    _marked(job, tmp_path, "f" * 64, (8,))

    state = _run(job, image_sha256=sha, operation="repair", stationary_attested_by="parked, key on")

    assert state["status"] == "failed"
    assert "finishes the write that failed" in state["detail"]


def test_an_ordinary_flash_cannot_spend_attested_evidence(tmp_path: Path) -> None:
    """The whole point of the separate evidence: typing a sentence must not
    stand in for the engine-off check on a write that could have measured it."""
    _current, target = _whole_image_pair()
    with pytest.raises(FlashRefusedError, match="only accepted by a repair"):
        _run(
            _job(tmp_path, Recorder(target), image=target, stored=[]),
            image_sha256=hashlib.sha256(target).hexdigest(),
            operation="whole_image",
            stationary_attested_by="parked, key on",
        )


def test_a_repair_erases_past_the_wear_budget_rather_than_leave_it_half_written(
    tmp_path: Path,
) -> None:
    _current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    ledger = FlashWearLedger(tmp_path / "wear.json", budget=1)
    for _ in range(3):
        ledger.record_erase(8, image_sha256=sha)
    recorder = Recorder(_half_written(target, (8,)))
    job = _job(tmp_path, recorder, image=target, wear=ledger)
    _marked(job, tmp_path, sha, (8,))

    state = _run(
        job,
        image_sha256=sha,
        operation="repair",
        confirmed_ecu=_image_ecu(target),
        stationary_attested_by="parked, key on",
    )

    assert state["status"] == "ok", state["detail"]
    assert "past their budget" in state["detail"]
    assert bytes(recorder.ecu.mem) == target


def test_a_repair_goes_ahead_without_a_readable_wear_ledger(tmp_path: Path) -> None:
    """Refusing would leave the ECM half-written over a counter. The file stays as
    it was, so the next ordinary flash is still refused."""
    _current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    path = tmp_path / "wear.json"
    path.write_text("{ torn")
    recorder = Recorder(_half_written(target, (8,)))
    job = _job(tmp_path, recorder, image=target, wear=FlashWearLedger(path))
    _marked(job, tmp_path, sha, (8,))

    state = _run(
        job,
        image_sha256=sha,
        operation="repair",
        confirmed_ecu=_image_ecu(target),
        stationary_attested_by="parked, key on",
    )

    assert state["status"] == "ok", state["detail"]
    assert "could not be counted" in state["detail"]
    assert bytes(recorder.ecu.mem) == target
    assert path.read_text() == "{ torn"


def test_an_ordinary_flash_still_refuses_an_exhausted_sector(tmp_path: Path) -> None:
    """The override is the repair's alone."""
    _current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    ledger = FlashWearLedger(tmp_path / "wear.json", budget=1)
    for _ in range(3):
        ledger.record_erase(8, image_sha256=sha)
    job = _job(tmp_path, Recorder(_current), image=target, wear=ledger, stored=[])

    # Refused at the precondition, before the thread even starts: earlier than
    # the repair's override, which runs once the plan is known.
    with pytest.raises(FlashRefusedError, match="erase budget reached"):
        _run(job, image_sha256=sha, operation="whole_image")


def test_repairing_a_calibration_flash_leaves_the_program_sectors_alone(tmp_path: Path) -> None:
    """A calibration flash owns its own sectors and never looks at the rest. A
    program sector that differs from the image differed before it ran, so
    rewriting it would be a conversion nobody asked for."""
    _current, target = _whole_image_pair()
    recorder = Recorder(_changed(_half_written(target, (8,)), 10))
    job = _job(tmp_path, recorder, image=target)
    _marked(job, tmp_path, hashlib.sha256(target).hexdigest(), (8,), whole_flash=False)

    state = _repair(job, target)

    assert state["status"] == "ok", state["detail"]
    assert _erased(recorder) == ["erase:8"]
    assert "(10,) also differ" in state["detail"]
    assert not (tmp_path / "flash_jobs" / UnverifiedWrite.FILENAME).exists()


def test_a_boot_difference_does_not_stop_a_calibration_flash_being_repaired(tmp_path: Path) -> None:
    """The failed flash never looked at boot, so refusing over it now would
    leave the calibration sector erased for good."""
    _current, target = _whole_image_pair()
    recorder = Recorder(_changed(_half_written(target, (8,)), 2))
    job = _job(tmp_path, recorder, image=target)
    _marked(job, tmp_path, hashlib.sha256(target).hexdigest(), (8,), whole_flash=False)

    state = _repair(job, target)

    assert state["status"] == "ok", state["detail"]
    assert _erased(recorder) == ["erase:8"]


def test_repairing_a_whole_image_flash_still_refuses_a_boot_difference(tmp_path: Path) -> None:
    _current, target = _whole_image_pair()
    recorder = Recorder(_changed(_half_written(target, (8,)), 2))
    job = _job(tmp_path, recorder, image=target)
    _marked(job, tmp_path, hashlib.sha256(target).hexdigest(), (8,))

    state = _repair(job, target)

    assert state["status"] == "failed"
    assert "protected" in state["detail"]
    assert _erased(recorder) == []


def test_the_marker_remembers_a_whole_image_flash_under_a_later_calibration_one(
    tmp_path: Path,
) -> None:
    marker = UnverifiedWrite(tmp_path)
    marker.mark((9, 10), image_sha256="a" * 64, at="t", whole_flash=True)
    marker.mark((8,), image_sha256="b" * 64, at="t", whole_flash=False)
    assert marker.repair_scope() is None

    calibration_only = UnverifiedWrite(tmp_path / "other")
    calibration_only.mark((8, 15), image_sha256="a" * 64, at="t", whole_flash=False)
    assert calibration_only.repair_scope() == frozenset({8, 15})


def test_a_failed_flash_says_which_kind_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker a real run writes, not one a test wrote for it."""
    current, target = _whole_image_pair()
    wrong = ef.FlashDifference(sectors=frozenset({8}))
    for operation, scope in (("whole_image", None), ("active_calibration", frozenset({8}))):
        directory = tmp_path / operation
        directory.mkdir()
        job = _job(directory, Recorder(current), image=target, stored=[])
        with monkeypatch.context() as broken:
            _final_compare_says(broken, lambda: wrong)
            state = _run(job, image_sha256=hashlib.sha256(target).hexdigest(), operation=operation)
        assert state["kernel_left_running"], state["detail"]
        assert UnverifiedWrite(directory / "flash_jobs").repair_scope() == scope


def test_a_hand_named_image_of_unknown_layout_is_refused(tmp_path: Path) -> None:
    """A half-written *module* reads as unclassified and is still repaired. An
    unclassified *image* never gets written."""
    current, target = _described_pair()
    selector = load_rom_map(PROFILE).map_selector
    assert selector is not None
    strange = bytearray(target)
    strange[selector.offset : selector.offset + 4] = b"\xde\xad\xbe\xef"
    image = stamp_checksums(bytes(strange))
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=image, stored=[])
    _unreadable_marker(tmp_path)

    state = _repair(job, image)

    assert state["status"] == "failed"
    assert "the image reads a selector" in state["detail"]
    assert _erased(recorder) == []
    assert "reset" not in recorder.events


def test_a_hand_named_image_no_map_describes_is_refused(tmp_path: Path) -> None:
    current, target = _described_pair()
    ours = _image_ecu(target).encode()
    at = target.index(ours)
    image = stamp_checksums(target[:at] + b"9" * len(ours) + target[at + len(ours) :])
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=image, stored=[])
    _unreadable_marker(tmp_path)

    state = _repair(job, image)

    assert state["status"] == "failed"
    assert "no ROM map on this install describes" in state["detail"]
    assert not any(e.startswith("bringup:") for e in recorder.events)


def test_a_repair_with_no_record_keeps_the_way_back_first(tmp_path: Path) -> None:
    """The one repair that can reach program sectors nothing was recorded for."""
    current, target = _described_pair()
    stored: list[bytes] = []
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=target, stored=stored)
    _unreadable_marker(tmp_path)

    state = _repair(job, target)

    assert state["status"] == "ok", state["detail"]
    assert stored == [current]
    assert hashlib.sha256(current).hexdigest() in state["detail"]


def test_a_repair_with_no_record_refuses_when_the_way_back_cannot_be_kept(tmp_path: Path) -> None:
    current, target = _described_pair()
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=target, stored=[], store_fails=True)
    _unreadable_marker(tmp_path)

    state = _repair(job, target)

    assert state["status"] == "failed"
    assert "the library is full" in state["detail"]
    assert _erased(recorder) == []


def test_a_repair_that_finds_everything_written_still_records_the_revision(tmp_path: Path) -> None:
    """The run that wrote it stopped before it could, so the tune on the ECU
    would otherwise be missing from the history."""
    _current, target = _whole_image_pair()
    revisions: list[TuneRevision] = []
    job = _job(tmp_path, Recorder(target), image=target, revisions=revisions)
    _marked(job, tmp_path, hashlib.sha256(target).hexdigest(), (8, 9))

    state = _repair(job, target, revision="R-1")

    assert state["status"] == "ok", state["detail"]
    assert [r.revision for r in revisions] == ["R-1"]


def test_a_failed_flash_holds_the_ecm_without_saying_a_flash_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``restart_canary.sh`` and the updater read the ``ecu_flash`` claim as a
    flash in progress and refuse, ``--force`` included. Holding it after a
    failure would refuse every restart and update until the repair succeeded."""
    from src.control.updater import active_work

    current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=target, stored=[])
    with monkeypatch.context() as broken:
        _final_compare_says(broken, lambda: ef.FlashDifference(sectors=frozenset({10})))
        state = _run(job, image_sha256=sha, operation="whole_image")

    assert state["kernel_left_running"], state["detail"]
    assert "operation: repair" in state["detail"]
    assert not tx_gate.claim_held(HOLDER)
    assert not any("flash" in blocker for blocker in active_work())
    assert tx_gate.claim_held(REPAIR_HOLDER) and tx_gate.is_passive()
    owed = job.repair_owed()
    assert owed is not None and owed["image_sha256"] == sha and owed["whole_flash"]

    repaired = _repair(job, target)

    assert repaired["status"] == "ok", repaired["detail"]
    assert not tx_gate.is_passive(), "polling resumes once the module is whole"
    assert job.repair_owed() is None


def test_a_repair_refused_before_entry_does_not_claim_to_hold_the_session(tmp_path: Path) -> None:
    _current, target = _whole_image_pair()
    job = _job(tmp_path, Recorder(target), image=target)
    _marked(job, tmp_path, "f" * 64, (8,))

    state = _repair(job, target)

    assert state["status"] == "failed"
    assert not tx_gate.is_passive()
    assert "ecm_session_held" not in (tmp_path / "audit.jsonl").read_text()


# --- the rehearsal: everything a flash does, up to the first erase -----------


@pytest.mark.parametrize("operation", ["active_calibration", "whole_image"])
def test_a_rehearsal_runs_every_step_and_writes_nothing(tmp_path: Path, operation: Any) -> None:
    current, target = _whole_image_pair()
    if operation == "active_calibration":
        target = _edited_image()
        current = target[:0x8000] + bytes(0x400) + target[0x8400:]
    recorder = Recorder(current)
    before = bytes(recorder.ecu.mem)
    revisions: list[TuneRevision] = []
    stored: list[bytes] = []
    wear = FlashWearLedger(tmp_path / "wear.json")
    restarted: list[str] = []
    job = _job(
        tmp_path,
        recorder,
        image=target,
        revisions=revisions,
        stored=stored,
        wear=wear,
        restarted=restarted,
    )

    state = _run(
        job,
        image_sha256=hashlib.sha256(target).hexdigest(),
        operation=operation,
        revision="never",
        rehearsal=True,
    )

    assert state["status"] == "ok", state["detail"]
    assert "nothing was written" in state["detail"] and state["rehearsal"] is True
    assert state["blocks"] and state["verified"] == []
    assert any(e.startswith("bringup:") for e in recorder.events)
    assert recorder.events[-1] == "reset" and recorder.events.count("reset") == 1
    assert _erased(recorder) == [] and bytes(recorder.ecu.mem) == before
    # Nothing that only a write leaves behind.
    assert revisions == [] and wear.snapshot()["sectors"] == []
    assert not (tmp_path / "flash_jobs" / UnverifiedWrite.FILENAME).exists()
    assert stored == []
    assert len(restarted) == 1  # it ran the kernel all the same
    sidecar = json.loads(next((tmp_path / "flash_jobs").glob("flash-*.json")).read_text())
    assert sidecar["rehearsal"] is True
    assert set(sidecar["phase_seconds"]) == {"bringup", "plan"}
    actions = [json.loads(x)["action"] for x in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert "nonvolatile_write.rehearse" in actions
    assert "nonvolatile_write.authorize" not in actions
    assert "ecu_flash" not in tx_gate.snapshot()["ecm_session_claims"]


def test_a_rehearsal_refuses_what_the_flash_would(tmp_path: Path) -> None:
    """A battery that sags while the kernel runs is only seen after the entry."""
    current, target = _whole_image_pair()
    recorder = Recorder(current)
    job = _job(
        tmp_path, recorder, image=target, stored=[], kernel_signals=_kernel_signals(volts=11.1)
    )
    state = _run(
        job,
        image_sha256=hashlib.sha256(target).hexdigest(),
        operation="whole_image",
        rehearsal=True,
    )
    assert state["status"] == "failed" and "11.10 V" in state["detail"]
    assert _erased(recorder) == [] and recorder.events.count("reset") == 1


def test_a_rehearsal_never_restarts_onto_an_unverified_write(tmp_path: Path) -> None:
    current, target = _whole_image_pair()
    sha = hashlib.sha256(target).hexdigest()
    recorder = Recorder(current)
    job = _job(tmp_path, recorder, image=target, stored=[])
    _marked(job, tmp_path, sha, (8, 9))
    with pytest.raises(FlashRefusedError, match="rehearsal ends by restarting"):
        _run(job, image_sha256=sha, operation="whole_image", rehearsal=True)
    with pytest.raises(FlashRefusedError, match="rehearsal ends by restarting"):
        _repair(job, target, rehearsal=True)
    assert recorder.touched == []
