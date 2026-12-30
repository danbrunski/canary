"""Building CANary's own ROM from a factory program and a tuned calibration (W12)."""

from __future__ import annotations

import hashlib
import random
import struct

import pytest

from src.analysis.canary_program import (
    BOOT,
    CANARY_PROGRAM_FILE,
    IMAGE_SIZE,
    PROGRAM,
    CanaryProgram,
    ProgramBuildError,
    build_image,
    canary_rom_map,
    load_canary_program,
    moved_pointers,
)
from src.analysis.rom_image import map_applies, read_calibration_id
from src.analysis.rom_map import load_rom_map
from src.paths import DATA_DIR
from tests.rom_fixtures import bench_conversion_tune, bench_ecu_image, operator_image
from tests.sh2_interpreter import Sh2
from tools import build_canary_program as build_tool

RECIPE = load_canary_program(DATA_DIR / "platforms" / "nissan-xterra-n50" / CANARY_PROGRAM_FILE)
TUNED_MAP = load_rom_map(DATA_DIR / "nissan-xterra-2008")
CHECKSUMS = TUNED_MAP.checksums
CAL_ID = RECIPE.calibration.calibration_id
SPEED_CUT, SPEED_BYTE = 0x04F6F2, 0xFFFF111C


def factory_image() -> bytes:
    """A made-up factory ROM: noise, with one program word per table address."""
    image = bytearray(random.Random(12).randbytes(0x0E0000) + b"\xff" * 0x020000)  # noqa: S311
    for at, word in CHECKSUMS.markers.items():
        struct.pack_into(">I", image, at, word)
    for k, home in enumerate(home for t in RECIPE.tables for home in t.factory):
        struct.pack_into(">I", image, 0x030000 + 4 * k, home)
    return bytes(image)


def tuned_image(factory: bytes, *, skip_pointer: bool = False) -> bytes:
    """The same ROM patched: pointers moved to RAM, the live tables in the slot."""
    image = bytearray(factory)
    k = 0
    for table in RECIPE.tables:
        live = bytes((table.slot_offset + 5 * i) & 0xFF for i in range(table.size))
        start = RECIPE.slot + table.slot_offset
        image[start : start + table.size] = live
        for _ in table.factory:
            struct.pack_into(">I", image, 0x030000 + 4 * k, RECIPE.slot_ram + table.slot_offset)
            k += 1
    # The patch's own code, in what the factory left as noise here.
    image[0x030800:0x030810] = b"PATCHPATCHPATCH!"
    for byte in RECIPE.calibration.required_bytes:
        image[byte.address] = byte.value
    for edit in RECIPE.calibration.edits:
        image[edit.address] = edit.was
    for at in CAL_ID.addresses:
        image[at : at + 11] = CAL_ID.was.encode()
    if skip_pointer:
        struct.pack_into(">I", image, 0x030400, RECIPE.slot_ram + 0x700)
    return CHECKSUMS.write(bytes(image)).rom


def recipe_for(factory: bytes) -> CanaryProgram:
    program = RECIPE.factory_program.model_copy(
        update={
            "boot_sha256": hashlib.sha256(factory[: BOOT.stop]).hexdigest(),
            "program_sha256": hashlib.sha256(factory[PROGRAM.start : PROGRAM.stop]).hexdigest(),
        }
    )
    return RECIPE.model_copy(update={"factory_program": program})


@pytest.fixture(scope="module")
def factory() -> bytes:
    return factory_image()


@pytest.fixture(scope="module")
def tuned(factory: bytes) -> bytes:
    return tuned_image(factory)


def test_the_program_is_the_factorys_and_the_slot_sector_is_blank(
    factory: bytes, tuned: bytes
) -> None:
    built = build_image(factory, tuned, recipe_for(factory), CHECKSUMS)
    assert len(built.image) == IMAGE_SIZE
    assert built.image[PROGRAM.start :] == factory[PROGRAM.start :]
    assert built.image[: BOOT.stop] == factory[: BOOT.stop]
    CHECKSUMS.verify(built.image)


def test_every_table_the_program_reads_is_the_one_the_tuned_image_runs(
    factory: bytes, tuned: bytes
) -> None:
    built = build_image(factory, tuned, recipe_for(factory), CHECKSUMS)
    for table in RECIPE.tables:
        start = RECIPE.slot + table.slot_offset
        for home in table.factory:
            assert built.image[home : home + table.size] == tuned[start : start + table.size]
    assert built.pointers_checked == sum(len(t.factory) for t in RECIPE.tables)


def test_nothing_else_in_the_calibration_changes_but_the_listed_edits(
    factory: bytes, tuned: bytes
) -> None:
    built = build_image(factory, tuned, recipe_for(factory), CHECKSUMS)
    expected = {edit.address for edit in RECIPE.calibration.edits}
    expected |= {at + k for at in CAL_ID.addresses for k in range(11)}
    for table in RECIPE.tables:
        for home in table.factory:
            expected |= set(range(home, home + table.size))
    for word in (CHECKSUMS.sum_offset, CHECKSUMS.xor_offset):
        expected |= set(range(word, word + 4))
    changed = {a for a in range(BOOT.stop, PROGRAM.start) if built.image[a] != tuned[a]}
    assert changed <= expected
    for edit in RECIPE.calibration.edits:
        assert built.image[edit.address] == edit.value


@pytest.mark.parametrize("at", [0x000100, 0x040000])
def test_another_factory_program_is_refused(factory: bytes, tuned: bytes, at: int) -> None:
    other = bytearray(factory)
    other[at] ^= 1
    with pytest.raises(ProgramBuildError) as refused:
        build_image(bytes(other), tuned, recipe_for(factory), CHECKSUMS)
    assert refused.value.reason == "not_the_factory_program"


def test_a_moved_table_the_recipe_does_not_list_is_refused(factory: bytes) -> None:
    with pytest.raises(ProgramBuildError) as refused:
        build_image(
            factory, tuned_image(factory, skip_pointer=True), recipe_for(factory), CHECKSUMS
        )
    assert refused.value.reason == "uncovered_table"
    assert "0x030400" in refused.value.detail


def test_an_automatics_calibration_is_refused(factory: bytes, tuned: bytes) -> None:
    wrong = bytearray(tuned)
    wrong[0x8ADE] = 0x1C
    with pytest.raises(ProgramBuildError) as refused:
        build_image(factory, CHECKSUMS.write(bytes(wrong)).rom, recipe_for(factory), CHECKSUMS)
    assert refused.value.reason == "wrong_calibration"
    assert "manual" in refused.value.detail


def test_the_image_reports_an_id_of_its_own_and_no_map_claims_it(
    factory: bytes, tuned: bytes
) -> None:
    """The truck's ROM map puts the live tables in a slot this image leaves blank."""
    built = build_image(factory, tuned, recipe_for(factory), CHECKSUMS)
    truck = load_rom_map(DATA_DIR / "nissan-xterra-2008")
    assert read_calibration_id(built.image, truck) == "1ZS44ACAN01"
    assert map_applies(read_calibration_id(tuned, truck), truck) is None
    assert map_applies("1ZS44ACAN01", truck) is not None


def test_a_tuned_image_with_another_id_is_refused(factory: bytes, tuned: bytes) -> None:
    other = bytearray(tuned)
    other[CAL_ID.addresses[1]] ^= 1
    with pytest.raises(ProgramBuildError) as refused:
        build_image(factory, CHECKSUMS.write(bytes(other)).rom, recipe_for(factory), CHECKSUMS)
    assert refused.value.reason == "wrong_calibration"


def test_a_damaged_tuned_image_and_an_unpatched_one_are_refused(
    factory: bytes, tuned: bytes
) -> None:
    damaged = bytearray(tuned)
    damaged[0x9000] ^= 1
    with pytest.raises(ProgramBuildError) as refused:
        build_image(factory, bytes(damaged), recipe_for(factory), CHECKSUMS)
    assert refused.value.reason == "tuned_checksum"

    unpatched = bytearray(factory)
    unpatched[BOOT.stop : PROGRAM.start] = tuned[BOOT.stop : PROGRAM.start]
    with pytest.raises(ProgramBuildError) as refused:
        build_image(factory, CHECKSUMS.write(bytes(unpatched)).rom, recipe_for(factory), CHECKSUMS)
    assert refused.value.reason == "no_slot_tables"


def test_the_recipe_agrees_with_the_truck_s_rom_map() -> None:
    """The factory copies the ROM map found on its own are the recipe's addresses."""
    tables = {t.id: t for t in load_rom_map(DATA_DIR / "nissan-xterra-2008").tables}
    recipe = {t.id: t for t in RECIPE.tables}
    for name in ("timing_trim_a", "timing_trim_b", "fuel_targets", "fuel_compensation"):
        assert tables[name].slot_offset == recipe[name].slot_offset
        assert tables[name].size == recipe[name].size
        assert tables[f"{name}_calibration"].offset in recipe[name].factory
    assert tables["k_constant_calibration"].offset in recipe["k_constant"].factory


# --- the operator's real images, where they are on the machine ----------------------


@pytest.fixture(scope="module")
def real() -> tuple[bytes, bytes, bytes]:
    bench, truck = bench_ecu_image(), bench_conversion_tune()
    if bench is None or truck is None:
        pytest.skip("the operator's ROM images are not on this machine")
    return bench, truck, build_image(bench, truck, RECIPE, CHECKSUMS).image


def test_every_moved_pointer_of_the_real_program_reads_what_the_truck_reads(
    real: tuple[bytes, bytes, bytes],
) -> None:
    bench, truck, built = real
    sizes = {t.slot_offset: t.size for t in RECIPE.tables}
    pointers = moved_pointers(bench, truck, RECIPE)
    assert len(pointers) == 29
    for pointer in pointers:
        size, live = sizes[pointer.slot_offset], RECIPE.slot + pointer.slot_offset
        assert built[pointer.factory : pointer.factory + size] == truck[live : live + size]


def named_calibration_bytes() -> set[int]:
    """Every calibration byte the recipe or the truck's ROM map accounts for."""
    spans = [(home, t.size) for t in RECIPE.tables for home in t.factory]
    spans += [(word, 4) for word in (CHECKSUMS.sum_offset, CHECKSUMS.xor_offset)]
    spans += [(edit.address, 1) for edit in RECIPE.calibration.edits]
    spans += [(at, 11) for at in CAL_ID.addresses]
    spans += [
        (t.offset, t.size)
        for t in load_rom_map(DATA_DIR / "nissan-xterra-2008").tables
        if t.offset is not None
    ]
    return {a for start, size in spans for a in range(start, start + size)}


@pytest.mark.parametrize("reference", ["base", "nissan"])
def test_every_calibration_byte_that_changed_is_a_named_edit(
    real: tuple[bytes, bytes, bytes], reference: str
) -> None:
    """Against the ROM the tuning started from, and Nissan's own: nothing unexplained."""
    original, built = operator_image(reference), real[2]
    if original is None:
        pytest.skip(f"the operator's {reference} ROM is not on this machine")
    changed = {a for a in range(BOOT.stop, PROGRAM.start) if built[a] != original[a]}
    assert changed
    assert {hex(a) for a in changed - named_calibration_bytes()} == set()


def test_everything_outside_the_calibration_is_nissans(
    real: tuple[bytes, bytes, bytes],
) -> None:
    nissan, built = operator_image("nissan"), real[2]
    if nissan is None:
        pytest.skip("Nissan's unpatched ROM is not on this machine")
    assert built[: BOOT.stop] == nissan[: BOOT.stop]
    assert built[PROGRAM.start :] == nissan[PROGRAM.start :]


def _speed_cut(image: bytes, km_h: int) -> bool:
    cpu = Sh2(image)
    cpu.ram[SPEED_BYTE] = km_h // 2
    for _ in range(3):
        cpu.call(SPEED_CUT)
    return bool(cpu.r[0] & 0xFF)


def test_the_factory_speed_cut_never_starts(real: tuple[bytes, bytes, bytes]) -> None:
    bench, truck, built = real
    # The known answer first: Nissan's own ROM cuts at 180 km/h and not below.
    assert not _speed_cut(bench, 178)
    assert _speed_cut(bench, 180)
    for km_h in (0, 178, 180, 260, 400):
        assert not _speed_cut(truck, km_h)
        assert not _speed_cut(built, km_h)


def test_the_tool_never_writes_an_image_into_the_checkout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ["--recipe", "r", "--rom-map", "m", "--factory", "f", "--tuned", "t"]
    assert build_tool.main([*argv, "--out", str(DATA_DIR / "images")]) == 1
    assert "never go into Git" in capsys.readouterr().err


# --- the map of it ---------------------------------------------------------------------


def test_the_roms_map_puts_every_live_table_where_the_receiver_loads_it_from() -> None:
    ours = canary_rom_map(TUNED_MAP, RECIPE)
    assert ours.calibration_ids == [CAL_ID.value]
    assert ours.map_slots is None
    homes = {t.id: t.factory for t in RECIPE.tables}
    for table in RECIPE.receiver.tables:
        placed = ours.table(table.id)
        assert placed.offset == homes[table.id][0]
        assert placed.editable
        # Nothing else is listed at an address the ECM no longer reads.
        assert [t.id for t in ours.tables if t.offset in homes[table.id]] == [table.id]


def test_the_roms_map_reads_the_tables_the_truck_runs() -> None:
    """The known answer: every table of the truck's Map 1, read from the truck's image with
    the truck's map, is byte for byte what our map reads from ours."""
    bench, truck = bench_ecu_image(), bench_conversion_tune()
    if bench is None or truck is None:
        pytest.skip("the operator's ROM images are not on this machine")
    image = build_image(bench, truck, RECIPE, CHECKSUMS).image
    ours = canary_rom_map(TUNED_MAP, RECIPE)
    assert map_applies(read_calibration_id(image, ours), ours) is None
    compared = 0
    for table in TUNED_MAP.tables:
        if table.id not in {t.id for t in ours.tables}:
            continue
        there = TUNED_MAP.table_address(table, 1)
        here = ours.table_address(ours.table(table.id), None)
        assert image[here : here + table.size] == truck[there : there + table.size], table.id
        compared += 1
    assert compared == len(ours.tables)


def test_a_map_that_would_not_recognize_the_rom_is_refused() -> None:
    selector = TUNED_MAP.map_selector
    assert selector is not None
    unlisted = selector.model_copy(update={"canary_pointer": 0xFFFFA900})
    with pytest.raises(ProgramBuildError) as refused:
        canary_rom_map(TUNED_MAP.model_copy(update={"map_selector": unlisted}), RECIPE)
    assert refused.value.reason == "selector_disagrees"
