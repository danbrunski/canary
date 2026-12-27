"""The timing and fuel sweep (``src.analysis.tune_sweep``) against hand-worked
answers, and the drive reads it starts from."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from src.analysis import tune_sweep
from src.analysis.sim_contract import SimulationRefusalError
from src.analysis.torque_plant import TorquePlantProfile, load_torque_plant
from src.analysis.tune_sweep import (
    CUT_SPEC,
    INTAKE_SPEC,
    LAMBDA_SPEC,
    LOAD_SPEC,
    PAIRED_SPECS,
    SweepSettings,
    read_points,
    sweep,
)
from src.paths import REPO_ROOT

PROFILE = REPO_ROOT / "data" / "nissan-xterra-2008"
#: One curve: MBT 30, curvature 1e-3, lambda peak 0.9, gain 0.05, rich curvature 1.
ONE_CURVE = {
    "spark_mbt_advance": 30.0,
    "spark_efficiency_curvature": 1e-3,
    "lambda_peak": 0.9,
    "lambda_peak_gain": 0.05,
    "lambda_rich_curvature": 1.0,
}


@pytest.fixture(scope="module")
def plant() -> TorquePlantProfile:
    return load_torque_plant(PROFILE)[0]


def _pinned(plant: TorquePlantProfile, values: dict[str, float]) -> TorquePlantProfile:
    """``plant`` with each named bracket collapsed onto one value."""
    parameters = [
        p.model_copy(update={"bracket": (values[p.id], values[p.id] + 1e-12)})
        if p.id in values
        else p
        for p in plant.registry.parameters
    ]
    return plant.model_copy(
        update={"registry": plant.registry.model_copy(update={"parameters": parameters})}
    )


def _reads(session: str = "a", n: int = 10, **over: Any) -> pd.DataFrame:
    row = dict(rpm=3000.0, load=110.0, spark=20.0, phi=1.25, lam=0.8, knock_deg=0.0, intake_c=10.0)
    frame = pd.DataFrame([{**row, **over}] * n)
    frame["delivery"] = frame["lam"] * frame["phi"]
    frame["session"] = session
    return frame


def _settings(**over: Any) -> SweepSettings:
    values: dict[str, Any] = dict(
        timing_steps_deg=(0.0, 2.0), phi_steps_pct=(0.0, -5.0), draws=200, seed=1, min_reads=3
    )
    return SweepSettings(**{**values, **over})


EDGES: dict[str, Any] = dict(rpm_edges=(2800, 3200), load_edges=(104, 120))


def test_a_pinned_curve_gives_the_hand_worked_gain(plant: TorquePlantProfile) -> None:
    reads = _reads()
    (cell,) = sweep(reads, reads, _pinned(plant, ONE_CURVE), _settings(), **EDGES).cells
    gain = {(s.timing_step_deg, s.phi_step_pct): s.gain_p50 for s in cell.settings}
    assert gain[0.0, 0.0] == 0.0
    # Spark: 1 - 1e-3 x 10^2 = 0.900 now, 1 - 1e-3 x 8^2 = 0.936 at +2 deg.
    assert gain[2.0, 0.0] == pytest.approx(100 * (0.936 / 0.900 - 1), abs=1e-6)
    # Lambda 0.80 -> 0.8421: 1.05 - 0.10^2 = 1.04 now, 1.05 - 0.0579^2 leaner.
    leaner = 1.05 - (0.8 / 0.95 - 0.9) ** 2
    assert gain[0.0, -5.0] == pytest.approx(100 * (leaner / 1.04 - 1), abs=1e-6)
    assert gain[2.0, -5.0] == pytest.approx(100 * (0.936 / 0.9 * leaner / 1.04 - 1), abs=1e-6)
    best = cell.settings[cell.best_by_median]
    assert (best.timing_step_deg, best.phi_step_pct) == (2.0, -5.0)
    assert best.better_share == 1.0


def test_timing_past_mbt_loses(plant: TorquePlantProfile) -> None:
    reads = _reads(spark=30.0)
    pinned = _pinned(plant, ONE_CURVE)
    (cell,) = sweep(reads, reads, pinned, _settings(phi_steps_pct=(0.0,)), **EDGES).cells
    assert cell.settings[1].gain_p50 == pytest.approx(-0.4, abs=1e-6)
    assert cell.best_by_median == 0


def test_an_unknown_mbt_leaves_the_timing_answer_open_and_names_it(
    plant: TorquePlantProfile,
) -> None:
    reads = _reads()
    settings = _settings(phi_steps_pct=(0.0,), draws=2000)
    (cell,) = sweep(reads, reads, plant, settings, **EDGES).cells
    step = cell.settings[1]
    assert step.gain_p05 < 0 < step.gain_p95
    assert next(iter(cell.drivers)) == "spark_mbt_advance"
    # MBT is drawn within the curve's declared 20 deg of every timing tried.
    assert cell.mbt_range_deg == (10.0, 40.0)


def test_the_truck_having_run_it_is_reported_and_a_knocked_read_does_not_count(
    plant: TorquePlantProfile,
) -> None:
    clean = pd.concat([_reads(), _reads(n=1, spark=22.0)], ignore_index=True)
    knocked = pd.concat([_reads(), _reads(n=1, spark=22.0, knock_deg=-2.0)], ignore_index=True)
    settings = _settings(phi_steps_pct=(0.0,))
    for reads, driven, worst in ((clean, True, 0.0), (knocked, False, -2.0)):
        (cell,) = sweep(reads, reads, plant, settings, **EDGES).cells
        assert cell.settings[1].timing_driven is driven
        assert cell.worst_knock_deg == worst


def test_delivery_is_drawn_by_drive_so_a_long_drive_does_not_drown_a_short_one(
    plant: TorquePlantProfile,
) -> None:
    rich, lean = _reads("long", 95, lam=0.76), _reads("short", 5, lam=0.88)
    both = pd.concat([rich, lean], ignore_index=True)
    (cell,) = sweep(rich, both, plant, _settings(draws=4000), **EDGES).cells
    now = cell.settings[0]
    assert (now.lambda_p05, now.lambda_p95) == pytest.approx((0.76, 0.88))
    assert cell.drives == 2


def test_a_run_repeats_and_another_cell_does_not_move_it(plant: TorquePlantProfile) -> None:
    reads = pd.concat([_reads(), _reads(load=125.0), _reads(rpm=3400.0, n=2)], ignore_index=True)
    one = sweep(reads, reads, plant, _settings(), **EDGES)
    assert one == sweep(reads, reads, plant, _settings(), **EDGES)
    more = sweep(
        reads, reads, plant, _settings(), rpm_edges=(2800, 3200, 3600), load_edges=(104, 120, 130)
    )
    assert more.cells[0] == one.cells[0] and len(more.cells) == 2
    # Two reads are not a cell: listed, never swept.
    assert more.thin == (((3200.0, 3600.0), (104.0, 120.0), 2),)


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        (dict(draws=0), "settings_invalid"),
        (dict(timing_steps_deg=()), "settings_invalid"),
        (dict(phi_steps_pct=(-100.0,)), "settings_invalid"),
        (dict(timing_steps_deg=(-30.0, 30.0)), "timing_steps_too_wide"),
    ],
)
def test_what_cannot_be_computed_is_named(
    plant: TorquePlantProfile, over: dict[str, Any], reason: str
) -> None:
    with pytest.raises(SimulationRefusalError) as refused:
        sweep(_reads(), _reads(), plant, _settings(**over), **EDGES)
    assert refused.value.reason == reason


def _long(values: dict[str, tuple[np.ndarray, np.ndarray]]) -> pd.DataFrame:
    start = pd.Timestamp("2026-12-27T15:00:00Z")
    return pd.concat(
        [
            pd.DataFrame({"timestamp": start + pd.to_timedelta(t, unit="s"), "spec": s, "value": v})
            for s, (t, v) in values.items()
        ],
        ignore_index=True,
    )


def test_reads_are_settled_and_lambda_is_paired_with_the_request_it_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t = np.arange(0.0, 10.0, 0.5)
    phi = np.where(t >= 3.0, 1.25, 1.0)  # a rich stretch from 3 s
    # Lambda reports the mixture 1 s late.
    lam = np.where(t >= 4.0, 0.8, 1.0)
    values = {
        LOAD_SPEC: (t, np.full(20, 22009.5)),
        PAIRED_SPECS["rpm"]: (t + 0.05, np.full(20, 3000.0)),
        PAIRED_SPECS["spark"]: (t + 0.06, np.full(20, 12.0)),
        PAIRED_SPECS["phi"]: (t + 0.07, phi),
        PAIRED_SPECS["knock_deg"]: (t + 0.08, np.zeros(20)),
        LAMBDA_SPEC: (t, lam),
        INTAKE_SPEC: (np.array([0.0, 5.0]), np.array([9.0, 11.0])),
    }
    monkeypatch.setattr(tune_sweep, "read_channels", lambda *a, **k: _long(values))
    reads = read_points(Path("drive"), load_point_scaler=44019, lambda_delay_s=1.0, settle_s=2.0)
    # 5.5 s to 8.5 s: settled (the phi reads start at 3.07 s), and still rich
    # when lambda is read 1 s later.
    assert len(reads) == 7
    assert reads["delivery"].tolist() == pytest.approx([1.0] * 7)
    assert reads["load"].tolist() == pytest.approx([64.0] * 7)
    # At once, the first second pairs the new request with the old mixture.
    early = read_points(Path("drive"), load_point_scaler=44019, lambda_delay_s=0.0, settle_s=0.0)
    assert early["delivery"].max() == pytest.approx(1.25)

    # A fuel cut between two rich reads (a shift) starts the clock again, and
    # 7.5 s to 8.5 s are left.
    values[CUT_SPEC] = (np.array([4.8]), np.array([0.0]))
    shifted = read_points(Path("drive"), load_point_scaler=44019, lambda_delay_s=1.0, settle_s=2.0)
    assert len(shifted) == 3
    # The pull ends at 8 s: a lambda read after the lift is not its mixture.
    del values[CUT_SPEC]
    values[PAIRED_SPECS["phi"]] = (t + 0.07, np.where((t >= 3.0) & (t < 8.0), 1.25, 1.0))
    values[LAMBDA_SPEC] = (t, np.where((t >= 4.0) & (t < 8.0), 0.8, 1.1))
    lifted = read_points(Path("drive"), load_point_scaler=44019, lambda_delay_s=1.0, settle_s=2.0)
    assert len(lifted) == 3 and lifted["lam"].tolist() == [0.8] * 3

    del values[PAIRED_SPECS["spark"]]
    with pytest.raises(SimulationRefusalError, match="ECM_IGNITION_TIMING_RAM") as refused:
        read_points(Path("drive"), load_point_scaler=44019, lambda_delay_s=1.0, settle_s=2.0)
    assert refused.value.reason == "channels_not_captured"
