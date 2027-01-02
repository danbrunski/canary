"""Which RAM table changes may be planned, and what they become in flash (W11)."""

from __future__ import annotations

from typing import Any

import pytest

from src.analysis import ram_tables as rt
from src.analysis.rom_editor import export_edits
from src.analysis.rom_map import DTYPE_BYTES
from src.paths import DATA_DIR
from src.yaml_load import load_yaml
from tests.ram_table_builders import SPEC_FILE, edited, flashed, layout, lean_inputs, rom_map
from tests.rom_fixtures import synthetic_image, with_checksums

FLASHED, LEAN_INPUTS = flashed(), lean_inputs()
FUEL, TRIM_A, COMP = 0x220, 0x020, 0x660


def plan(target: bytes, *, live: bytes = FLASHED) -> rt.TableChangePlan:
    return rt.plan_table_change(
        layout=layout(), flashed=FLASHED, live=live, target=target, lean_inputs=LEAN_INPUTS
    )


def refusal(target: bytes, *, live: bytes = FLASHED) -> str:
    with pytest.raises(rt.RamTableRefusalError) as caught:
        plan(target, live=live)
    return caught.value.reason


def loaded(**changes: Any) -> rt.RamTables:
    raw = load_yaml(SPEC_FILE.read_text(encoding="utf-8"))
    for path, value in changes.items():
        section, key = path.split("__")
        raw[section][key] = value
    made = rt.RamTables.model_validate(raw)
    rt.check_against_rom_map(made, rom_map())
    return made


def test_a_plan_sends_only_the_changed_cells_and_names_them() -> None:
    target = edited(FLASHED, {FUEL + 9: FLASHED[FUEL + 9] + 3, FUEL + 10: FLASHED[FUEL + 10] + 3})
    made = plan(target)
    (write,) = made.writes
    assert (write.address, write.after) == (0xFFFFB040 + FUEL + 9, target[FUEL + 9 : FUEL + 11])
    assert write.before == FLASHED[FUEL + 9 : FUEL + 11]
    assert [(cell.table, cell.row, cell.col) for cell in made.cells] == [
        ("fuel_targets", 1, 1),
        ("fuel_targets", 1, 2),
    ]
    # AFR = 1881.6 / raw: more counts is richer.
    assert made.cells[0].target_value == pytest.approx(1881.6 / target[FUEL + 9], abs=0.01)
    assert not made.restores_flashed


def test_applying_the_writes_to_the_live_table_gives_the_target() -> None:
    target = edited(
        FLASHED,
        {TRIM_A + k: FLASHED[TRIM_A + k] + 1 for k in range(256)}
        | {COMP + k: FLASHED[COMP + k] + 2 for k in range(0, 256, 3)},
    )
    made = plan(target)
    table = bytearray(FLASHED)
    for write in made.writes:
        assert len(write.after) <= made.layout.max_write_bytes
        at = write.address - made.layout.address
        table[at : at + len(write.after)] = write.after
    assert bytes(table) == target


@pytest.mark.parametrize(
    ("offset", "raw", "reason"),
    [
        (0x000, 0x00, "refused_table"),  # rev limiter
        (0x260, 0x00, "refused_table"),  # engine torque map
        (0x760, 0x00, "outside_tables"),  # the load scaler copy, which the ECM never reads
        (0x500, 0x00, "outside_tables"),  # never identified
        (FUEL, 127, "outside_limits"),  # leaner than stoichiometric
        (FUEL, 165, "too_far"),  # 25 counts richer
        (FUEL + 7, 133, "too_far"),  # 14 counts leaner; 24 richer is allowed
        (TRIM_A + 1, 58, "too_far"),  # 3 counts more advance; 6 of retard is allowed
        (TRIM_A, 55, "flag_bits"),  # this cell carries the flag; the target drops it
    ],
)
def test_each_limit_refuses(offset: int, raw: int, reason: str) -> None:
    assert refusal(edited(FLASHED, {offset: raw})) == reason


def test_retard_and_richer_may_go_further_than_advance_and_leaner() -> None:
    plan(edited(FLASHED, {TRIM_A + 1: FLASHED[TRIM_A + 1] - 6, FUEL: FLASHED[FUEL] + 24}))


def test_small_steps_cannot_add_up_past_the_limit() -> None:
    limit = 2
    live = FLASHED
    for step in range(1, limit + 1):
        target = edited(FLASHED, {TRIM_A + 1: FLASHED[TRIM_A + 1] + step})
        assert plan(target, live=live).cells[0].flashed == FLASHED[TRIM_A + 1]
        live = target
    assert refusal(edited(live, {TRIM_A + 1: live[TRIM_A + 1] + 1}), live=live) == "too_far"


def with_k(k: int) -> bytes:
    return FLASHED[:0x762] + k.to_bytes(2, "big") + FLASHED[0x764:]


def test_k_changes_as_one_two_byte_cell() -> None:
    made = plan(with_k(28_900))  # both bytes differ from 28,715
    (cell,) = made.cells
    assert (cell.table, cell.flashed, cell.target) == ("k_constant", 28_715, 28_900)
    (write,) = made.writes
    assert (write.address, write.after) == (0xFFFFB7A2, (28_900).to_bytes(2, "big"))
    # One byte differing still sends the whole word.
    assert plan(with_k(28_716)).writes[0].after == (28_716).to_bytes(2, "big")


def test_k_may_go_further_up_than_down() -> None:
    plan(with_k(28_715 + 861))
    plan(with_k(28_715 - 574))  # -2 %, all the combined limit allows
    assert refusal(with_k(28_715 + 862)) == "too_far"
    assert refusal(with_k(28_715 - 575)) == "too_far"


def test_going_back_to_the_flashed_table_is_always_plannable() -> None:
    live = edited(FLASHED, {FUEL: FLASHED[FUEL] + 10})
    assert plan(FLASHED, live=live).restores_flashed


def test_a_live_table_canary_could_not_have_written_is_refused_first() -> None:
    live = edited(FLASHED, {0x500: 0x55})
    assert refusal(FLASHED, live=live) == "live_not_understood"


def test_no_change_is_a_refusal_not_an_empty_plan() -> None:
    assert refusal(FLASHED) == "nothing_to_change"


def test_a_plan_cannot_be_built_by_hand() -> None:
    made = plan(edited(FLASHED, {FUEL: FLASHED[FUEL] + 1}))
    with pytest.raises(TypeError, match="only from plan_table_change"):
        rt.TableChangePlan(
            layout=made.layout,
            live=made.live,
            target=made.target,
            cells=made.cells,
            writes=(rt.RamWrite(0xFFFF8000, b"\0", b"\1"),),
            restores_flashed=False,
            _token=object(),
        )


def test_the_winner_becomes_rom_editor_edits_that_rebuild_it() -> None:
    winner = edited(
        FLASHED,
        {FUEL + 5: 150, FUEL + 6: 150, TRIM_A: FLASHED[TRIM_A] + 2, COMP + 17: 128},
    )
    winner = winner[:0x762] + (28_900).to_bytes(2, "big") + winner[0x764:]
    edits = rt.flash_edits(layout=layout(), flashed=FLASHED, winner=winner)
    table = bytearray(FLASHED)
    for edit in edits:
        assert edit["slot"] == 1
        where = rom_map().table(edit["table"])
        assert where.slot_offset is not None
        for row, col in edit["cells"]:
            width = DTYPE_BYTES[where.dtype]
            at = where.slot_offset + (row * where.cols + col) * width
            table[at : at + width] = edit["set_raw"].to_bytes(width, "big")
    assert bytes(table) == winner


def test_the_exported_rom_carries_the_winner_byte_for_byte() -> None:
    """Through the ROM Editor's own export, which is what gets flashed."""
    image = bytearray(synthetic_image(checksums=False))
    base = 0xE0000
    image[base : base + 0x800] = FLASHED
    parent = with_checksums(bytes(image))
    assert rt.flashed_table(parent, layout()) == FLASHED
    winner = edited(with_k(28_900), {FUEL + 5: 150, TRIM_A + 7: FLASHED[TRIM_A + 7] - 3})
    edits = rt.flash_edits(layout=layout(), flashed=FLASHED, winner=winner)
    made = export_edits(
        parent, {"status": "no_match"}, "ram-winner", edits, DATA_DIR / "nissan-xterra-2008"
    )
    assert rt.flashed_table(made.image, layout()) == winner


def test_a_table_only_canarys_rom_has_in_ram_is_not_in_another_tuners_window() -> None:
    ours = {t.table for t in loaded().tables if t.canary_only}
    assert ours == {"injector_flow_scaler", "maf_transfer_curve", "intake_cam_target"}
    assert not ours & {placed.table.id for placed in layout().placed}


@pytest.mark.parametrize(
    ("end", "by"), [("minimum", 1), ("maximum", -1), ("max_increase", -1), ("max_decrease", -1)]
)
def test_an_ecm_limit_narrower_than_canarys_does_not_load(end: str, by: int) -> None:
    raw = load_yaml(SPEC_FILE.read_text(encoding="utf-8"))
    table = next(t for t in raw["tables"] if t["table"] == "k_constant")
    table["ecm"][end] = table[end]
    rt.RamTables.model_validate(raw)  # as wide as CANary's own is enough
    table["ecm"][end] += by
    with pytest.raises(ValueError, match=f"the ECM's {end} is narrower"):
        rt.RamTables.model_validate(raw)


def test_the_ecms_limits_and_the_lean_limit_must_be_stated() -> None:
    raw = load_yaml(SPEC_FILE.read_text(encoding="utf-8"))
    del raw["tables"][0]["ecm"], raw["combined_lean"]["max_percent"]
    with pytest.raises(ValueError, match="2 validation errors"):
        rt.RamTables.model_validate(raw)


def test_the_ecms_limits_are_twice_canarys_step_and_one_step_more_at_each_end() -> None:
    """The operator's rule (2026-12-30), and the two ends that are physical."""
    physical = {("fuel_targets", "minimum"), ("intake_cam_target", "minimum")}
    physical.add(("intake_cam_target", "maximum"))
    for t in loaded().tables:
        down, up = t.max_decrease, t.max_increase
        # CANary's fuel target step was widened to 13 without a flash (operator, 2027-01-01).
        wide = 16 if t.table == "fuel_targets" else 2 * down
        assert (t.ecm.max_decrease, t.ecm.max_increase) == (wide, 2 * up)
        relative = t.step == "1024th"
        low = t.minimum - (t.minimum * down // 1024 if relative else down)
        high = t.maximum + (t.maximum * up // 1024 if relative else up)
        for end, value in (("minimum", low), ("maximum", high)):
            wanted = getattr(t, end) if (t.table, end) in physical else value
            assert getattr(t.ecm, end) == wanted, (t.table, end)


def test_a_relative_step_follows_the_size_of_the_cell() -> None:
    maf = next(t for t in loaded().tables if t.table == "maf_transfer_curve")
    assert maf.reach(1024) == (maf.max_decrease, maf.max_increase)
    assert maf.reach(51_200) == (50 * maf.max_decrease, 50 * maf.max_increase)
    assert maf.reach(0) == (0, 0)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"window__address": 0xFFFFB044}, "different RAM address"),
        ({"window__size": 0x400}, "not one whole map slot"),
        ({"window__address": 0x000E0000}, "greater than or equal"),
        ({"restart_marker__address": 0xFFFFB044}, "overlaps"),
        ({"service__identity": "55505256"}, "partial match"),
        ({"service__max_write_bytes": 58}, "less than or equal"),
    ],
)
def test_a_file_that_does_not_fit_the_program_does_not_load(
    change: dict[str, Any], message: str
) -> None:
    loaded()
    with pytest.raises(ValueError, match=message):
        loaded(**change)


def test_a_table_the_rom_map_will_not_export_cannot_be_listed() -> None:
    raw = load_yaml(SPEC_FILE.read_text(encoding="utf-8"))
    raw["refused"] = []
    raw["tables"][0]["table"] = "engine_torque_map"
    made = rt.RamTables.model_validate(raw)
    with pytest.raises(ValueError, match="not a verified, editable table"):
        rt.check_against_rom_map(made, rom_map())
