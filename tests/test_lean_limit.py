"""All RAM table changes together may lean high load only so far (W12.F3a)."""

from __future__ import annotations

import dataclasses
import functools
import time
from collections.abc import Callable, Iterable

import numpy as np
import pytest

from src.analysis import ram_tables as rt
from src.analysis.lean_limit import Leanest, LeanLimit
from src.decode.air_charge import air_charge_tp, fuel_comp_product, steady_state_bfs
from src.decode.target_phi_command import x_from_bfs
from tests.ram_table_builders import layout as slot_layout
from tests.receiver_builders import HOMES, LAYOUT, LIMITS, LOOKUPS, TABLES, base_image

TARGETS, COMP, K = "fuel_targets", "fuel_compensation", "k_constant"
SCALER, MAF, CAM = "injector_flow_scaler", "maf_transfer_curve", "intake_cam_target"
RPM = np.array(list(LOOKUPS[0xCAA5])) * 50.0
LOAD = np.array(list(LOOKUPS[0xC894]), dtype=float)
COMP_RPM = np.array(list(LOOKUPS[0xCACD])) * 50.0
FILL = np.array(list(LOOKUPS[0xCB29]), dtype=float)

Cells = dict[str, list[int]]


def _tune() -> Cells:
    """Stoichiometric up to load 93 below 4,000 rpm, rich above: the shape of the truck's."""
    light, heavy = [128, 128, 128], [148, 156, 160, 163, 163]
    fast = [150, 152, 156, 160, 163, 165, 168, 168]
    return {
        TARGETS: [cell for row in range(8) for cell in (light + heavy if row < 5 else fast)],
        COMP: [130 + (row + col) % 4 for row in range(16) for col in range(16)],
        K: [28_715],
        SCALER: [4_519],
        MAF: [204 if 0 < k < 7 else 62_215 * k**3 // 63**3 for k in range(64)],
        CAM: [150] * 256,
    }


FLASHED = _tune()


def window(cells: Cells) -> bytes:
    out = bytearray(rt.flashed_table(base_image(), LAYOUT))
    for placed in LAYOUT.placed:
        if placed.table.id in cells:
            width = placed.table.size // len(cells[placed.table.id])
            raw = b"".join(cell.to_bytes(width, "big") for cell in cells[placed.table.id])
            out[placed.offset : placed.end] = raw
    return bytes(out)


@functools.cache
def held() -> dict[str, bytes]:
    image = base_image()
    return LAYOUT.read_lean_inputs(lambda at, size: image[at : at + size])


def scaled(cells: Iterable[int], percent: float) -> list[int]:
    return [round(cell * (1 + percent / 100)) for cell in cells]


def worst(**changes: list[int]) -> Leanest:
    found = rt.combined_lean(
        layout=LAYOUT, flashed=window(FLASHED), target=window(FLASHED | changes), lean_inputs=held()
    )
    assert found is not None
    return found


def refusal(**changes: list[int]) -> rt.RamTableRefusalError | None:
    flashed = window(FLASHED)
    try:
        rt.plan_table_change(
            layout=LAYOUT,
            flashed=flashed,
            live=flashed,
            target=window(FLASHED | changes),
            lean_inputs=held(),
        )
    except rt.RamTableRefusalError as exc:
        return exc
    return None


def one_cell(table: str, at: int, by: Callable[[int], int]) -> list[int]:
    cells = list(FLASHED[table])
    cells[at] = by(cells[at])
    return cells


# --- known answers ---------------------------------------------------------------------


def test_one_table_a_little_lean_passes() -> None:
    changed = {SCALER: scaled(FLASHED[SCALER], -1.95)}
    assert refusal(**changed) is None
    assert worst(**changed).percent == pytest.approx(1.95, abs=0.01)


def test_the_whole_lean_step_of_k_passes_alone_and_nothing_with_it() -> None:
    """Less K also reads the target at a lighter load. That is not counted, or on the truck's
    tune, whose last two columns are one count apart, K could not be lowered at all."""
    k = {K: [28_715 - 574]}
    steep = [cell + 6 if at % 8 == 7 else cell for at, cell in enumerate(FLASHED[TARGETS])]
    assert LOAD[7] - LOAD[6] == 1
    flashed = window(FLASHED | {TARGETS: steep})
    rt.plan_table_change(
        layout=LAYOUT,
        flashed=flashed,
        live=flashed,
        target=window(FLASHED | {TARGETS: steep} | k),
        lean_inputs=held(),
    )
    assert worst(**k).percent == pytest.approx(2.0, abs=0.01)
    assert refusal(**k, **{COMP: [cell - 1 for cell in FLASHED[COMP]]}) is not None


def test_two_tables_a_little_lean_are_refused_together() -> None:
    flow, comp = scaled(FLASHED[SCALER], -1.95), [cell - 1 for cell in FLASHED[COMP]]
    refused = refusal(**{SCALER: flow, COMP: comp})
    assert refused is not None
    assert refused.reason == "combined_lean"
    found = worst(**{SCALER: flow, COMP: comp})
    assert found.parts[SCALER] == pytest.approx(-1.95, abs=0.01)
    # The whole is the product of what is listed, so nothing leans it unnamed.
    whole = np.prod([1 + part / 100 for part in found.parts.values()])
    assert (1 - whole) * 100 == pytest.approx(found.percent, abs=1e-6)


def test_the_refusal_says_where_how_much_and_which_tables() -> None:
    refused = refusal(
        **{
            SCALER: scaled(FLASHED[SCALER], -1.95),
            TARGETS: [max(128, c - 3) for c in FLASHED[TARGETS]],
        }
    )
    assert refused is not None
    said = refused.detail
    for part in (" rpm and ", "of the flashed tune's fuel", "the most allowed is 2 %"):
        assert part in said
    for table in (SCALER, TARGETS):
        assert TABLES[table].tree_label in said
    assert TABLES[MAF].tree_label not in said


def test_a_lean_step_offset_by_an_equal_rich_one_passes() -> None:
    # From 5,000 counts up, where rounding a cell is worth nothing.
    lean = [round(cell * 0.981) if cell > 5_000 else cell for cell in FLASHED[MAF]]
    comp = [cell - 1 for cell in FLASHED[COMP]]
    assert refusal(**{MAF: lean, COMP: comp}) is not None
    assert refusal(**{MAF: lean, COMP: comp, K: scaled(FLASHED[K], 1.9)}) is None
    assert refusal(**{MAF: lean, COMP: comp, SCALER: scaled(FLASHED[SCALER], 1.9)}) is None


@pytest.mark.parametrize("cell", [33, 38, 44, 50, 55, 60])
def test_a_single_full_load_airflow_cell_is_caught(cell: int) -> None:
    """With the scaler already near the limit, one cell is enough."""
    flow = scaled(FLASHED[SCALER], -1.0)
    maf = one_cell(MAF, cell, lambda raw: raw - raw * 20 // 1024)
    assert refusal(**{SCALER: flow}) is None
    refused = refusal(**{SCALER: flow, MAF: maf})
    assert refused is not None
    assert TABLES[MAF].tree_label in refused.detail


@pytest.mark.parametrize("row", range(8))
@pytest.mark.parametrize("col", [3, 5, 7])
def test_a_single_fuel_target_cell_is_caught(row: int, col: int) -> None:
    """At its whole weight. The last column is what full pedal reads at any load."""
    found = worst(**{TARGETS: one_cell(TARGETS, row * 8 + col, lambda raw: raw - 13)})
    was = FLASHED[TARGETS][row * 8 + col]
    assert was - 13 < LIMITS.combined_lean.leanest_target
    assert found.percent == pytest.approx(13 / was * 100, abs=1e-6)
    assert found.rpm == RPM[row]


def _full_load(cells: Iterable[int]) -> list[int]:
    """The flashed targets with these in the last column."""
    last = list(cells)
    return [last[at // 8] if at % 8 == 7 else cell for at, cell in enumerate(FLASHED[TARGETS])]


#: The truck's own full-load targets, flashed 2027-01-01: 10.9 to 11.5 AFR.
TRUCK = [168, 170, 171, 172, 167, 165, 164, 163]


def _truck_refusal(**changes: list[int]) -> rt.RamTableRefusalError | None:
    flashed = window(FLASHED | {TARGETS: _full_load(TRUCK)})
    target = window(FLASHED | {TARGETS: _full_load(TRUCK)} | changes)
    try:
        rt.plan_table_change(
            layout=LAYOUT, flashed=flashed, live=flashed, target=target, lean_inputs=held()
        )
    except rt.RamTableRefusalError as exc:
        return exc
    return None


def test_a_rich_full_load_cell_may_go_to_the_leanest_target_and_no_further() -> None:
    """7.6 % off the 172 cell, and it asks for the same 11.8 as the rest."""
    assert _truck_refusal(**{TARGETS: _full_load([159] * 8)}) is None
    for row in range(8):
        cells = [159] * 8
        cells[row] = 158
        refused = _truck_refusal(**{TARGETS: _full_load(cells)})
        assert refused is not None, row
        assert refused.reason in ("combined_lean", "too_far")


def test_the_other_tables_keep_their_2_percent_beside_a_lowered_target() -> None:
    lean = {TARGETS: _full_load([159] * 8)}
    assert _truck_refusal(**lean, **{SCALER: scaled([4_519], -1.9)}) is None
    both = {SCALER: scaled([4_519], -1.9), COMP: [cell - 1 for cell in FLASHED[COMP]]}
    refused = _truck_refusal(**lean, **both)
    assert refused is not None
    assert refused.reason == "combined_lean"
    assert TABLES[TARGETS].tree_label not in refused.detail  # it is not what adds up


def test_a_target_already_leaner_than_the_floor_still_counts() -> None:
    """Part load, 148 counts: below 159 before and after, so 2 % is all it may move."""
    assert refusal(**{TARGETS: one_cell(TARGETS, 3, lambda raw: raw - 2)}) is None
    assert refusal(**{TARGETS: one_cell(TARGETS, 3, lambda raw: raw - 4)}) is not None


def test_a_floor_below_high_load_does_not_load() -> None:
    raw = LIMITS.combined_lean.model_dump() | {"leanest_target": 129}
    with pytest.raises(ValueError, match="leaner than where high load starts"):
        LeanLimit.model_validate(raw)


def test_full_pedal_reads_the_last_column_at_a_lower_load() -> None:
    """One airflow cell that a load of 100 uses at 1,200 rpm, and the last column there."""
    targets = {TARGETS: [163] * 64}
    flashed = window(FLASHED | targets)
    leaner = {TARGETS: [158 if at == 7 else 163 for at in range(64)]}
    maf = {MAF: one_cell(MAF, 28, lambda raw: raw - raw * 20 // 1024)}
    found = rt.combined_lean(
        layout=LAYOUT,
        flashed=flashed,
        target=window(FLASHED | leaner | maf),
        lean_inputs=held(),
    )
    assert found is not None
    assert (found.full_pedal, found.rpm) == (True, 1200)
    assert 90 <= found.load <= 112
    assert found.percent == pytest.approx((1 - 158 / 163 * (1 - 20 / 1024)) * 100, abs=0.02)


def test_a_single_fuel_comp_cell_is_caught() -> None:
    """At every rpm, in the columns high load can be in."""
    for row in range(2, 16):  # 1,200 rpm up
        for col in range(7, 16):
            comp = one_cell(COMP, row * 16 + col, lambda raw: raw - 3)
            assert worst(**{COMP: comp}).percent > 2.2, (row, col)


def test_light_load_is_not_limited() -> None:
    """Closed loop corrects it. The same cells further up are refused."""
    light = [
        cell - 5 if FILL[at % 16] < 112 else cell  # below the least fill high load comes with
        for at, cell in enumerate(FLASHED[COMP])
    ]
    assert worst(**{COMP: light}).percent == pytest.approx(0, abs=1e-9)
    # Up to a load of 90 at 1,200 rpm, where the target is still stoichiometric.
    idle = [cell - cell * 20 // 1024 if at < 26 else cell for at, cell in enumerate(FLASHED[MAF])]
    assert idle != FLASHED[MAF]
    assert worst(**{MAF: idle}).percent == pytest.approx(0, abs=1e-9)
    assert worst(**{COMP: [cell - 5 for cell in FLASHED[COMP]]}).percent > 2


def test_richer_is_never_refused() -> None:
    for table, percent in ((K, 2.9), (SCALER, 2.9), (COMP, 4), (TARGETS, 6), (MAF, 1)):
        richer = [min(cell, 62_215) for cell in scaled(FLASHED[table], percent)]
        if table == MAF:  # the flat start of the curve: a step there would make it fall
            richer[:12] = FLASHED[MAF][:12]
        assert refusal(**{table: richer}) is None, table
        assert worst(**{table: richer}).percent <= 0, table


def test_a_change_of_no_fuel_table_is_not_looked_at() -> None:
    flashed = window(FLASHED)
    target = window(FLASHED | {CAM: [152] * 256})
    assert (
        rt.combined_lean(layout=LAYOUT, flashed=flashed, target=target, lean_inputs=held()) is None
    )


def test_going_back_is_allowed_whatever_the_flash_holds() -> None:
    """Axes that make no sense refuse every other fuel change, and say so."""
    flashed, lean = window(FLASHED), window(FLASHED | {SCALER: [4_500]})
    broken = held() | {"fuel_targets_rpm_axis": bytes(8)}
    back = rt.plan_table_change(
        layout=LAYOUT, flashed=flashed, live=lean, target=flashed, lean_inputs=broken
    )
    assert back.restores_flashed
    with pytest.raises(rt.RamTableRefusalError, match="fuel_targets_rpm_axis") as caught:
        rt.plan_table_change(
            layout=LAYOUT, flashed=flashed, live=flashed, target=lean, lean_inputs=broken
        )
    assert caught.value.reason == "lean_limit_unknown"


def test_the_percentage_comes_from_the_file() -> None:
    """A tighter number refuses what the file's own passes."""
    changed = {SCALER: scaled([4_519], -1.5)}
    assert refusal(**changed) is None
    tight = dataclasses.replace(
        LAYOUT, lean=LIMITS.combined_lean.model_copy(update={"max_percent": 1.0})
    )
    with pytest.raises(rt.RamTableRefusalError, match="the most allowed is 1 %"):
        rt.plan_table_change(
            layout=tight,
            flashed=window(FLASHED),
            live=window(FLASHED),
            target=window(FLASHED | changed),
            lean_inputs=held(),
        )


# --- against the ECM's own arithmetic --------------------------------------------------


def _fuel(
    cells: Cells, rpm: np.ndarray, fill: np.ndarray, reading: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Load, target, target at full pedal and fuel, one point at a time, written apart from
    the module: bilinear lookups on a dense grid."""

    def lookup(table: str, rows: np.ndarray, cols: np.ndarray, r: np.ndarray, c: np.ndarray):  # type: ignore[no-untyped-def]
        grid = np.array(cells[table], dtype=float).reshape(len(rows), len(cols))
        at_r = np.interp(r, rows, np.arange(len(rows)))
        at_c = np.interp(c, cols, np.arange(len(cols)))
        r0, c0 = np.floor(at_r).astype(int), np.floor(at_c).astype(int)
        r1, c1 = np.minimum(r0 + 1, len(rows) - 1), np.minimum(c0 + 1, len(cols) - 1)
        fr, fc = at_r - r0, at_c - c0
        top = grid[r0, c0] * (1 - fc) + grid[r0, c1] * fc
        return top * (1 - fr) + (grid[r1, c0] * (1 - fc) + grid[r1, c1] * fc) * fr

    air = np.interp(reading, np.arange(64), cells[MAF])
    comp = lookup(COMP, COMP_RPM, FILL, rpm, fill) / 128
    # K x airflow x 226/256 / (3 x speed word) x 0x23CB/65536 x 4, speed word 8 per 12.5 rpm.
    schedule = cells[K][0] * air * comp * 226 / 256 / (3 * rpm * 8 / 12.5) * 0x23CB / 65536 * 4
    schedule = np.minimum(schedule, 0xFF00)
    load = np.minimum(schedule * 128 / 44_019, 255)
    target = lookup(TARGETS, RPM, LOAD, rpm, load)
    full = lookup(TARGETS, RPM, LOAD, rpm, np.full_like(rpm, 255.0))
    return load, target, full, schedule * cells[SCALER][0]


CHANGES: dict[str, dict[str, list[int]]] = {
    "K": {K: [28_715 - 200]},
    "one airflow cell": {MAF: one_cell(MAF, 36, lambda raw: raw - raw * 20 // 1024)},
    "Fuel Comp": {COMP: [cell - 1 for cell in FLASHED[COMP]]},
    "targets": {TARGETS: [cell - (at % 3) for at, cell in enumerate(FLASHED[TARGETS])]},
    "all of them": {
        K: [28_715 - 100],
        MAF: scaled(FLASHED[MAF], -0.5),
        SCALER: [4_500],
        COMP: [cell - at % 2 for at, cell in enumerate(FLASHED[COMP])],
        TARGETS: [cell - (at % 4 == 0) for at, cell in enumerate(FLASHED[TARGETS])],
    },
    "against each other": {K: [28_715 - 300], SCALER: [4_600], MAF: scaled(FLASHED[MAF], 0.4)},
}


@pytest.mark.parametrize("name", CHANGES)
def test_no_random_point_is_leaner_than_the_one_reported(name: str) -> None:
    """300,000 of them, worked out another way. The scan may miss a peak by 0.1 %."""
    cells = FLASHED | CHANGES[name]
    cells = {
        table: [max(128, c) if table == TARGETS else c for c in v] for table, v in cells.items()
    }
    rng = np.random.default_rng(11)
    rpm, fill = rng.uniform(1200, 6400, 300_000), rng.uniform(128, 255, 300_000)
    reading = rng.uniform(0, 63, 300_000)
    limit = LIMITS.combined_lean
    load, target, full, fuel = _fuel(FLASHED, rpm, fill, reading)
    _, _, full_new, fuel_new = _fuel(cells, rpm, fill, reading)
    # The new targets where the flashed tables read them.
    target_new = _fuel(FLASHED | {TARGETS: cells[TARGETS]}, rpm, fill, reading)[1]
    # One that still asks for 11.8 or richer is not counted as leaner.
    target_new = np.where(target_new >= 159, np.maximum(target_new, target), target_new)
    full_new = np.where(full_new >= 159, np.maximum(full_new, full), full_new)
    with np.errstate(invalid="ignore"):
        normal = (fuel_new * target_new / (fuel * target))[
            (target >= limit.target_from) & (load >= LOAD[0])
        ]
        pedal = (fuel_new * full_new / (fuel * full))[
            (load >= limit.full_pedal.load_from) & (fill >= limit.full_pedal.fuel_comp_load_from)
        ]
    leanest = (1 - min(normal.min(), pedal.min())) * 100
    found = worst(**{table: v for table, v in cells.items() if v != FLASHED[table]})
    assert found.percent >= leanest - 0.1
    assert found.percent <= leanest + 0.35  # it stands on the peaks, random points beside them


def test_the_load_is_the_firmwares_own() -> None:
    """The decoded integer kernels, at the point reported, within a count of rounding."""
    flat = {COMP: [128] * 256}
    flashed = window(FLASHED | flat)
    for k in (28_715 - 200, 28_715 - 400):
        found = rt.combined_lean(
            layout=LAYOUT,
            flashed=flashed,
            target=window(FLASHED | flat | {K: [k]}),
            lean_inputs=held(),
        )
        assert found is not None
        speed = round(found.rpm / 12.5 * 8)
        # The air that gives this load, by bisection on the kernel itself.
        low, high = 0, 0xFFFF
        while low < high:
            air = (low + high) // 2
            made = _bfs(air, 28_715, speed)
            low, high = (air + 1, high) if made < found.schedule else (low, air)
        x = x_from_bfs(_bfs(low, 28_715, speed), 44_019, shift=7, cap=255)
        assert abs(x - found.load) <= 1
        lean = 1 - _bfs(low, k, speed) / _bfs(low, 28_715, speed)
        assert lean * 100 == pytest.approx(-found.parts[K], abs=0.05)


def _bfs(air: int, k: int, speed: int) -> int:
    tp = air_charge_tp(air, k, speed, flow_multiplier=226, speed_multiplier=3).tp
    return steady_state_bfs(fuel_comp_product(tp, 128), 0xFF)


# --- both programs, and the cost -------------------------------------------------------


def test_the_other_tuners_program_is_held_to_it_too() -> None:
    """There the MAF curve and the scaler are flash: read, and the same before and after."""
    layout, image = slot_layout(), base_image()
    names = {source.name for source in layout.lean_sources}
    assert {MAF, SCALER} <= names
    assert not {MAF, SCALER} & {source.name for source in LAYOUT.lean_sources}
    assert {placed.table.id for placed in layout.placed} >= {TARGETS, COMP, K}
    inputs = layout.read_lean_inputs(lambda at, size: image[at : at + size])
    assert inputs[MAF] == image[HOMES[MAF][0] : HOMES[MAF][0] + 128]


def test_it_is_cheap_enough_for_a_request() -> None:
    """About 13 ms on the laptop; a generous bound, so a loaded machine does not fail it."""
    changed = {K: [28_600], MAF: scaled(FLASHED[MAF], -0.2)}
    worst(**changed)
    took = []
    for _ in range(5):
        start = time.perf_counter()
        worst(**changed)
        took.append(time.perf_counter() - start)
    assert min(took) < 0.25
