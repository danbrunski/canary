"""Building CANary's own ROM from a factory program and a tuned calibration (W12)."""

from __future__ import annotations

import struct

import pytest

from src.analysis.canary_program import (
    BOOT,
    IMAGE_SIZE,
    PROGRAM,
    CanaryProgram,
    ProgramBuildError,
    SlotTable,
    build_image,
    canary_rom_map,
    factory_rom_map,
    moved_pointers,
)
from src.analysis.rom_image import map_applies, read_calibration_id, sha256_hex
from src.analysis.rom_map import load_rom_map
from src.paths import DATA_DIR
from tests.canary_program_builders import (
    CAL_ID,
    CHECKSUMS,
    RECIPE,
    SPEED_BYTE,
    SPEED_CUT,
    TUNED_MAP,
    factory_format_tune,
    factory_image,
    recipe_for,
    tuned_image,
    with_leftovers,
)
from tests.receiver_builders import patched
from tests.rom_fixtures import (
    PROVEN_CANARY_ROM_SHA256_PREFIX,
    bench_conversion_tune,
    bench_ecu_image,
    operator_image,
    proven_tune,
)
from tests.sh2_interpreter import Sh2
from tools import build_canary_program as build_tool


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


def test_a_program_that_still_reads_a_table_from_flash_is_refused(
    factory: bytes, tuned: bytes, unpatched: bytes
) -> None:
    """One pointer that does not name the slot: the table in Map 1 is not what that engine runs.
    Either way round: a patched program with one word put back, and Nissan's with one moved."""
    spec = recipe_for(factory)
    for pointer in moved_pointers(factory, tuned, spec):
        restored = bytearray(tuned)
        struct.pack_into(">I", restored, pointer.at, pointer.factory)
        moved = bytearray(unpatched)
        struct.pack_into(">I", moved, pointer.at, RECIPE.slot_ram + pointer.slot_offset)
        for image in (restored, moved):
            with pytest.raises(ProgramBuildError) as refused:
                build_image(factory, CHECKSUMS.write(bytes(image)).rom, spec, CHECKSUMS)
            assert refused.value.reason == "table_not_from_slot"


@pytest.mark.parametrize("table", [None, *RECIPE.tables], ids=lambda t: t.id if t else "all")
def test_a_patched_tune_with_a_blank_map_1_is_refused(
    factory: bytes, tuned: bytes, table: SlotTable | None
) -> None:
    offset, size = (0, 0x800) if table is None else (table.slot_offset, table.size)
    erased = bytearray(tuned)
    erased[RECIPE.slot + offset : RECIPE.slot + offset + size] = b"\xff" * size
    with pytest.raises(ProgramBuildError) as refused:
        build_image(factory, CHECKSUMS.write(bytes(erased)).rom, recipe_for(factory), CHECKSUMS)
    assert refused.value.reason == "blank_slot"
    assert table is None or table.id in refused.value.detail


@pytest.mark.parametrize("tune", ["tuned", "unpatched"])
def test_nothing_but_the_program_comes_from_the_image_that_supplies_it(
    request: pytest.FixtureRequest, factory: bytes, tune: str
) -> None:
    image, spec = request.getfixturevalue(tune), recipe_for(factory)
    clean = build_image(factory, image, spec, CHECKSUMS).image
    for donor in with_leftovers(factory):
        assert build_image(donor, image, spec, CHECKSUMS).image == clean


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


def test_a_damaged_tuned_image_is_refused(factory: bytes, tuned: bytes) -> None:
    damaged = bytearray(tuned)
    damaged[0x9000] ^= 1
    with pytest.raises(ProgramBuildError) as refused:
        build_image(factory, bytes(damaged), recipe_for(factory), CHECKSUMS)
    assert refused.value.reason == "tuned_checksum"


# --- a tune in the factory format (W13.B3) ------------------------------------------


@pytest.fixture(scope="module")
def unpatched(factory: bytes, tuned: bytes) -> bytes:
    return factory_format_tune(factory, tuned)


def test_a_factory_format_tune_keeps_its_own_tables(factory: bytes, unpatched: bytes) -> None:
    built = build_image(factory, unpatched, recipe_for(factory), CHECKSUMS)
    (merged,) = [t for t in RECIPE.tables if t.one_copy is not None]
    assert merged.one_copy is not None
    assert (merged.id, len(merged.factory)) == ("timing_trim_a", 2)
    for table in RECIPE.tables:
        for home in table.factory:
            source = home if table.one_copy is None else table.one_copy.keep
            assert built.image[home : home + table.size] == unpatched[source : source + table.size]
    other = next(at for at in merged.factory if at != merged.one_copy.keep)
    # Outside the tables, the same edits as any other tune; nothing beyond the calibration.
    expected = {a for e in RECIPE.calibration.edits for a in [e.address]}
    expected |= {at + k for at in CAL_ID.addresses for k in range(11)}
    expected |= set(range(other, other + merged.size))
    for word in (CHECKSUMS.sum_offset, CHECKSUMS.xor_offset):
        expected |= set(range(word, word + 4))
    assert {a for a in range(IMAGE_SIZE) if built.image[a] != unpatched[a]} <= expected
    CHECKSUMS.verify(built.image)
    (note,) = built.notes
    assert "Timing Main" in note and note.endswith(f"differ: {built.restored[merged.id]}.")


def test_a_table_the_ecm_reads_twice_is_only_noted_when_the_copies_differ(
    factory: bytes, tuned: bytes, unpatched: bytes
) -> None:
    (merged,) = [t for t in RECIPE.tables if t.one_copy is not None]
    first, second = merged.factory
    same = bytearray(unpatched)
    same[first : first + merged.size] = same[second : second + merged.size]
    spec = recipe_for(factory)
    built = build_image(factory, CHECKSUMS.write(bytes(same)).rom, spec, CHECKSUMS)
    assert built.notes == ()
    assert build_image(factory, tuned, spec, CHECKSUMS).notes == ()


def test_a_factory_format_tune_with_another_program_is_refused(
    factory: bytes, unpatched: bytes
) -> None:
    other = bytearray(unpatched)
    other[0x040000] ^= 1
    with pytest.raises(ProgramBuildError) as refused:
        build_image(factory, CHECKSUMS.write(bytes(other)).rom, recipe_for(factory), CHECKSUMS)
    assert refused.value.reason == "not_the_factory_program"


def test_an_edit_the_factory_program_never_reads_is_not_lost(
    factory: bytes, unpatched: bytes
) -> None:
    edited = bytearray(unpatched)
    edited[RECIPE.slot + 0x762 : RECIPE.slot + 0x764] = (28_000).to_bytes(2, "big")
    with pytest.raises(ProgramBuildError) as refused:
        build_image(factory, CHECKSUMS.write(bytes(edited)).rom, recipe_for(factory), CHECKSUMS)
    assert refused.value.reason == "edits_not_read"


ONE_COPY = {"why": "x", "other_name": "cold engine"}


@pytest.mark.parametrize(
    ("table", "one_copy", "says"),
    [
        ("timing_trim_a", None, "one_copy"),
        ("timing_trim_a", ONE_COPY | {"keep": 0x9939}, "not one of its two factory copies"),
        ("engine_torque_map", ONE_COPY | {"keep": 0xB8F4}, "one_copy"),
        ("fuel_targets", ONE_COPY | {"keep": 0xA169}, "one_copy"),
    ],
)
def test_a_recipe_says_which_copy_goes_in_ram(
    table: str, one_copy: dict[str, object] | None, says: str
) -> None:
    fields = RECIPE.model_dump()
    next(t for t in fields["tables"] if t["id"] == table)["one_copy"] = one_copy
    with pytest.raises(ValueError, match=says):
        CanaryProgram.model_validate(fields)


def test_the_recipe_agrees_with_the_truck_s_rom_map() -> None:
    """The factory copies the ROM map found on its own are the recipe's addresses."""
    tables = {t.id: t for t in load_rom_map(DATA_DIR / "nissan-xterra-2008").tables}
    recipe = {t.id: t for t in RECIPE.tables}
    for name in ("timing_trim_a", "timing_trim_b", "fuel_targets", "fuel_compensation"):
        assert tables[name].slot_offset == recipe[name].slot_offset
        assert tables[name].size == recipe[name].size
        assert tables[f"{name}_calibration"].offset in recipe[name].factory
        copy = recipe[name].one_copy
        assert copy is None or tables[f"{name}_calibration"].offset == copy.keep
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


def test_the_rom_proven_on_the_bench_ecm_is_still_built_byte_for_byte() -> None:
    bench, tune = bench_ecu_image(), proven_tune()
    if bench is None or tune is None:
        pytest.skip("the operator's ROM images are not on this machine")
    built = patched(build_image(bench, tune, RECIPE, CHECKSUMS).image)
    assert sha256_hex(built).startswith(PROVEN_CANARY_ROM_SHA256_PREFIX)


def test_a_factory_rom_with_a_map_1_edit_supplies_only_its_program() -> None:
    """The case the builder used to get wrong: an edited factory ROM in the library, then a
    build of the truck's tune."""
    nissan, tune = operator_image("nissan"), proven_tune()
    if nissan is None or tune is None:
        pytest.skip("the operator's ROM images are not on this machine")
    clean = patched(build_image(nissan, nissan, RECIPE, CHECKSUMS).image)
    for donor in with_leftovers(nissan):
        built = patched(build_image(donor, tune, RECIPE, CHECKSUMS).image)
        assert sha256_hex(built).startswith(PROVEN_CANARY_ROM_SHA256_PREFIX)
        assert patched(build_image(donor, nissan, RECIPE, CHECKSUMS).image) == clean


def test_the_trucks_program_reading_its_fuel_targets_from_flash_is_refused() -> None:
    bench, tune = bench_ecu_image(), proven_tune()
    if bench is None or tune is None:
        pytest.skip("the operator's ROM images are not on this machine")
    image = bytearray(tune)
    struct.pack_into(">I", image, 0x055EC4, 0xA169)
    with pytest.raises(ProgramBuildError) as refused:
        build_image(bench, CHECKSUMS.write(bytes(image)).rom, RECIPE, CHECKSUMS)
    assert refused.value.reason == "table_not_from_slot"
    assert "fuel_targets" in refused.value.detail


def test_nissans_own_rom_reads_back_every_tuning_table() -> None:
    """The known answer for a factory-format tune: each table our map reads from our ROM is
    the calibration copy in Nissan's ROM, found with the truck's map."""
    nissan = operator_image("nissan")
    if nissan is None:
        pytest.skip("Nissan's unpatched ROM is not on this machine")
    built = build_image(nissan, nissan, RECIPE, CHECKSUMS)
    image = patched(built.image)
    ours = canary_rom_map(TUNED_MAP, RECIPE)
    theirs = {t.id: t for t in TUNED_MAP.tables}
    copies = 0
    for table in ours.tables:
        there = theirs.get(f"{table.id}_calibration", theirs[table.id]).offset
        if there is None:  # a slot table the truck's map gives no calibration copy for
            there = next(
                t.factory[0] for t in RECIPE.tables if t.slot_offset == theirs[table.id].slot_offset
            )
        assert table.offset is not None
        assert (
            image[table.offset : table.offset + table.size] == (nissan[there : there + table.size])
        ), table.id
        copies += f"{table.id}_calibration" in theirs
    assert copies == 5
    assert built.notes[0].endswith("differ: 9.")
    changed = {a for a in range(BOOT.stop, PROGRAM.start) if image[a] != nissan[a]}
    assert {hex(a) for a in changed - named_calibration_bytes()} == set()


def test_the_bench_ecms_own_calibration_is_refused() -> None:
    bench = bench_ecu_image()
    if bench is None:
        pytest.skip("the operator's ROM images are not on this machine")
    with pytest.raises(ProgramBuildError) as refused:
        build_image(bench, bench, RECIPE, CHECKSUMS)
    assert refused.value.reason == "wrong_calibration"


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
    homes = RECIPE.homes
    for table in RECIPE.receiver.tables:
        placed = ours.table(table.id)
        assert placed.offset == homes[table.id][0]
        assert placed.editable
        # Nothing else is listed at an address the ECM no longer reads.
        assert [t.id for t in ours.tables if t.offset in homes[table.id]] == [table.id]


def test_a_factory_format_tunes_map_has_every_table_where_nissans_program_reads_it() -> None:
    theirs = factory_rom_map(TUNED_MAP, RECIPE)
    assert theirs.calibration_ids == TUNED_MAP.calibration_ids
    assert theirs.map_slots is None
    known = {t.id: t for t in TUNED_MAP.tables}
    for table in ("fuel_targets", "timing_trim_a", "timing_trim_b", "fuel_compensation"):
        # The addresses the truck's map found on its own.
        assert theirs.table(table).offset == known[f"{table}_calibration"].offset
        assert theirs.table(table).editable
    cold = theirs.table("timing_trim_a_other")
    assert (cold.offset, cold.tree_label) == (0x9739, "Timing Main (trim A), cold engine")
    # All CANary's ROM lists, and the cold table it does not have.
    ours = canary_rom_map(TUNED_MAP, RECIPE)
    assert {t.id for t in theirs.tables} - {t.id for t in ours.tables} == {cold.id}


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
