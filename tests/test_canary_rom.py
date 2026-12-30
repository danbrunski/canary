"""A CANary ROM made in the ROM library from a tune written for another program (W13.B1)."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from src.analysis.canary_program import (
    CANARY_PROGRAM_FILE,
    PROGRAM,
    CanaryProgram,
    ProgramBuildError,
    build_image,
    factory_program,
)
from src.analysis.rom_image import read_calibration_id, sha256_hex
from src.control import canary_rom
from src.control.canary_rom import make_canary_rom
from src.control.rom_library import RomLibrary
from src.paths import DATA_DIR
from tests.canary_program_builders import CHECKSUMS, RECIPE, recipe_for, tuned_image
from tests.receiver_builders import R, base_image, patched
from tests.rom_fixtures import bench_conversion_tune, bench_ecu_image

XTERRA = DATA_DIR / "nissan-xterra-2008"
RECIPE_PATH = DATA_DIR / "platforms" / "nissan-xterra-n50" / CANARY_PROGRAM_FILE


@pytest.fixture(scope="module")
def factory() -> bytes:
    """A factory program with everything the receiver replaces, and blank flash where it goes."""
    image = bytearray(base_image())
    for k, home in enumerate(home for t in RECIPE.tables for home in t.factory):
        struct.pack_into(">I", image, 0x030000 + 4 * k, home)
    image[R.config : PROGRAM.stop] = b"\xff" * (PROGRAM.stop - R.config)
    return bytes(image)


@pytest.fixture(scope="module")
def spec(factory: bytes) -> CanaryProgram:
    return recipe_for(factory)


@pytest.fixture(scope="module")
def tuned(factory: bytes) -> bytes:
    return tuned_image(factory)


@pytest.fixture(scope="module")
def ours(factory: bytes, tuned: bytes, spec: CanaryProgram) -> bytes:
    return patched(build_image(factory, tuned, spec, CHECKSUMS).image)


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spec: CanaryProgram) -> RomLibrary:
    monkeypatch.setattr(canary_rom, "program_files_under", lambda _root: [(RECIPE_PATH, spec)])
    return RomLibrary(tmp_path / "library", profile_dir=XTERRA, registry=lambda: None)


def another(tuned: bytes) -> bytes:
    """The same tune with one fuel cell changed."""
    image = bytearray(tuned)
    image[RECIPE.slot + 0x220] ^= 1
    return CHECKSUMS.write(bytes(image)).rom


def test_the_receiver_comes_out_again(factory: bytes, ours: bytes, spec: CanaryProgram) -> None:
    assert factory_program(factory, spec) == factory
    assert ours[PROGRAM.start : PROGRAM.stop] != factory[PROGRAM.start : PROGRAM.stop]
    assert factory_program(ours, spec)[PROGRAM.start :] == factory[PROGRAM.start :]


@pytest.mark.parametrize("at", [0x000100, 0x040000])
def test_a_program_that_is_not_the_recorded_one_is_refused(
    ours: bytes, spec: CanaryProgram, at: int
) -> None:
    damaged = bytearray(ours)
    damaged[at] ^= 1
    with pytest.raises(ProgramBuildError) as refused:
        factory_program(bytes(damaged), spec)
    assert refused.value.reason == "not_the_factory_program"


@pytest.mark.parametrize("program_from", ["factory", "ours"])
def test_a_tune_becomes_a_canary_rom_with_either_program(
    library: RomLibrary, request: pytest.FixtureRequest, tuned: bytes, program_from: str
) -> None:
    program, _ = library.add_image(request.getfixturevalue(program_from), source="upload_plain")
    tune, _ = library.add_image(another(tuned), source="upload_plain", label="Two richer")
    entry, created = make_canary_rom(library, tune["sha256"])
    assert (entry["label"], entry["source"], created) == (
        "Two richer (CANary ROM)",
        "canary_rom",
        True,
    )
    assert (tune["canary_rom"], entry["canary_rom"]) == (False, True)
    assert entry["source_records"][0]["made_from"] == {
        "tables_sha256": tune["sha256"],
        "program_sha256": program["sha256"],
    }
    factory = request.getfixturevalue("factory")
    built = build_image(factory, another(tuned), recipe_for(factory), CHECKSUMS)
    assert library.image(entry["sha256"]) == patched(built.image)
    assert make_canary_rom(library, tune["sha256"])[1] is False
    assert library.ecu_reads() == []
    library.add_image(library.image(entry["sha256"]), source="ecu_read")
    assert [sha for _, sha in library.ecu_reads()] == [entry["sha256"]]


def test_what_is_missing_is_named(library: RomLibrary, tuned: bytes, ours: bytes) -> None:
    tune, _ = library.add_image(tuned, source="upload_plain")
    with pytest.raises(ProgramBuildError) as refused:
        make_canary_rom(library, tune["sha256"])
    assert refused.value.reason == "no_program"
    ready, _ = library.add_image(ours, source="upload_plain")
    with pytest.raises(ProgramBuildError) as refused:
        make_canary_rom(library, ready["sha256"])
    assert refused.value.reason == "already_canary"


def from_another_version(rom: bytes) -> bytes:
    """``rom`` as an earlier CANary would have made it: its receiver says another version,
    and it leaves the newest table in flash."""
    image = bytearray(rom)
    struct.pack_into(">H", image, R.config + 4, R.version - 1)
    newest = next(t for t in R.tables if t.id == "intake_cam_target")
    for at in newest.pointers:
        struct.pack_into(">I", image, at, RECIPE.homes[newest.id][0])
    return CHECKSUMS.write(bytes(image)).rom


def test_a_canary_rom_from_another_version_is_made_again(library: RomLibrary, ours: bytes) -> None:
    edited = bytearray(from_another_version(ours))
    table = next(t for t in RECIPE.tables if len(t.factory) > 1)
    edited[table.factory[0]] ^= 1  # the ROM Editor writes the copy the ECM reads
    old, _ = library.add_image(
        CHECKSUMS.write(bytes(edited)).rom, source="upload_plain", label="Mine"
    )
    assert (old["canary_rom"], old["other_receiver"]) == (True, True)
    entry, created = make_canary_rom(library, old["sha256"])
    assert (entry["label"], created) == ("Mine (CANary ROM)", True)
    assert (entry["canary_rom"], entry["other_receiver"]) == (True, False)
    made = library.image(entry["sha256"])
    assert made[table.factory[0]] == edited[table.factory[0]] == made[table.factory[1]]
    unedited = bytearray(made)
    for at in table.factory:
        unedited[at] ^= 1
    assert CHECKSUMS.write(bytes(unedited)).rom == ours
    # Made again once more, it keeps one suffix, and it is current.
    with pytest.raises(ProgramBuildError) as refused:
        make_canary_rom(library, entry["sha256"])
    assert refused.value.reason == "already_canary"


def test_the_operators_own_images(tmp_path: Path) -> None:
    """The bench read supplies the program once; after that the CANary ROM does."""
    bench, truck = bench_ecu_image(), bench_conversion_tune()
    if bench is None or truck is None:
        pytest.skip("the operator's ROM images are not on this machine")
    library = RomLibrary(tmp_path / "library", profile_dir=XTERRA, registry=lambda: None)
    tune, _ = library.add_image(truck, source="upload_plain")
    read, _ = library.add_image(bench, source="ecu_read")
    first, _ = make_canary_rom(library, tune["sha256"])
    assert read_calibration_id(library.image(first["sha256"]), library.map_for(truck).rom_map) == (
        RECIPE.calibration.calibration_id.value
    )
    assert first["map_reason"] is None  # the library can read what it made
    library.delete(read["sha256"])
    again, created = make_canary_rom(library, tune["sha256"])
    assert (again["sha256"], created) == (first["sha256"], False)
    assert sha256_hex(library.image(first["sha256"])) == first["sha256"]
