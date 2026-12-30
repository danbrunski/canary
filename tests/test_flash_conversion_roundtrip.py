"""The bench round trip: an UpRev tune onto the stock bench ECM, then back
(W10.E).

This is the operator's stated goal, run end to end through the job against the
module's *real* flash bytes -- the 2026-12-28 read of canary-0750 -- and a real
tuning ROM decoded from its Osiris container. The ECU is a fake; everything
else is production code and real images.

What it proves before any hardware is touched:

* which erase sectors a conversion writes, and that boot is not among them;
* that the plan comes from comparing the module's live flash, so nothing is read
  out of it or stored on the way;
* that reverting is the same operation with the backup as its target, and lands
  the module back on the bytes it started from;
* that the map resolved for the module follows the calibration it reports, so
  the ECM is read through the bench map before the conversion and the truck's
  after it.

Skipped where the operator's files are not on the machine, like every other
test over real ROMs.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from src.analysis.canary_program import (
    CANARY_PROGRAM_FILE,
    build_image,
    load_canary_program,
    with_receiver,
)
from src.analysis.ecm_receiver import load_receiver_code
from src.analysis.ram_tables import RAM_TABLES_FILE, load_ram_tables
from src.analysis.rom_map import RomMap, load_rom_map
from src.collection import tx_gate
from src.config import EcuFlashConfig, NonvolatileWriteConfig
from src.control import ecu_flash as ef
from src.control.audit import ControlAuditLogger
from src.control.ecu_flash_job import EcuFlashJob
from src.control.rom_flash_recipe import FlashRecipe, load_flash_recipe
from src.control.rom_library import RomLibrary
from src.paths import DATA_DIR, REPO_ROOT
from src.vehicle.platforms import vehicle_data_file
from tests.ecu_flash_builders import (
    KERNEL,
    KERNEL_SHA,
    FakeEcu,
    FakeLink,
    erase_sectors,
    kernel_signals,
    signals,
    vehicle_reading,
)
from tests.kline_builders import PROFILE as KLINE
from tests.rom_fixtures import PROFILE, bench_conversion_tune, bench_ecu_image

#: The bench ECU's own profile: slugify(VIN), what the bench Pi registers.
BENCH_PROFILE = DATA_DIR / "5n1an08w28c539868"
BENCH_CALIBRATION = "1ZS02C00000"
TRUCK_CALIBRATION = "1ZS44A00000"

#: Which sectors differ between the two real images: measured on the laptop
#: 2026-12-29, and the point of the whole exercise -- the other ten are
#: identical and are never erased.
DIFFERING_SECTORS = {8, 9, 10, 11, 14, 15}
#: The order the plan writes them in: ascending address, with the sector
#: holding the checksum words (8) last, so a conversion interrupted part-way
#: leaves an image whose checksum does not match its contents rather than one
#: that claims to be valid and is not.
EXPECTED_SECTORS = [9, 10, 11, 14, 15, 8]
BOOT_SECTORS = range(8)


@pytest.fixture(autouse=True)
def _clean_gate() -> Any:
    tx_gate.reset_ecm_session_claims()
    yield
    tx_gate.reset_ecm_session_claims()


def _images() -> tuple[bytes, bytes]:
    stock, tune = bench_ecu_image(), bench_conversion_tune()
    if stock is None or tune is None:
        pytest.skip("the operator's bench read / tuning ROM are not on this machine")
    return stock, tune


def _recipe() -> FlashRecipe:
    found = vehicle_data_file(PROFILE, "rom_flash.yaml", make="Nissan", model="Xterra", year=2008)
    return load_flash_recipe(found.path, None)


class _Library:
    """The ROM library, reduced to what a flash needs: look an image up by its
    sha256, and keep one the ECU handed back."""

    def __init__(self, *images: bytes) -> None:
        self.by_sha = {hashlib.sha256(i).hexdigest(): i for i in images}
        self.stored: list[str] = []

    def image(self, sha: str) -> bytes:
        return self.by_sha[sha]

    def store(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        self.by_sha[sha] = data
        self.stored.append(sha)
        return sha


def _job(
    tmp_path: Path,
    library: _Library,
    link: ef.KernelLink,
    rom_map: Callable[[], RomMap],
    calibration_id: Callable[[], str],
) -> EcuFlashJob:
    kernel = tmp_path / "npk.bin"
    if not kernel.exists():
        kernel.write_bytes(KERNEL)
    in_kernel = False

    def bring_up(_transport: str, _kernel_bytes: bytes) -> ef.KernelLink:
        nonlocal in_kernel
        in_kernel = True  # from here the ECM answers no OBD, as on a vehicle
        return link

    return EcuFlashJob(
        recipe=_recipe,
        rom_map=rom_map,
        kline_profile=lambda: KLINE,
        map_for_image=lambda _image: rom_map(),
        image_for=library.image,
        flash_config=EcuFlashConfig(
            kernel_path=kernel, kernel_sha256=KERNEL_SHA, transport="kline"
        ),
        policy=NonvolatileWriteConfig(),
        audit=ControlAuditLogger(tmp_path / "audit.jsonl"),
        bring_up=bring_up,
        signals=lambda: kernel_signals() if in_kernel else signals(),
        vehicle=vehicle_reading,
        capture_active=lambda: None,
        ecu_calibration_id=calibration_id,
        forget_calibration=lambda: None,
        sidecar_dir=tmp_path / "flash_jobs",
        store_image=library.store,
    )


def _same[T](value: T) -> T:
    return value


def _flash(job: EcuFlashJob, sha: str, ecu: str) -> dict[str, Any]:
    job.start(
        image_sha256=sha,
        operator_confirmed_image_sha256=sha,
        operator_confirmed_ecu=ecu,
        operation="whole_image",
    )
    assert job.wait(300.0), "the flash did not finish"
    return job.state()


def test_a_tune_goes_onto_the_stock_bench_ecm_and_the_module_comes_back(
    tmp_path: Path,
) -> None:
    stock, tune = _images()
    stock_sha = hashlib.sha256(stock).hexdigest()
    tune_sha = hashlib.sha256(tune).hexdigest()
    library = _Library(stock, tune)
    ecu = FakeEcu(stock, erase_sectors())
    link = FakeLink(ecu)

    # --- out: the bench ECM takes the truck's program -----------------------
    # Read through the map that describes the module as it is now.
    out = _flash(
        _job(
            tmp_path,
            library,
            link,
            lambda: load_rom_map(BENCH_PROFILE),
            lambda: BENCH_CALIBRATION,
        ),
        tune_sha,
        BENCH_CALIBRATION,
    )

    assert out["status"] == "ok", out["detail"]
    assert out["verified"] == EXPECTED_SECTORS
    assert set(out["verified"]) == DIFFERING_SECTORS
    assert bytes(ecu.mem) == tune, "the module holds the tune byte for byte"

    # --- back: the same operation, with the backup as its target ------------
    # The module now reports the truck's calibration, so the truck's map is the
    # one that describes it: map_for_calibration is why this works at all.
    back = _flash(
        _job(
            tmp_path,
            library,
            link,
            lambda: load_rom_map(PROFILE),
            lambda: TRUCK_CALIBRATION,
        ),
        stock_sha,
        TRUCK_CALIBRATION,
    )

    assert back["status"] == "ok", back["detail"]
    assert back["verified"] == EXPECTED_SECTORS
    assert bytes(ecu.mem) == stock, "the module is back on the bytes it started from"
    assert hashlib.sha256(bytes(ecu.mem)).hexdigest() == stock_sha
    assert library.stored == []


def test_canarys_own_rom_goes_onto_the_bench_ecm_and_the_factory_one_goes_back(
    tmp_path: Path,
) -> None:
    """W12: the same operation with our ROM. The maps come from the ROM library by the id
    the module reports, as they do on the Pi, because the way back depends on it: once our
    ROM is on, the module reports an id only our map names."""
    stock, tune = _images()
    platform = DATA_DIR / "platforms" / "nissan-xterra-n50"
    truck_map = load_rom_map(PROFILE)
    recipe = load_canary_program(platform / CANARY_PROGRAM_FILE)
    ours = with_receiver(
        build_image(stock, tune, recipe, truck_map.checksums).image,
        recipe,
        truck_map.checksums,
        limits=load_ram_tables(platform / RAM_TABLES_FILE, truck_map),
        rom_map=truck_map,
        code=load_receiver_code(REPO_ROOT / "firmware" / "ecm-ram-tables"),
    )
    shas = {image: hashlib.sha256(image).hexdigest() for image in (stock, ours)}
    maps = RomLibrary(
        tmp_path / "library",
        profile_dir=BENCH_PROFILE,
        registry=lambda: None,
        map_lookup="calibration_id",
    )
    library, ecu = _Library(stock, ours), FakeEcu(stock, erase_sectors())
    written = {}
    for calibration, image in ((BENCH_CALIBRATION, ours), ("1ZS44ACAN01", stock)):
        described = maps.map_for_calibration(calibration)
        assert described.reason is None, described.reason
        rom_map = described.rom_map
        assert rom_map is not None
        job = _job(
            tmp_path, library, FakeLink(ecu), partial(_same, rom_map), partial(_same, calibration)
        )
        state = _flash(job, shas[image], calibration)
        assert state["status"] == "ok", state["detail"]
        assert bytes(ecu.mem) == image
        written[calibration] = state["verified"]
    # The calibration last, both ways, and nothing in boot or UpRev's slot sector.
    assert written[BENCH_CALIBRATION] == written["1ZS44ACAN01"]
    assert written[BENCH_CALIBRATION][-1] == 8
    assert not set(written[BENCH_CALIBRATION]) & {*BOOT_SECTORS, 15}


def test_the_round_trip_never_erases_the_boot_block(tmp_path: Path) -> None:
    """The measurement that makes this safe to offer at all. Checked on the
    wire, not only in the plan: no npkern erase command names a boot sector."""
    stock, tune = _images()
    library = _Library(stock, tune)
    ecu = FakeEcu(stock, erase_sectors())
    erased: list[int] = []

    class Watched(FakeLink):
        def xfer(self, payload: bytes, timeout: float = 0.8) -> bytes:
            if payload[:2] == bytes([0xBC, 0x01]):
                erased.append(payload[2])
            return super().xfer(payload, timeout)

    link = Watched(ecu)
    state = _flash(
        _job(
            tmp_path,
            library,
            link,
            lambda: load_rom_map(BENCH_PROFILE),
            lambda: BENCH_CALIBRATION,
        ),
        hashlib.sha256(tune).hexdigest(),
        BENCH_CALIBRATION,
    )

    assert state["status"] == "ok", state["detail"]
    assert erased == EXPECTED_SECTORS
    assert not set(erased) & set(BOOT_SECTORS)
    assert bytes(ecu.mem[:0x8000]) == stock[:0x8000], "boot is untouched byte for byte"


def test_the_bench_map_and_the_truck_map_disagree_about_the_live_table(
    tmp_path: Path,
) -> None:
    """Why two maps, and not one with both calibration ids listed. The bench
    reads its fuel targets from the block-8 calibration copy and the truck from
    a block-15 map slot, so the same map cannot be right for both -- which is
    what made "flash a truck ROM onto the bench" the wrong shape of the task
    until the conversion existed."""
    stock, _tune = _images()
    bench_map = load_rom_map(BENCH_PROFILE)
    truck_map = load_rom_map(PROFILE)

    assert bench_map.calibration_ids == [BENCH_CALIBRATION]
    assert truck_map.calibration_ids == [TRUCK_CALIBRATION]
    assert bench_map.map_slots is None
    assert truck_map.map_slots is not None

    selector = bench_map.map_selector
    assert selector is not None
    live = int.from_bytes(stock[selector.offset : selector.offset + 4], "big")
    assert live == selector.stock_pointer
    # Both maps read the same address and agree on what the two values mean, so
    # a module converted from one program to the other is still classified.
    truck_selector = truck_map.map_selector
    assert truck_selector is not None
    assert truck_selector.offset == selector.offset
    assert truck_selector.stock_pointer == selector.stock_pointer
    assert truck_selector.patched_pointer == selector.patched_pointer
    assert truck_selector.canary_pointer == selector.canary_pointer
