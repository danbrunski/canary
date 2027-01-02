"""A CANary ROM made in the ROM library from a tune written for another program (W13.B1)."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from src.analysis import canary_program, rom_editor, rom_sim_base
from src.analysis.canary_program import (
    PROGRAM,
    CanaryProgram,
    ProgramBuildError,
    build_image,
    factory_program,
)
from src.analysis.rom_edit_spec import EditSpecRefusalError
from src.analysis.rom_image import read_calibration_id, sha256_hex
from src.analysis.sim_contract import SimulationRefusalError
from src.control import canary_rom, rom_library
from src.control.canary_rom import make_canary_rom
from src.control.rom_library import RomLibrary
from src.paths import DATA_DIR
from src.vehicle.platforms import CANARY_PROGRAM_FILE
from tests.canary_program_builders import (
    CHECKSUMS,
    RECIPE,
    factory_format_tune,
    recipe_for,
    tuned_image,
    with_leftovers,
)
from tests.receiver_builders import R, base_image, patched
from tests.rom_fixtures import bench_conversion_tune, bench_ecu_image, operator_image
from tests.sim_builders import request

XTERRA = DATA_DIR / "nissan-xterra-2008"
RECIPE_PATH = DATA_DIR / "platforms" / "nissan-xterra-n50" / CANARY_PROGRAM_FILE


@pytest.fixture(scope="module")
def factory() -> bytes:
    """A factory program with everything the receiver replaces, and blank flash where it goes."""
    image = bytearray(base_image())
    for k, home in enumerate(home for t in RECIPE.tables for home in t.factory):
        struct.pack_into(">I", image, 0x030000 + 4 * k, home)
    image[R.config : PROGRAM.stop] = b"\xff" * (PROGRAM.stop - R.config)
    return CHECKSUMS.write(bytes(image)).rom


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


def test_a_factory_format_tune_supplies_its_own_program(
    library: RomLibrary, factory: bytes, tuned: bytes, spec: CanaryProgram
) -> None:
    """An ECM that was never patched: its own read is all the library needs."""
    image = bytearray(factory_format_tune(factory, tuned))
    trim = next(t for t in RECIPE.tables if t.one_copy is not None)
    image[trim.factory[0]] ^= 1  # the copy the ROM does not keep: one cell of it differs
    tune = CHECKSUMS.write(bytes(image)).rom
    read, _ = library.add_image(tune, source="ecu_read", label="As it left the factory")
    entry, created = make_canary_rom(library, read["sha256"])
    assert (entry["label"], entry["canary_rom"], created) == (
        "As it left the factory (CANary ROM)",
        True,
        True,
    )
    built = build_image(factory, tune, spec, CHECKSUMS)
    assert library.image(entry["sha256"]) == patched(built.image)
    assert entry["source_records"][0]["made_from"] == {
        "tables_sha256": read["sha256"],
        "program_sha256": read["sha256"],
    }
    assert entry["note"] == built.notes[0]
    assert entry["note"].endswith("differ: 1.")

    # A tune edited from it, and that tune made again for a later receiver, still lack it.
    edited = another_canary(from_another_version(library.image(entry["sha256"])))
    export_meta = {"parent_sha256": entry["sha256"], "image_sha256": sha256_hex(edited)}
    export, _ = library.add_image(edited, source="rom_editor_export", export_meta=export_meta)
    assert export["note"] == entry["note"]
    again, _ = make_canary_rom(library, export["sha256"])
    assert (again["note"], again["other_receiver"]) == (entry["note"], False)


def test_a_factory_read_of_another_calibration_is_refused(
    library: RomLibrary, factory: bytes, tuned: bytes
) -> None:
    image = bytearray(factory_format_tune(factory, tuned))
    for at in RECIPE.calibration.calibration_id.addresses:
        image[at : at + 11] = b"1ZS02C00000"
    read, _ = library.add_image(CHECKSUMS.write(bytes(image)).rom, source="ecu_read")
    with pytest.raises(ProgramBuildError) as refused:
        make_canary_rom(library, read["sha256"])
    assert refused.value.reason == "no_rom_map"
    assert "1ZS02C00000" in refused.value.detail


def another_canary(rom: bytes) -> bytes:
    """A CANary ROM with one fuel cell changed."""
    image = bytearray(rom)
    image[RECIPE.homes["fuel_targets"][0]] ^= 1
    return CHECKSUMS.write(bytes(image)).rom


def test_an_edited_factory_rom_in_the_library_changes_no_other_build(
    library: RomLibrary, factory: bytes, tuned: bytes, ours: bytes
) -> None:
    tune, _ = library.add_image(tuned, source="upload_plain")
    for donor in with_leftovers(factory):
        added, _ = library.add_image(donor, source="upload_plain")
        entry, _ = make_canary_rom(library, tune["sha256"])
        assert entry["source_records"][-1]["made_from"]["program_sha256"] == added["sha256"]
        assert library.image(entry["sha256"]) == ours


@pytest.mark.parametrize("at", [RECIPE.slot + 0x762, 0x0E4000, *RECIPE.end_words])
def test_a_canary_rom_with_leftovers_comes_out_clean(
    library: RomLibrary, ours: bytes, at: int
) -> None:
    image = bytearray(ours)
    image[at] ^= 0x5A
    old, _ = library.add_image(CHECKSUMS.write(bytes(image)).rom, source="upload_plain")
    entry, _ = make_canary_rom(library, old["sha256"])
    assert library.image(entry["sha256"]) == ours


@pytest.fixture
def known_program(monkeypatch: pytest.MonkeyPatch, spec: CanaryProgram) -> None:
    """Every reader takes the made-up program for Nissan's."""
    for module in (canary_program, rom_library, rom_sim_base):
        monkeypatch.setattr(module, "programs_under", lambda _root: [spec])


@pytest.mark.usefixtures("known_program")
def test_the_editor_shows_and_edits_the_tables_a_factory_tune_runs(
    library: RomLibrary, factory: bytes, tuned: bytes
) -> None:
    tune = factory_format_tune(factory, tuned)
    read, _ = library.add_image(tune, source="ecu_read")
    payload = library.tables(read["sha256"])
    assert payload["map_slots"] == []
    shown = {t["id"]: t for t in payload["tables"]}
    assert all(t["slot"] is None for t in shown.values())
    k = int.from_bytes(tune[0x91CC:0x91CE], "big")
    assert shown["k_constant"]["raw"] == [[k]]

    edits = [{"table": "k_constant", "slot": None, "cells": [[0, 0]], "set_raw": 28_000}]
    match = library.revision_match(read["sha256"])
    exported = rom_editor.export_edits(tune, match, "K", edits, XTERRA)
    assert exported.image[0x91CC:0x91CE] == (28_000).to_bytes(2, "big")
    made, _ = library.add_image(
        exported.image, source="rom_editor_export", export_meta=exported.provenance
    )
    entry, _ = make_canary_rom(library, made["sha256"])
    assert library.image(entry["sha256"])[0x91CC:0x91CE] == (28_000).to_bytes(2, "big")
    # Map 1 is not offered there.
    with pytest.raises(EditSpecRefusalError) as refused:
        rom_editor.export_edits(tune, match, "K", [edits[0] | {"slot": 1}], XTERRA)
    assert refused.value.reason == "slot_invalid"
    # The patched tune has the same calibration id and keeps its map slots.
    patched_tune, _ = library.add_image(tuned, source="upload_plain")
    assert library.tables(patched_tune["sha256"])["map_slots"] == [1, 2, 3, 4, 5]


@pytest.mark.usefixtures("known_program")
def test_a_factory_tune_and_a_patched_one_are_compared_by_table_in_both_directions(
    library: RomLibrary, factory: bytes, tuned: bytes
) -> None:
    stock, _ = library.add_image(factory_format_tune(factory, tuned), source="ecu_read")
    tune, _ = library.add_image(tuned, source="upload_plain")
    one, other = (
        library.compare(a["sha256"], b["sha256"]) for a, b in ((stock, tune), (tune, stock))
    )
    labels = [[(r["start"], r["labels"]) for r in c["ranges"]] for c in (one, other)]
    assert labels[0] == labels[1]
    assert any("Fuel Targets (Map 1)" in names for _, names in labels[0])


def test_a_rom_made_from_two_tunes_shows_the_note_of_the_newest(library: RomLibrary) -> None:
    meta = {"sources": [{"note": "9 cells"}, {"note": "10 cells"}, {"source": "upload_plain"}]}
    assert rom_library._note(meta) == "10 cells"


@pytest.mark.usefixtures("known_program")
def test_a_factory_tune_is_previewed_but_not_simulated(factory: bytes, tuned: bytes) -> None:
    """The simulator would read a map slot that is blank."""
    tune = factory_format_tune(factory, tuned)
    match = {"status": "unrecognised", "revision": None, "reference": None}
    edits = [{"table": "k_constant", "slot": None, "cells": [[0, 0]], "set_raw": 28_000}]
    shown = rom_editor.preview_edits(tune, match, "K", edits, XTERRA)
    assert (shown["sim_base"]["ok"], shown["sim_base"]["reason"], shown["levers"]) == (
        False,
        rom_editor.SIM_OTHER_PROGRAM,
        None,
    )
    assert shown["tables"][0]["raw"] == [[28_000]]
    body = rom_editor.SimRequest.model_validate(request(edits=edits, draws=4))
    with pytest.raises(SimulationRefusalError) as refused:
        rom_editor.simulate_edits(tune, match, body, XTERRA)
    assert refused.value.reason == rom_editor.SIM_OTHER_PROGRAM
    assert "Make a CANary ROM" in refused.value.message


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


def test_making_it_again_keeps_both_copies_of_a_table_that_stays_in_flash(
    library: RomLibrary, factory: bytes, tuned: bytes, spec: CanaryProgram
) -> None:
    tune = factory_format_tune(factory, tuned)
    torque = next(t for t in RECIPE.tables if t.id == "engine_torque_map")
    first, second = (tune[at : at + torque.size] for at in torque.factory)
    assert first != second
    current = patched(build_image(factory, tune, spec, CHECKSUMS).image)
    old, _ = library.add_image(from_another_version(current), source="upload_plain")
    entry, _ = make_canary_rom(library, old["sha256"])
    assert library.image(entry["sha256"]) == current


def test_nissans_own_rom(tmp_path: Path) -> None:
    nissan, bench = operator_image("nissan"), bench_ecu_image()
    if nissan is None or bench is None:
        pytest.skip("the operator's ROM images are not on this machine")
    library = RomLibrary(tmp_path / "library", profile_dir=XTERRA, registry=lambda: None)
    read, _ = library.add_image(nissan, source="ecu_read")
    entry, _ = make_canary_rom(library, read["sha256"])
    assert (entry["map_reason"], entry["checksum"]["ok"]) == (None, True)
    shown = {t["id"]: t for t in library.tables(read["sha256"])["tables"]}
    assert shown["k_constant"]["raw"] == [[27_089]]
    assert shown["timing_trim_a"]["offset"] == 0x9839
    assert {t["slot"] for t in shown.values()} == {None}
    # A factory ROM of a calibration without a map here: an automatic's.
    other, _ = library.add_image(bench, source="ecu_read")
    with pytest.raises(ProgramBuildError) as refused:
        make_canary_rom(library, other["sha256"])
    assert refused.value.reason == "no_rom_map"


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
