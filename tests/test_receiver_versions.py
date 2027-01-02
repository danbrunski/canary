"""One CANary, and an ECM with either version of its receiver (W12.F8 step 2).

The truck runs version 2 and takes its updates from ``main``, which also knows version 3. So
the daemon's own choice of program is what is under test, by the id the ECM reports.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from src.analysis import ram_tables as rt
from src.analysis.canary_program import program_files_under
from src.collection import tuning_profile
from src.config import CanaryConfig
from src.control import ram_table_job as rj
from src.control.canary_rom import _recipe
from src.control.ram_table_job import VehicleTables
from src.control.rom_library import RomLibrary
from src.dashboard.routes import ram_tables as routes
from src.paths import DATA_DIR
from tests.configs import daemon_test_config
from tests.flow_builders import CODE3, GAIN_AT, V3, base_image3, patched3
from tests.ram_table_truck_builders import IMAGE, Truck, free_ecm
from tests.receiver_builders import CALIBRATION_ID, CODE, HOMES, RECIPE, Ecm

IDS = {2: "1ZS44ACAN01", 3: "1ZS44ACAN03"}


def reporting(image: bytes, calibration: str) -> bytes:
    out = bytearray(image)
    out[CALIBRATION_ID.start : CALIBRATION_ID.stop] = calibration.encode()
    return bytes(out)


IMAGES = {2: IMAGE, 3: reporting(patched3(base_image3()), IDS[3])}
CODES = {2: CODE, 3: CODE3}
GAIN_HOME = V3.homes["flow_correction_gain"][0]


def tuned(image: bytes, *, gain: int = 0) -> bytes:
    """``image`` with one fuel target raised, and version 3's gain."""
    out = bytearray(image)
    out[HOMES["fuel_targets"][0] + 5] += 3
    if gain:
        out[GAIN_HOME : GAIN_HOME + 2] = gain.to_bytes(2, "big")
    return bytes(out)


@pytest.fixture(autouse=True)
def _free_ecm() -> Iterator[None]:
    free_ecm()
    yield
    free_ecm()


class Daemon:
    """What a running daemon keeps: its config, its library, and whichever ECM is on the bus."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root, self.patch, self.met = root, monkeypatch, 0
        self.config: CanaryConfig = daemon_test_config(root)
        vehicle = self.config.vehicle
        vehicle.make, vehicle.model, vehicle.year = "Nissan", "Xterra", 2008
        profile = DATA_DIR / "nissan-xterra-2008"
        self.config.daemon.afr_calibration = profile / "afr_calibration.yaml"
        self.library = RomLibrary(root / "roms", profile_dir=profile, registry=lambda: None)

    def meets(self, version: int, reports: str | None = None) -> Truck:
        reported = reports or IDS[version]
        self.patch.setattr(
            tuning_profile, "calibration_snapshot", lambda: {"ecu_calibration_id": reported}
        )
        vehicle: Callable[[], VehicleTables] = lambda: routes.vehicle_tables(  # noqa: E731
            self.config, self.library
        )
        self.met += 1
        root = self.root / f"ecm-{self.met}"
        (root / "a").mkdir(parents=True)
        image = IMAGES[version]
        truck = Truck(
            root,
            ecm=Ecm(image, CODES[version]),
            library={"1" * 64: tuned(image, gain=512 if version == 3 else 0)},
            vehicle=vehicle,
        )
        self.patch.setattr(routes, "bus_factory", lambda _can: truck.bus)
        self.patch.setattr(rj, "_now", lambda: truck.now.isoformat())
        return truck


@pytest.fixture
def daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Daemon:
    return Daemon(tmp_path, monkeypatch)


def test_one_daemon_reads_changes_and_reloads_either_version(daemon: Daemon) -> None:
    for version in (2, 3, 2):  # and back: nothing of the one is left over for the other
        truck = daemon.meets(version)
        image, sha = IMAGES[version], "1" * 64
        truck.run(1)
        truck.job.start_read()
        truck.job.join(10)
        state = truck.job.state()
        assert (state["last"]["outcome"], state["other_receiver"]) == ("read", False), version
        assert state["tables"]["runs_flashed_table"]
        # Only version 3 has the gain, and its tables say so.
        preview = truck.job.preview(sha)
        assert ("flow_correction_gain" in str(preview)) == (version == 3)
        assert truck.approve(sha)["outcome"] == "applied"
        live = truck.bus.ecm.live
        layout = truck.vehicle().layout
        assert live == rt.flashed_table(truck.library[sha], layout)
        gain = (512).to_bytes(2, "big") if version == 3 else b"\xff\xff"
        assert live[GAIN_AT : GAIN_AT + 2] == gain
        truck.run(1)
        truck.drive()
        truck.key_off(300)
        assert truck.bus.ecm.live == rt.flashed_table(image, layout)
        truck.run(5)
        assert (truck.status, truck.bus.ecm.live) == ("loaded", live)
        assert truck.job.state()["other_receiver"] is False
        assert daemon.library.other_receiver(IDS[version], image) is False


@pytest.mark.parametrize(("version", "reports"), [(2, IDS[3]), (3, IDS[2])])
def test_an_id_over_the_other_versions_code_is_refused(
    daemon: Daemon, version: int, reports: str
) -> None:
    """Told apart by the id, and checked against what the receiver itself says."""
    truck = daemon.meets(version, reports)
    truck.run(1)
    truck.job.start_read()
    truck.job.join(10)
    state = truck.job.state()
    assert (state["last"]["reason"], state["other_receiver"]) == ("other_receiver", True)


def test_version_2_is_what_a_tune_becomes_unless_3_is_asked_for(daemon: Daemon) -> None:
    recipes = [spec for _, spec in program_files_under(DATA_DIR)]
    assert recipes == [RECIPE, V3]
    assert _recipe(daemon.library, "1ZS44A00000")[1] is recipes[0]
    for version, calibration in IDS.items():
        assert _recipe(daemon.library, calibration)[1].receiver.version == version
