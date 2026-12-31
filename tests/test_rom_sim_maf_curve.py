"""A MAF curve edit, simulated (E09.8).

The curve turns the sensor reading into the airflow the ECM works with. An edit to it
changes what the ECM believes, never the air. So a point's airflow (the base ROM's report)
goes back through the base's curve to the reading, and out through the candidate's.

Known answers: the whole curve +5 % is K +5 % (the schedule is K x airflow), one cell moves
only the readings between its neighbors, and the same curve is the same numbers exactly.
Each runs on a made-up curve and, where it is on this machine, on the truck's tune.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest

from src.analysis import rom_editor
from src.analysis.fuel_comp_rom import FuelCompRomRefusalError
from src.analysis.paired_scenarios import (
    MAF_CURVE_EDIT_STATEMENT,
    MAF_CURVE_TABLE,
    NOT_SIMULATED_PREFIX,
    OUTPUTS,
    PLANT_CURVE_NOT_FOUND,
    OperatingPoint,
    PairedResult,
    SimKit,
    load_kit,
    run_paired,
)
from src.analysis.rom_edit_spec import BaseImage
from src.analysis.rom_effects import CellEdit, make_candidate
from src.analysis.rom_image import sha256_hex
from src.analysis.rom_sim_base import with_plant_curve
from src.analysis.rom_sim_world import SimWorld
from src.analysis.sim_contract import SimulationRefusalError
from src.analysis.sim_design import SimDesignRefusalError
from src.analysis.sim_montecarlo import MonteCarloDesign, MonteCarloResult, run_monte_carlo
from src.decode.air_charge import (
    MafCurveFlatError,
    MafCurveNotMonotonicError,
    MafCurveOffEndError,
    MafCurveReadingError,
    WordInterval,
    maf_curve_word,
    maf_word_interval,
    reread_airflow,
    reread_interval,
)
from tests.rom_fixtures import PROFILE, bench_conversion_tune, operator_image
from tests.sim_builders import (
    CRUISE,
    WOT,
    build_kit_and_image,
    design_grid,
    fitted_through,
    paired_scenario,
    request,
    with_maf_curve,
)
from tests.twin_builders import MAF_CURVE

#: g/s per airflow word (cal 0x83E9 = 149).
GPS_PER_WORD = 149 / 25_600
UNFLASHED = {"status": "unrecognised", "revision": None, "reference": None}


@dataclasses.dataclass(frozen=True)
class Tune:
    kit: SimKit
    image: bytes

    @property
    def curve(self) -> tuple[int, ...]:
        at = self.address(MAF_CURVE_TABLE, None)
        raw = self.image[at : at + 128]
        return tuple(int.from_bytes(raw[k : k + 2], "big") for k in range(0, 128, 2))

    def address(self, table: str, slot: int | None) -> int:
        return self.kit.rom_map.table_address(self.kit.rom_map.table(table), slot)

    def with_curve(self, cells: list[int]) -> bytes:
        edits = [
            CellEdit(MAF_CURVE_TABLE, k, 0, new)
            for k, (old, new) in enumerate(zip(self.curve, cells, strict=True))
            if old != new
        ]
        return make_candidate(self.image, self.kit.rom_map, edits, base_label="maf").image

    def with_k(self, factor: float) -> bytes:
        at = self.address("k_constant", 1)
        k = int.from_bytes(self.image[at : at + 2], "big")
        edit = CellEdit("k_constant", 0, 0, round(k * factor), slot=1)
        return make_candidate(self.image, self.kit.rom_map, [edit], base_label="k").image

    def run(self, candidate: bytes, *points: OperatingPoint, base: bytes | None = None) -> Any:
        image = self.image if base is None else base
        return run_paired(
            self.kit, paired_scenario(self.kit, image, candidate, *points), image, candidate
        )


def _made_up() -> Tune:
    """Its plant is fitted through its own curve, as the truck's is through the factory's."""
    kit, noise = build_kit_and_image()
    image = with_maf_curve(noise, kit)
    return Tune(fitted_through(kit, image), image)


@pytest.fixture(scope="module", params=["made_up", "truck"])
def tune(request: pytest.FixtureRequest) -> Tune:
    if request.param == "made_up":
        return _made_up()
    truck = bench_conversion_tune()
    if truck is None:
        pytest.skip("the truck's tune is not on this machine")
    return Tune(load_kit(PROFILE), truck)


@pytest.fixture(scope="module")
def made_up() -> Tune:
    return _made_up()


def _point(rpm: float, maf: float, load: float = 60.0) -> OperatingPoint:
    return dataclasses.replace(WOT, rpm=rpm, maf_gps=maf, conditioned={"fuel_comp_load_byte": load})


#: Idle to full throttle, two speeds at each airflow.
GRID = tuple(
    _point(rpm, maf, load)
    for maf, rpms, load in (
        (3.5, (750, 1500), 20),
        (8.0, (1500, 2500), 40),
        (18.0, (2000, 3000), 60),
        (40.0, (2500, 4000), 110),
        (90.0, (3500, 5000), 170),
        (150.0, (4400, 5600), 200),
    )
    for rpm in rpms
)


def _bfs(result: PairedResult) -> list[dict[str, Any]]:
    return [p["outputs"]["base_fuel_schedule"] for p in result.points]


def _scaled(curve: tuple[int, ...], factor: float) -> list[int]:
    return [round(v * factor) for v in curve]


# -- the lookup and its inverse ---------------------------------------------------------------


def test_the_lookup_is_the_ecms() -> None:
    assert [maf_curve_word(MAF_CURVE, 16 * k) for k in range(64)] == list(MAF_CURVE)
    # Between entries the ECM truncates toward the first one.
    a, b = MAF_CURVE[40], MAF_CURVE[41]
    assert maf_curve_word(MAF_CURVE, 16 * 40 + 5) == a + (b - a) * 5 // 16
    falling = (*MAF_CURVE[:40], b, a, *MAF_CURVE[42:])
    assert maf_curve_word(falling, 16 * 40 + 5) == b - (b - a) * 5 // 16
    # From 0x3F00 the last entry, whatever the reading.
    assert {maf_curve_word(MAF_CURVE, r) for r in (1008, 1023, 4095)} == {MAF_CURVE[-1]}


def test_reading_back_and_out_is_what_the_other_curve_gives_at_that_reading() -> None:
    """Every A/D count, forward through both curves by the ECM's own lookup."""
    other = tuple(min(0xFFFF, round(v * (0.9 + 0.003 * k))) for k, v in enumerate(MAF_CURVE))
    checked = 0
    for reading in range(1009):
        word = maf_curve_word(MAF_CURVE, reading)
        try:
            got = reread_airflow(word, MAF_CURVE, other)
        except MafCurveFlatError:
            assert word == 204
            continue
        # The first lookup dropped under one count of the word, which the second scales.
        i = min(reading // 16, 62)
        slope = (other[i + 1] - other[i]) / max(1, MAF_CURVE[i + 1] - MAF_CURVE[i])
        assert abs(got - maf_curve_word(other, reading)) <= 1 + slope, reading
        checked += 1
    assert checked > 850


def test_the_same_curve_gives_every_word_back() -> None:
    assert all(reread_airflow(w, MAF_CURVE, MAF_CURVE) == w for w in range(0, 0x10000, 7))
    # Not only by the short way: with a cell changed elsewhere, the same words.
    elsewhere = (*MAF_CURVE[:50], MAF_CURVE[50] + 9, *MAF_CURVE[51:])
    low = range(MAF_CURVE[49])
    assert all(reread_airflow(w, MAF_CURVE, elsewhere) == w for w in low)


@pytest.mark.parametrize(
    ("through", "word", "why"),
    [
        (MAF_CURVE, MAF_CURVE[-1] + 1, MafCurveOffEndError),
        ((500, *MAF_CURVE[1:]), 100, MafCurveOffEndError),
        (MAF_CURVE, 204, MafCurveFlatError),
        ((*MAF_CURVE[:40], 9000, *MAF_CURVE[41:]), 12_000, MafCurveNotMonotonicError),
    ],
)
def test_a_word_no_one_reading_gives_is_refused_by_name(
    through: tuple[int, ...], word: int, why: type[MafCurveReadingError]
) -> None:
    into = tuple(min(0xFFFF, v + 10 * k) for k, v in enumerate(through))
    with pytest.raises(why):
        reread_airflow(word, through, into)
    # The word is not the fault: with nothing changed it has one answer.
    assert reread_airflow(word, through, through) == word


def test_a_flat_span_answers_where_every_reading_in_it_agrees() -> None:
    raised = tuple(v + 11 if 0 < k < 10 else v for k, v in enumerate(MAF_CURVE))
    flat = [k for k, v in enumerate(MAF_CURVE) if v == 204]
    assert flat == list(range(1, 10))
    assert reread_airflow(204, MAF_CURVE, raised) == 215


def test_two_equal_neighbors_are_flat_too() -> None:
    """The shortest flat span there is: one pair of equal cells, and an edit to one of them.
    The word at it is any reading between the two; every other word still has its one."""
    pair = (*MAF_CURVE[:30], MAF_CURVE[29], *MAF_CURVE[31:])
    edited = (*pair[:30], pair[30] + 400, *pair[31:])
    with pytest.raises(MafCurveFlatError):
        reread_airflow(pair[29], pair, edited)
    assert reread_airflow(pair[29] - 1, pair, edited) == pair[29] - 1
    assert reread_airflow(pair[31], pair, edited) == pair[31]
    # Halfway up the span after it, the edit counts for half.
    middle = (pair[30] + pair[31]) // 2
    assert reread_airflow(middle, pair, edited) == pytest.approx(middle + 200, abs=1)
    # An edit to both alike moves the whole span alike, and the word has one answer again.
    both = (*pair[:29], pair[29] + 40, pair[30] + 40, *pair[31:])
    assert reread_airflow(pair[29], pair, both) == pair[29] + 40


def test_an_interval_is_read_word_by_word() -> None:
    words = maf_word_interval(1500, scale=149)
    raised = tuple(min(0xFFFF, 2 * v) for v in MAF_CURVE)
    got = reread_interval(words, MAF_CURVE, raised)
    assert got == WordInterval(
        reread_airflow(words.lo, MAF_CURVE, raised), reread_airflow(words.hi, MAF_CURVE, raised)
    )


# -- the known answers ------------------------------------------------------------------------


def test_the_whole_curve_up_five_percent_moves_bfs_five_percent_everywhere(tune: Tune) -> None:
    result = tune.run(tune.with_curve(_scaled(tune.curve, 1.05)), *GRID)
    for point, out, record in zip(GRID, _bfs(result), result.points, strict=True):
        # The truck's torque cap is below this grid's throttle at some speeds, curve or not.
        assert set(out["reasons"]) <= {"throttle:above_torque_cap"}
        base, cand = out["base"], out["candidate"]
        assert cand < 65_280  # no point at the ceiling
        # K's own bound (test_rom_sim_known_answers: 4.99 counts) and the airflow word's:
        # half a count of cell rounding, one of truncation, one of the interval's middle.
        per_word = base / (point.maf_gps / GPS_PER_WORD)
        assert abs(cand - 1.05 * base) <= 4.99 + 2.5 * per_word, point
        air = record["airflow_gps"]
        assert air["plant_burns"] == air["base_reports"] == point.maf_gps
        assert air["candidate_reports"] == pytest.approx(1.05 * point.maf_gps, abs=0.02)


def test_the_curve_and_k_are_the_same_lever_on_bfs(tune: Tune) -> None:
    """E08.7's K check, against the curve's: two edits that share no code before Tp."""
    by_k = tune.with_k(1.05)
    curve = _bfs(tune.run(tune.with_curve(_scaled(tune.curve, 1.05)), *GRID))
    for point, a, b in zip(GRID, curve, _bfs(tune.run(by_k, *GRID)), strict=True):
        per_word = a["base"] / (point.maf_gps / GPS_PER_WORD)
        assert abs(a["candidate"] - b["candidate"]) <= 4.99 + 2.5 * per_word


def test_one_cell_moves_only_the_readings_between_its_neighbors(tune: Tune) -> None:
    cell = 30
    curve = tune.curve
    raised = list(curve)
    raised[cell] += (curve[cell + 1] - curve[cell]) // 2
    # One airflow in the middle of each span, and one at each of its ends.
    words = [
        w
        for k in range(cell - 3, cell + 3)
        for w in (curve[k] + 4, (curve[k] + curve[k + 1]) // 2, curve[k + 1] - 4)
    ]
    points = [_point(3000, w * GPS_PER_WORD, 100) for w in words]
    result = tune.run(tune.with_curve(raised), *points)
    moved = set()
    for word, record in zip(words, result.points, strict=True):
        out = record["outputs"]
        if curve[cell - 1] < word < curve[cell + 1]:
            assert out["base_fuel_schedule"]["delta"] >= 0
            if record["airflow_gps"]["candidate_reports"] > record["airflow_gps"]["base_reports"]:
                moved.add(word)
            continue
        assert record["airflow_gps"]["candidate_reports"] == record["airflow_gps"]["base_reports"]
        for name in OUTPUTS:
            assert out[name]["base"] == out[name]["candidate"], (word, name)
    # Both spans move, and the reading at the cell itself moves by the whole edit.
    assert {w for w in words if curve[cell - 1] + 4 < w < curve[cell + 1] - 4} <= moved
    at_cell = tune.run(
        tune.with_curve(raised), _point(3000, curve[cell] * GPS_PER_WORD, 100)
    ).points[0]["airflow_gps"]
    assert at_cell["candidate_reports"] == pytest.approx(raised[cell] * GPS_PER_WORD, abs=0.03)


def test_the_negative_control_is_exact(tune: Tune) -> None:
    """The same bytes, and an edit to a cell no point's reading is near."""
    far = list(tune.curve)
    far[60] += 500
    for candidate in (bytes(tune.image), tune.with_curve(far)):
        result = tune.run(candidate, *GRID)
        for record in result.points:
            for name in OUTPUTS:
                out = record["outputs"][name]
                assert out["base"] == out["candidate"], name
                # The made-up image leaves one point's Target AFR gate unknown: no number
                # on either side, whatever the curve.
                gate = "target_lookup:enrichment_gate_state_unknown"
                assert out["delta"] == 0.0 or gate in out["reasons"], name
            assert record["outputs"]["base_fuel_schedule"]["delta"] == 0.0
            intervals = record["outputs"]["base_fuel_schedule"]["interval"]
            assert intervals["base"] == intervals["candidate"]


# -- the air, and lambda in each loop ---------------------------------------------------------


def test_open_loop_lambda_moves_against_the_curve_and_the_air_does_not(tune: Tune) -> None:
    result = tune.run(tune.with_curve(_scaled(tune.curve, 1.05)), WOT)
    (record,) = result.points
    out = record["outputs"]
    assert record["loop"] == "open_loop" and record["airflow_gps"]["plant_burns"] == WOT.maf_gps
    phi = out["target_phi"]
    # Same air, so lambda is one over the fuel; the target may move too, with load.
    fuel = out["fuel_per_event_g"]["candidate"] / out["fuel_per_event_g"]["base"]
    lam = out["delivered_lambda"]["candidate"] / out["delivered_lambda"]["base"]
    assert lam * fuel == pytest.approx(1.0, abs=1e-9)
    # The pulse is a whole number of 0.01 ms: two of them on the truck's 8.35 ms at full
    # throttle, and one more for its dead time.
    assert fuel == pytest.approx(1.05 * phi["candidate"] / phi["base"], rel=4e-3)
    assert lam < 0.96


def test_closed_loop_the_trim_takes_the_change_and_lambda_holds(tune: Tune) -> None:
    result = tune.run(tune.with_curve(_scaled(tune.curve, 1.05)), CRUISE)
    (record,) = result.points
    out = record["outputs"]
    assert record["loop"] == "closed_loop"
    assert out["delivered_lambda"]["delta"] == 0.0 and out["fuel_per_event_g"]["delta"] == 0.0
    trim = out["fuel_trim_total_pct"]
    assert trim["candidate"] < trim["base"]
    # K +5 % is the same change by another road, and the trim it asks for is the same.
    (by_k,) = tune.run(tune.with_k(1.05), CRUISE).points
    k_trim = by_k["outputs"]["fuel_trim_total_pct"]["candidate"]
    assert trim["candidate"] == pytest.approx(k_trim, abs=0.15)
    if tune.curve != MAF_CURVE:  # the made-up image's pulse tables are random words
        assert 100 + trim["candidate"] == pytest.approx((100 + trim["base"]) / 1.05, rel=2e-3)


# -- what cannot be read back -----------------------------------------------------------------


def _refused(result: PairedResult, reason: str) -> None:
    (record,) = result.points
    for name in OUTPUTS:
        out = record["outputs"][name]
        assert out["candidate"] is None and out["delta"] is None
        assert out["status"] == "unsupported" and f"steady_bfs:{reason}" in out["reasons"]
    assert record["outputs"]["base_fuel_schedule"]["base"] is not None


def test_a_point_the_base_curve_cannot_place_is_refused_by_name(tune: Tune) -> None:
    curve = tune.curve
    low = list(curve)
    low[3] += 60
    flat = _point(900, curve[2] * GPS_PER_WORD - 0.005, 20)  # reports words 203 and 204
    _refused(tune.run(tune.with_curve(low), flat), "maf_curve_flat")
    up = [*curve[:-1], curve[-1] + 100]
    past = _point(6000, (curve[-1] + 300) * GPS_PER_WORD, 200)
    _refused(tune.run(tune.with_curve(up), past), "maf_curve_off_end")
    # A base whose own curve turns back.
    dip = [*curve[:40], curve[38], *curve[41:]]
    folded = tune.with_curve(dip)
    other = tune.with_curve([*dip[:41], dip[41] + 50, *dip[42:]])
    twice = _point(4000, (curve[39] - 300) * GPS_PER_WORD, 150)
    _refused(tune.run(other, twice, base=folded), "maf_curve_not_monotonic")


def test_a_base_with_no_calibration_leaves_the_candidate_unplaced(made_up: Tune) -> None:
    from src.analysis.paired_scenarios import ecu_chain, pair_side
    from src.analysis.twin_runner import stage_order
    from tests.sim_builders import paired_identity

    kit, image = made_up.kit, made_up.image
    side = pair_side(kit, image, paired_identity(image), 0.0, "base", base=None)
    assert side.stated_curve == made_up.curve
    lost = dataclasses.replace(side, stated_curve=None)
    out = ecu_chain(kit, stage_order(kit.model), lost, WOT)
    assert out["reasons"] == ["steady_bfs:maf_curve_unresolved"]
    assert out["base_fuel_schedule"] is None


# -- a base whose own curve is not the plant's -------------------------------------------------


def _plants(point: OperatingPoint) -> OperatingPoint:
    """The point as a grid states it: its airflow worked out by the plant's model."""
    return dataclasses.replace(point, maf_gps_source="plant_model")


#: Two points of a grid, in the plant's airflow, and the same air as the +5 % base reports it.
PLANT_AIR = (
    _point(3500, 90.0, 170),
    dataclasses.replace(_point(3500, 67.91, 140), map_kpa=72.0),
)
REPORTED = tuple(dataclasses.replace(p, maf_gps=1.05 * p.maf_gps) for p in PLANT_AIR)


def _edited(tune: Tune) -> tuple[Tune, Tune]:
    """The tune with its curve 5 % up, as a base: first with no other ROM at hand, then with
    the unedited tune in the library."""
    image = tune.with_curve(_scaled(tune.curve, 1.05))
    found = with_plant_curve(tune.kit, image, [b"", image, tune.image])
    return Tune(tune.kit, image), Tune(found, image)


def test_a_grid_on_an_edited_base_runs_on_what_that_base_reports(tune: Tune) -> None:
    """The first simulation after a curve edit is flashed. A grid's airflow is the plant's;
    taken for the base's report it was 5 % low on both ROMs, and one point in the wrong loop."""
    _, base = _edited(tune)
    grid = [_plants(p) for p in PLANT_AIR]
    for candidate in (tune.image, base.with_k(1.05)):
        got, real = base.run(candidate, *grid), base.run(candidate, *REPORTED)
        for point, a, b in zip(PLANT_AIR, got.points, real.points, strict=True):
            air = a["airflow_gps"]
            assert air["plant_burns"] == point.maf_gps
            assert air["base_reports"] == pytest.approx(1.05 * point.maf_gps, abs=0.02)
            assert a["loop"] == b["loop"] and a["load_input_x"] == b["load_input_x"]
            for name in ("base_fuel_schedule", "target_phi"):
                for side in ("base", "candidate"):
                    x, y = a["outputs"][name][side], b["outputs"][name][side]
                    assert (x is None) == (y is None)
                    assert x is None or x == pytest.approx(y, abs=4), (name, side)
        assert any("the airflow at a grid point is the plant's" in s for s in got.assumptions)
        assert any("If it corrects for another housing" in s for s in got.assumptions)
        assert not any("as if its own curve had reported it" in s for s in got.assumptions)
        assert any("as if its own curve had reported it" in s for s in real.assumptions)
    # The curve put back: the candidate reports the plant's own number.
    back = base.run(tune.image, *grid).points
    assert [p["airflow_gps"]["candidate_reports"] for p in back] == [90.0, 67.91]


def test_the_truck_after_a_flashed_curve_edit_gives_the_checkers_figures(tune: Tune) -> None:
    """Worked out apart from this code by the E09.8 check (2026-12-31): lambda x1.1357 and
    x0.9099 at 3,500 rpm and 90 g/s, where the run gave x1.0795 and x0.8805."""
    if tune.curve == MAF_CURVE:
        pytest.skip("the truck's figures are for the truck's tune")
    _, base = _edited(tune)
    for candidate, ratio in ((tune.image, 1.1357), (base.with_k(1.05), 0.9099)):
        record = base.run(candidate, _plants(PLANT_AIR[0])).points[0]
        lam = record["outputs"]["delivered_lambda"]
        assert record["loop"] == "open_loop"
        assert lam["candidate"] / lam["base"] == pytest.approx(ratio, abs=5e-5)


def test_with_the_plants_own_curve_a_grid_point_is_what_it_was(tune: Tune) -> None:
    """Equal curves: both meanings of the airflow are one number, and no ROM is looked for."""

    def none_read() -> Iterator[bytes]:
        raise AssertionError("a ROM was read")
        yield b""

    assert with_plant_curve(tune.kit, tune.image, none_read()) is tune.kit
    edited = tune.with_curve(_scaled(tune.curve, 1.05))
    as_grid = tune.run(edited, *(_plants(p) for p in GRID))
    as_report = tune.run(edited, *GRID)
    assert as_grid.points == as_report.points
    assert as_grid.assumptions == as_report.assumptions


def test_a_grid_is_refused_where_no_rom_has_the_plants_curve(tune: Tune) -> None:
    alone, _ = _edited(tune)
    raised = alone.with_k(1.05)
    with pytest.raises(SimulationRefusalError, match=PLANT_CURVE_NOT_FOUND):
        alone.run(raised, _plants(WOT))
    # A ROM that has some other curve is not it, whatever it was handed over as.
    wrong = with_plant_curve(tune.kit, alone.image, [alone.image, raised])
    assert wrong.plant_maf_curve is None
    lying = dataclasses.replace(tune.kit, plant_maf_curve=alone.curve)
    with pytest.raises(SimulationRefusalError, match=PLANT_CURVE_NOT_FOUND):
        Tune(lying, alone.image).run(raised, _plants(WOT))
    # A stated reading needs no other curve, and a candidate that has it will do.
    assert alone.run(raised, WOT).points[0]["airflow_gps"]["base_reports"] == WOT.maf_gps
    assert alone.run(tune.image, _plants(WOT)).points[0]["airflow_gps"]["plant_burns"] == 150.0


def test_the_editors_grid_finds_the_curve_in_the_rom_library(made_up: Tune, tmp_path: Path) -> None:
    """The page's route, on a base whose flashed curve edit is the first thing it has: the
    library supplies the plant's curve, and without it the run is refused by name."""
    alone, _ = _edited(made_up)
    sha = sha256_hex(alone.image)
    (tmp_path / f"{sha}.bin").write_bytes(alone.image)
    edit = {"table": "k_constant", "slot": 1, "all": True, "scale": 1.02, "rounding": "nearest"}
    params = {
        "image_path": str(tmp_path / f"{sha}.bin"),
        "sha256": sha,
        "revision_match": UNFLASHED,
        "profile_dir": str(PROFILE),
        "request": request(edits=[edit], draws=2),
    }
    refused = rom_editor.run_job("rom_sim", params, kit=alone.kit)["refused"]
    assert refused["reason"] == PLANT_CURVE_NOT_FOUND
    assert "Add a tune with the original curve to the ROM library" in refused["message"]
    (tmp_path / "another.bin").write_bytes(made_up.image)
    out = rom_editor.run_job("rom_sim", params, kit=alone.kit)
    assert any("the airflow at a grid point is the plant's" in c for c in out["caveats"])


def test_the_command_line_finds_it_in_the_recorded_tunes(made_up: Tune) -> None:
    alone, _ = _edited(made_up)

    class Files:
        def image(self, name: str) -> bytes:
            if name == "lost":
                raise FuelCompRomRefusalError("image_not_found", name)
            return {"edited": alone.image, "original": made_up.image}[name]

    def world(*revisions: str) -> SimWorld:
        return SimWorld(
            profile=PROFILE,
            kit=alone.kit,
            uncertainty=cast(Any, None),
            slot=1,
            resolver=cast(Any, Files()),
            revisions=revisions,
        )

    base = BaseImage(alone.image, {"source": "file", "revision": None, "file": "x"})
    assert world("lost", "edited", "original").kit_for(base).plant_maf_curve == made_up.curve
    assert world("lost", "edited").kit_for(base).plant_maf_curve is None


def test_whose_airflow_a_point_states_is_in_the_scenarios_hash(made_up: Tune) -> None:
    """Equal numbers, another meaning: on an edited base they give other results."""
    kit, image = made_up.kit, made_up.image

    def digest(point: OperatingPoint) -> str:
        scenario = paired_scenario(kit, image, image, point)
        return scenario.scenario_hash(kit.contract, kit.contract_sha256)

    # Alone, and beside another source that is not the default.
    for point in (WOT, dataclasses.replace(WOT, map_kpa_source="plant_model")):
        assert digest(_plants(point)) != digest(point)


def test_a_grid_design_says_its_airflow_is_the_plants() -> None:
    points = MonteCarloDesign.from_sim_design(design_grid()).points
    assert points and {p.point.maf_gps_source for p in points} == {"plant_model"}
    assert WOT.maf_gps_source == "base_report"
    grid = design_grid()
    first = grid.points[0]
    for label, source in (("read:pid:0x10", "base_report"), ("stated", "base_report")):
        point = first.model_copy(update={"maf_source": label})
        one = grid.model_copy(update={"points": [point]})
        assert one.operating_point(0, fill_byte=point.fill_byte_lo).maf_gps_source == source
    typo = grid.model_copy(
        update={"points": [first.model_copy(update={"maf_source": "manifold_modl_inverse:x"})]}
    )
    with pytest.raises(SimDesignRefusalError, match="maf_source_unknown"):
        typo.operating_point(0, fill_byte=first.fill_byte_lo)


# -- what a result says -----------------------------------------------------------------------


def _says_other_curve(result: PairedResult) -> bool:
    return any("not the one plant" in a for a in result.assumptions)


def test_a_result_says_what_the_edit_does_and_whose_curve_the_plant_was_fitted_on(
    tune: Tune,
) -> None:
    edited = tune.with_curve(_scaled(tune.curve, 1.05))
    result = tune.run(edited, CRUISE)
    assert MAF_CURVE_EDIT_STATEMENT in result.assumptions
    assert MAF_CURVE_EDIT_STATEMENT not in tune.run(bytes(tune.image), CRUISE).assumptions
    assert result.not_simulated == []
    assert "a curve written for another housing" in MAF_CURVE_EDIT_STATEMENT
    # The plant's scale carries its curve's error; this base has that curve.
    assert not _says_other_curve(result)
    assert _says_other_curve(tune.run(edited, CRUISE, base=edited))


@pytest.mark.parametrize("name", ["r20260920", "r20261004"])
def test_the_curve_the_contract_names_is_on_the_roms_the_plants_were_fitted_on(name: str) -> None:
    import hashlib

    image = operator_image(name)
    if image is None:
        pytest.skip(f"{name} is not on this machine")
    kit = load_kit(PROFILE)
    at = kit.rom_map.table_address(kit.rom_map.table(MAF_CURVE_TABLE), None)
    digest = hashlib.sha256(image[at : at + 128]).hexdigest()
    versions = ("fuel-mv-1", "fuel-mv-2", "fuel-mv-3", "fuel-mv-4")
    fits = [kit.contract.plant_fit(v) for v in versions]
    assert [f.maf_curve_sha256 for f in fits] == [digest] * 4
    assert all("maf_transfer_bias" in f.inherits for f in fits)
    with pytest.raises(SimulationRefusalError, match="plant_fit_undeclared"):
        kit.contract.plant_fit("fuel-mv-9")


def test_a_filter_after_the_curve_is_still_not_simulated(made_up: Tune) -> None:
    """The curve is computed; the filters it feeds are taken as settled, so an edit to one of
    their tables has no number and says so."""
    table = "fill_time_constant_rising"
    old = made_up.image[made_up.address(table, None)]
    edit = CellEdit(table, 0, 0, old ^ 1)
    image = make_candidate(made_up.image, made_up.kit.rom_map, [edit], base_label="fill").image
    result = made_up.run(image, CRUISE)
    (said,) = result.not_simulated
    assert said.startswith(NOT_SIMULATED_PREFIX) and f"({table})" in said
    for out in result.points[0]["outputs"].values():
        assert out["candidate"] is None and out["status"] == "unsupported"


def test_the_editor_simulates_the_edit(tune: Tune, monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the page's own route: numbers for every output, ignition included, and the
    many-draw path agrees with the paired run (it re-checks itself against it)."""
    runs: list[MonteCarloResult] = []

    def spy(*args: Any, **kw: Any) -> MonteCarloResult:
        runs.append(run_monte_carlo(*args, **kw))
        return runs[-1]

    monkeypatch.setattr(rom_editor, "run_monte_carlo", spy)
    edit = {"table": MAF_CURVE_TABLE, "all": True, "scale": 1.02, "rounding": "nearest"}
    body = rom_editor.SimRequest.model_validate(
        request(edits=[edit], draws=2, rpm_edges=[1800.0, 2600.0, 4000.0, 4800.0])
    )
    out = rom_editor.simulate_edits(tune.image, UNFLASHED, body, PROFILE, kit=tune.kit)
    assert not any(c.startswith(NOT_SIMULATED_PREFIX) for c in out["caveats"])
    assert MAF_CURVE_EDIT_STATEMENT in out["caveats"]
    (result,) = runs
    base, cand = (s["base_fuel_schedule"] for s in (result.base, result.candidate))
    assert np.isfinite(cand).all() and np.allclose(cand / base, 1.02, atol=2e-3)
    assert out["coverage"]["base_fuel_schedule"] == 1.0
    timing = [o for p in out["ignition_timing"]["points"] for o in p["outcomes"]]
    assert timing and not any("timing_input_changed" in r for o in timing for r in o["reasons"])
