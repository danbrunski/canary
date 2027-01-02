"""A tune re-spaced for a new load scale reads the same at the same air (W12.F5).

The first half runs on a made-up image. The second runs Nissan's own lookups in the
interpreter on the operator's ROM and on that ROM re-spaced, so it needs it."""

from __future__ import annotations

import functools
from bisect import bisect_left
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from src.analysis.canary_program import CanaryProgram, canary_rom_map, programs_under
from src.analysis.load_scale import (
    LOAD_SCALE_FILE,
    LoadScale,
    LoadScaleRefusalError,
    Respacing,
    check,
    check_points,
    load_load_scale,
    respace,
    spec_edits,
)
from src.analysis.rom_edit_spec import parse_edit_spec, resolve_edits
from src.analysis.rom_effects import CellEdit, make_candidate
from src.paths import DATA_DIR
from src.yaml_load import load_yaml
from tests.rom_fixtures import IMAGE_SIZE, PROFILE, bench_conversion_tune, xterra_map
from tests.sh2_interpreter import Sh2
from tools import load_scale as cli

OLD, NEW = 44_019, 53_000
SPEC = load_load_scale(PROFILE / LOAD_SCALE_FILE)
MAP = xterra_map()


def _put(image: bytearray, name: str, values: list[int], slot: int | None = None) -> None:
    table = MAP.table(name)
    width = {"u8": 1, "be16": 2}[table.dtype]
    start = MAP.table_address(table, slot)
    image[start : start + table.size] = b"".join(v.to_bytes(width, "big") for v in values)


@pytest.fixture(scope="module")
def made_up() -> bytes:
    """Every declared table filled with a slope on rising axes; no ROM bytes."""
    image = bytearray(IMAGE_SIZE)
    for name in (SPEC.scale.table, *SPEC.scale.copies):
        for slot in MAP.table_slots(MAP.table(name)):
            _put(image, name, [OLD], slot)
    for reader in SPEC.readers:
        table = MAP.table(reader.table)
        for axis, count in ((table.axes.cols, table.cols), (table.axes.rows, table.rows)):
            if axis is not None:
                _put(image, axis, [128 * (i + 1) // count for i in range(count)])
        values = [40 + 3 * c + r for r in range(table.rows) for c in range(table.cols)]
        if table.dtype == "be16" and table.size > 2:
            values = [0x8000 + 30 * v for v in values]
        _put(image, table.id, values, None if table.slot_offset is None else 1)
    return bytes(image)


@pytest.fixture(scope="module")
def respaced(made_up: bytes) -> Respacing:
    return respace(made_up, MAP, SPEC, NEW, slot=1)


def _changed(spec: LoadScale, **change: Any) -> LoadScale:
    return LoadScale.model_validate(spec.model_dump() | change)


def test_the_same_scale_changes_nothing(made_up: bytes) -> None:
    same = respace(made_up, MAP, SPEC, OLD, slot=1)
    assert same.edits == []
    assert same.image == made_up


def test_a_straight_tune_reads_the_same_within_a_count(respaced: Respacing) -> None:
    """A slope has no corners to lose, so only rounding and the coarser load byte are left."""
    for table in respaced.tables:
        if table.treatment == "respace" and table.table != "measured_torque_map":
            assert abs(table.check.worst_error) <= 1, table.table


def test_a_scale_changed_alone_fails_the_check(made_up: bytes) -> None:
    alone = make_candidate(
        made_up, MAP, [CellEdit("load_point_scaler", 0, 0, NEW)], base_label="wrong"
    ).image
    found = {c.table: c for c in check(made_up, alone, MAP, SPEC, slot=1)}
    for name in ("fuel_targets", "timing_trim_a", "intake_cam_target", "measured_torque_map"):
        assert abs(found[name].worst_error) > 1, name
    assert found["hot_enrich_load_limits"].schedule_off > 1_000
    assert abs(found["expected_load_rpm_curve"].rounding_pct) > 10


def test_a_re_spacing_with_one_wrong_cell_fails_the_check(
    made_up: bytes, respaced: Respacing
) -> None:
    table = MAP.table("timing_trim_a")
    at = MAP.table_address(table, 1) + 6 * table.cols + 5
    wrong = bytearray(respaced.image)
    wrong[at] += 9
    found = {c.table: c for c in check(made_up, bytes(wrong), MAP, SPEC, slot=1)}
    worst = found["timing_trim_a"].worst
    assert worst is not None and worst.error >= 8 and worst.row == 6


def test_the_last_column_stays_and_what_is_above_the_old_scale_is_listed(
    made_up: bytes, respaced: Respacing
) -> None:
    for table in respaced.tables:
        if table.treatment != "respace":
            continue
        cols = MAP.table(table.table).cols
        assert not [e for e in table.edits if e.col == cols - 1], table.table
        assert table.carried[-1].column == cols - 1
    trim = next(t for t in respaced.tables if t.table == "timing_trim_a")
    start = MAP.table_address(MAP.table("timing_trim_a"), 1)
    assert [c.column for c in trim.carried] == [13, 14, 15]
    assert trim.carried[-1].schedule == NEW
    for carried in trim.carried:
        assert respaced.image[start + carried.column] == made_up[start + 15]


def test_a_flag_moves_with_the_load_it_was_set_at(made_up: bytes) -> None:
    """Bit 7 of a trim cell is not part of its value: the ECM takes it from the cell at or
    below the load, so it moves by whole columns and the value never carries into it."""
    image = bytearray(made_up)
    start = MAP.table_address(MAP.table("timing_trim_a"), 1)
    for column in range(5, 16):  # from X = 48
        image[start + column] |= 0x80
    result = respace(bytes(image), MAP, SPEC, NEW, slot=1)
    trim = next(t for t in result.tables if t.table == "timing_trim_a")
    assert trim.flag_cells == ((0, 4),)  # X = 40 at the new scale is X = 48.2 at the old
    row = result.image[start : start + 16]
    assert [bool(v & 0x80) for v in row] == [False] * 4 + [True] * 12
    assert abs(trim.check.worst_error) <= 1
    assert trim.check.schedule_off < 2 * NEW // 128


def test_a_moved_axis_keeps_every_cell(made_up: bytes) -> None:
    axis = "fuel_targets_bfs_axis"
    result = respace(made_up, MAP, SPEC, NEW, slot=1, move_axes=[axis])
    fuel = next(t for t in result.tables if t.table == "fuel_targets")
    assert fuel.edits == () and fuel.carried == ()
    assert {e.table for e in result.axis_edits} == {axis}
    assert fuel.check.worst_error == fuel.moved_axis_error
    assert abs(fuel.columns[-1] - OLD) < NEW / 128


@pytest.mark.parametrize(
    ("scale", "axes", "reason"),
    [
        (OLD - 1, [], "scale_out_of_range"),
        (0x10000, [], "scale_out_of_range"),
        (NEW, ["timing_trim_load_axis"], "axis_not_movable"),
    ],
)
def test_a_request_it_cannot_meet_is_refused(
    made_up: bytes, scale: int, axes: list[str], reason: str
) -> None:
    with pytest.raises(LoadScaleRefusalError) as refused:
        respace(made_up, MAP, SPEC, scale, slot=1, move_axes=axes)
    assert refused.value.reason == reason


def test_an_image_or_a_table_it_does_not_know_is_refused(made_up: bytes) -> None:
    def reason(spec: LoadScale, image: bytes = made_up) -> str:
        with pytest.raises(LoadScaleRefusalError) as refused:
            respace(image, MAP, spec, NEW, slot=1)
        return refused.value.reason

    other = bytearray(made_up)
    _put(other, "load_point_scaler", [48_500])
    assert reason(SPEC, bytes(other)) == "scale_mismatch"
    level = bytearray(made_up)
    _put(level, "intake_cam_load_axis", [64] * 16)
    assert reason(SPEC, bytes(level)) == "axis_not_rising"
    # Leave one table on a load axis out of the declaration, or name one the map lacks.
    readers = [r for r in SPEC.model_dump()["readers"] if r["table"] != "timing_trim_b"]
    assert reason(_changed(SPEC, readers=readers)) == "table_not_declared"
    renamed = [
        r | ({"table": "no_such_table"} if r["table"] == "fuel_targets" else {})
        for r in SPEC.model_dump()["readers"]
    ]
    assert reason(_changed(SPEC, readers=renamed)) == "table_unknown"


def test_the_edits_are_a_valid_edit_spec(made_up: bytes, respaced: Respacing) -> None:
    edits = spec_edits(respaced, MAP, made_up)
    spec = parse_edit_spec(
        {
            "schema_version": 1,
            "base": {"file": "tune.bin", "sha256": "0" * 64},
            "label": "load scale",
            "edits": edits,
        }
    )
    resolved = resolve_edits(spec, MAP, made_up)
    # The made-up trims have no flags, so nothing is left out.
    assert set(resolved) == set(respaced.edits)


@pytest.mark.parametrize("program", programs_under(DATA_DIR), ids=lambda p: p.receiver.version)
def test_every_reader_is_also_a_table_of_canarys_own_rom(
    made_up: bytes, program: CanaryProgram
) -> None:
    own = canary_rom_map(MAP, program)
    image = bytearray(made_up)
    for reader in SPEC.readers:  # the slot tables at the addresses this program reads
        table, home = MAP.table(reader.table), own.table(reader.table)
        if table.slot_offset is not None:
            start, to = MAP.table_address(table, 1), own.table_address(home, None)
            image[to : to + table.size] = made_up[start : start + table.size]
    result = respace(bytes(image), own, SPEC, NEW, slot=None)
    assert {e.slot for e in result.edits} == {None}
    assert abs(next(t for t in result.tables if t.table == "fuel_targets").check.worst_error) <= 1


def test_the_tool_reports_and_writes_a_spec_outside_the_checkout(
    made_up: bytes, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = tmp_path / "tune.bin"
    image.write_bytes(made_up)
    out = tmp_path / "edits.yaml"
    common = ["--profile", "nissan-xterra-2008", "--image", str(image)]
    assert cli.main([*common, "--scale", str(NEW), "--out", str(out)]) == 0
    assert "columns 20.4% wider" in capsys.readouterr().out
    assert parse_edit_spec(load_yaml(out.read_text())).edits
    assert cli.main([*common, "--scale", str(NEW), "--out", str(PROFILE / "x.yaml")]) == 2
    assert "inside_checkout" in capsys.readouterr().err
    assert cli.main([*common, "--scale", "40000"]) == 2
    assert "scale_out_of_range" in capsys.readouterr().err
    assert not (PROFILE / "x.yaml").exists()


# -- Nissan's own code -----------------------------------------------------------------------

RPM_WORD, RPM_50, RPM_25, X_NOW, X, SCHEDULE = (
    0xFFFF11D8,
    0xFFFF11CA,
    0xFFFF11CF,
    0xFFFF104E,
    0xFFFF103E,
    0xFFFF1038,
)
SLOT_1, SLOT_RAM = 0x0E0000, 0xFFFFB040
#: Engine speeds and base fuel schedules on no table's breakpoints as well as on them.
SPEEDS = (800, 1_437, 3_212, 4_000)
SCHEDULES = range(3_000, 62_000, 2_170)


@pytest.fixture(scope="module")
def tune() -> bytes:
    image = bench_conversion_tune()
    if image is None:
        pytest.skip("the operator's ROM images are not on this machine")
    return image


@pytest.fixture(scope="module")
def tune_respaced(tune: bytes) -> Respacing:
    return respace(tune, MAP, SPEC, NEW, slot=1)


@pytest.fixture(scope="module")
def alone(tune: bytes) -> bytes:
    """The tune with its scale changed and nothing else."""
    edit = CellEdit("load_point_scaler", 0, 0, NEW)
    return make_candidate(tune, MAP, [edit], base_label="wrong").image


@functools.lru_cache(maxsize=8)
def _slot_in_ram(image: bytes) -> dict[int, int]:
    return {SLOT_RAM + k: v for k, v in enumerate(image[SLOT_1 : SLOT_1 + 0x800])}


def _ecm(image: bytes, rpm: int, schedule: int, **ram: int) -> Sh2:
    """The ECM's RAM at one engine speed and load, the load point made with the image's scale."""
    cpu = Sh2(image)
    cpu.ram.update(_slot_in_ram(image))
    scale = int.from_bytes(image[0x9416:0x9418], "big")
    load = min(255, schedule * 128 // scale)
    word = round(rpm / 12.5)
    cpu.store(RPM_WORD, 2, word)
    cpu.store(RPM_50, 1, word // 4)
    cpu.store(RPM_25, 1, word // 2)
    cpu.store(X, 1, load)
    cpu.store(X_NOW, 1, load)
    cpu.store(SCHEDULE, 2, schedule)
    for name, value in ram.items():
        cpu.store(int(name[1:], 16), 1, value)
    return cpu


def _fuel_target(image: bytes, rpm: int, schedule: int) -> int:
    """The 8 x 8 lookup the target code calls, with the arguments it passes."""
    cpu = _ecm(image, rpm, schedule)
    cpu.r[4], cpu.r[5], cpu.r[6] = SLOT_RAM + 0x220, 0xCAA5, 0xC894
    cpu.r[7] = cpu.load(RPM_WORD, 2)
    cpu.r[15] -= 4
    cpu.store(cpu.r[15] + 3, 1, cpu.load(X, 1))
    cpu.call(0x0269AC)
    return cpu.r[0] & 0xFF


def _routine(address: int, answer: int, mask: int = 0xFF, **ram: int) -> Callable[..., int]:
    def read(image: bytes, rpm: int, schedule: int) -> int:
        cpu = _ecm(image, rpm, schedule, **ram)
        cpu.call(address)
        return cpu.load(answer, 1) & mask

    return read


WARM = {"_FFFF1079": 0x90, "_FFFF1077": 0xC0}
READERS = {
    "fuel_targets": _fuel_target,
    "timing_trim_a": _routine(0x04E6D8, 0xFFFF1777, 0x7F, **WARM),
    "intake_cam_target": _routine(0x0C5684, 0xFFFF1ECC, **WARM),
    "intake_cam_target_cold": _routine(0x0C5684, 0xFFFF1ED0, **WARM),
    "base_timing_rate_map": _routine(0x04BA6C, 0xFFFF15DB, **WARM),
    "transient_enrich_load_map": _routine(0x053400, 0xFFFF1A16, **WARM),
    # Halved by the routine, so its difference is at most the table's.
    "wall_film_load_curve": _routine(0x052DBE, 0xFFFF1610, _FFFF1D0E=0xFF),
}


@pytest.mark.parametrize("table", READERS)
def test_nissans_lookup_differs_by_no_more_than_the_report_says(
    tune: bytes, tune_respaced: Respacing, alone: bytes, table: str
) -> None:
    read = READERS[table]
    worst = abs(next(t for t in tune_respaced.tables if t.table == table).check.worst_error)
    points = [(rpm, schedule) for rpm in SPEEDS for schedule in SCHEDULES]
    before = [read(tune, *p) for p in points]
    after = [read(tune_respaced.image, *p) for p in points]
    unspaced = [read(alone, *p) for p in points]
    apart = max(abs(a - b) for a, b in zip(before, after, strict=True))
    assert apart <= worst
    # Known answer the other way: the scale on its own moves this lookup further than that.
    assert max(abs(a - b) for a, b in zip(before, unspaced, strict=True)) > apart
    if table == "timing_trim_a":
        assert worst <= 2


def test_full_pedal_reads_the_same_column_before_and_after(
    tune: bytes, tune_respaced: Respacing
) -> None:
    trims = _routine(0x04E6D8, 0xFFFF1777, **WARM, _FFFF2841=1)
    cam = _routine(0x0C5684, 0xFFFF1ECC, **WARM, _FFFF2841=1)
    for rpm in SPEEDS:
        for schedule in (9_000, 30_000, 47_000, 58_000):
            for read in (trims, cam):
                assert read(tune, rpm, schedule) == read(tune_respaced.image, rpm, schedule)


def test_knock_control_covers_the_same_air(
    tune: bytes, tune_respaced: Respacing, alone: bytes
) -> None:
    """Bit 7 of the timing lookup lets knock control retard; it has to start at the same load."""
    read = _routine(0x04E6D8, 0xFFFF1777, 0x80, **WARM)

    def starts(image: bytes) -> int:
        return 12_000 + bisect_left(
            range(12_000, 25_000), True, key=lambda s: bool(read(image, 3_212, s))
        )

    assert abs(starts(tune) - starts(tune_respaced.image)) < NEW // 128
    assert starts(alone) - starts(tune) > 3_000


def test_the_torque_from_load_moves_with_the_scale_and_the_throttles_limit_does_not(
    tune: bytes, tune_respaced: Respacing, alone: bytes
) -> None:
    """0x9416 reaches the torque model twice. Neither changes the torque limit the throttle
    follows; re-spaced, the torque reported on CAN keeps its value too."""

    def torques(image: bytes, schedule: int) -> tuple[int, int, int]:
        cpu = _ecm(image, 3_000, schedule)
        cpu.store(0xFFFF11D2, 2, 1_000)
        cpu.store(0xFFFF1902, 2, 1_000)
        cpu.store(0xFFFF4C30, 2, 0x6000)
        for routine in (0x065F4C, 0x0661EC, 0x07BB3C, 0x07BC58):
            cpu.call(routine)
        return cpu.load(0xFFFF1AF2, 2), cpu.load(0xFFFF1AE8, 2), cpu.load(0xFFFF37A2, 2)

    for schedule in range(9_000, 61_000, 4_000):
        load, loss, limit = torques(tune, schedule)
        assert torques(alone, schedule)[2] == limit
        now = torques(tune_respaced.image, schedule)
        assert now[2] == limit
        assert abs(now[0] - load) < 150 and abs(now[1] - loss) <= 8
    assert abs(torques(alone, 33_000)[0] - torques(tune, 33_000)[0]) > 300


def test_the_torque_column_goes_to_its_end_at_52_429_whatever_the_scale(
    tune: bytes, alone: bytes
) -> None:
    (source,) = [i for i in SPEC.inputs if i.id == "torque_column"]
    for image, scale in ((tune, OLD), (alone, NEW)):
        for schedule in (30_000, 52_428, 52_429, 60_000):
            cpu = _ecm(image, 3_000, schedule)
            cpu.call(0x065F4C)
            assert cpu.load(0xFFFF171E, 2) == source.value(schedule, scale)


def test_logged_points_read_the_same(tune: bytes, tune_respaced: Respacing) -> None:
    """A drive with the highest load on record, at its own engine speeds and loads."""
    drive = (
        Path.home() / "canary-data/sessions/nissan-xterra-2008/_capture-tuning-2026-12-28T160946"
    )
    if not drive.is_dir():
        pytest.skip("the drive is not on this machine")
    points = cli.logged_points(drive, SPEC)
    assert len(points) > 1_000 and max(load for _, load in points) > 49_000
    held = check_points(tune, tune_respaced.image, MAP, SPEC, points, slot=1)
    assert abs(held["timing_trim_a"].worst_error) <= 2
    axes = ["fuel_targets_bfs_axis", "base_timing_rate_load_axis"]
    moved = respace(tune, MAP, SPEC, NEW, slot=1, move_axes=axes).image
    found = check_points(tune, moved, MAP, SPEC, points, slot=1)
    assert abs(found["fuel_targets"].worst_error) <= 4
    assert abs(found["base_timing_rate_map"].worst_error) <= 2
    assert found["fuel_targets"].over_one_count < held["fuel_targets"].over_one_count


def test_base_timing_keeps_its_value_only_when_its_axis_moves(
    tune: bytes, tune_respaced: Respacing
) -> None:
    """Both 4 x 4 maps bend between today's breakpoints, and the ECM divides by one of them, so
    cells re-spaced on the old axis give more advance at high load."""
    axis = "base_timing_rate_load_axis"
    moved = respace(tune, MAP, SPEC, NEW, slot=1, move_axes=[axis]).image

    def advance(image: bytes, rpm: int, schedule: int) -> int:
        cpu = _ecm(image, rpm, schedule, **WARM)
        cpu.store(0xFFFF1B24, 2, 0x5000)
        cpu.r[4], cpu.r[5], cpu.r[6] = 0x9B89, 0xC890, 0xC88C
        cpu.r[7] = cpu.load(RPM_WORD, 2)
        cpu.r[15] -= 4
        cpu.store(cpu.r[15] + 3, 1, cpu.load(X, 1))
        cpu.call(0x026934)
        cpu.store(0xFFFF10EB, 1, cpu.r[0] & 0xFF)
        for routine in (0x04B9D0, 0x04BA52, 0x04BA6C, 0x04BC5A):
            cpu.call(routine)
        return cpu.load(0xFFFF27C6, 1)

    points = [(rpm, at) for rpm in (1_600, 3_200, 4_000) for at in range(8_000, 50_000, 4_000)]
    before = [advance(tune, *p) for p in points]
    held = [advance(tune_respaced.image, *p) - b for p, b in zip(points, before, strict=True)]
    kept = [advance(moved, *p) - b for p, b in zip(points, before, strict=True)]
    assert max(held) == 3
    assert max(abs(k) for k in kept) <= 1
