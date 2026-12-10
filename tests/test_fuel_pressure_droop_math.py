"""The fuel-pressure droop arithmetic, apart from the record that carries it (R25.5).

``tests/test_fuel_pressure_droop_evidence.py`` covers what the tool states about a drive
(limitations, induction refusals, the standard error against a Monte Carlo); this covers the
functions ``mint_fuel_pressure_droop`` was split into, on cases with a known answer.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd
import pytest

from src.analysis.fuel_pressure_droop import (
    CLOSED_LOOP_STATUS,
    DROOP_WITHIN_UNCERTAINTY,
    LOSS_STRADDLES_DETECTABLE,
    InjectorPressure,
    closed_loop_reads,
    compare_pressure,
    droop_sign,
    flow_loss_sign,
    injector_pressure,
    long_reads,
    median_se,
    non_overlapping,
)
from src.analysis.fuel_system import Compensation, Regulator

POLICY: dict[str, Any] = {
    "window_s": 0.25,
    "min_samples_per_window": 5,
    "running_min_maf_gs": 2.0,
    "low_airflow_max_gs": 10.0,
    "high_airflow_min_gs": 30.0,
    "fuel_status_bracket_s": 3.0,
}
T0 = pd.Timestamp("2026-11-02T09:30:00", tz="UTC")


def _rows(
    spec: str, seconds: Sequence[float], values: Sequence[float | str]
) -> list[dict[str, Any]]:
    return [
        {"spec": spec, "timestamp": T0 + pd.Timedelta(seconds=s), "value": v}
        for s, v in zip(seconds, values, strict=True)
    ]


def test_long_reads_sorts_by_time_and_keeps_a_value_that_is_not_a_number() -> None:
    frame = pd.DataFrame(
        _rows("a", [3.0, 1.0, 2.0], [30.0, 10.0, "n/a"]) + _rows("b", [0.0], [99.0])
    )
    times, values, stamps = long_reads(frame, "a")
    assert times.tolist() == [times[0], times[0] + 1.0, times[0] + 2.0]
    assert values[0] == 10.0 and np.isnan(values[1]) and values[2] == 30.0
    assert list(stamps) == [T0 + pd.Timedelta(seconds=s) for s in (1.0, 2.0, 3.0)]


def test_a_read_is_kept_only_when_its_window_shares_no_sample_with_the_last_kept() -> None:
    times = np.array([0.0, 0.1, 0.5, 0.51, 1.2, 1.0])
    kept = non_overlapping(times, 0.25)
    assert sorted(times[kept].tolist()) == [0.0, 0.51, 1.2]
    assert median_se(np.array([0.0, 0.1]), np.array([1.0, 2.0]), 0.25) == float("inf")


def test_closed_loop_reads_keep_a_maf_read_only_where_the_status_held_on_both_sides() -> None:
    seconds = [s / 100.0 for s in range(0, 2001)]
    maf_t = [float(s) for s in range(2, 19)]
    maf = [5.0 if s < 10 else 40.0 for s in maf_t]
    status_t = [float(s) for s in range(0, 20, 2)]
    # Open loop (4) at 14 and 16: the reads between them, and those either side whose
    # neighbours disagree, carry no status.
    status = [4.0 if s in (14.0, 16.0) else CLOSED_LOOP_STATUS for s in status_t]
    frame = pd.DataFrame(
        _rows("p", seconds, [350.0] * len(seconds))
        + _rows("m", maf_t, maf)
        + _rows("s", status_t, status)
    )
    reads = closed_loop_reads(frame, POLICY, pressure="p", maf="m", fuel_status="s")
    assert reads.maf_t[reads.low(POLICY)].tolist() == [reads.maf_t[0] + k for k in range(8)]
    base = reads.maf_t[0] - 2.0
    assert (reads.maf_t[reads.high(POLICY)] - base).tolist() == [10.0, 11.0, 12.0, 18.0]
    assert np.allclose(reads.mean[reads.usable], 350.0)


def _ambient(rail: np.ndarray) -> InjectorPressure:
    """A returnless rail's reads with the manifold at ambient."""
    return injector_pressure(
        rail, np.zeros(len(rail)), regulator="returnless", compensates="vacuum"
    )


def _compare(
    low_rail: np.ndarray,
    low_over: float,
    target_rail: np.ndarray,
    target_over: float,
    *,
    regulator: Regulator = "returnless",
    compensates: Compensation = "vacuum",
) -> Any:
    """Two groups of 100 reads, 1 s apart, with manifold-over-ambient per group."""
    split: dict[str, Any] = {"regulator": regulator, "compensates": compensates}
    low = injector_pressure(low_rail, np.full(len(low_rail), low_over), **split)
    target = injector_pressure(target_rail, np.full(len(target_rail), target_over), **split)
    return compare_pressure(np.arange(100.0), low, 200.0 + np.arange(100.0), target, 0.25)


def test_a_known_droop_is_its_ratio_and_the_flow_it_costs() -> None:
    low_t = np.arange(100.0)
    low_p = _ambient(np.full(100, 350.0))
    target_t = 200.0 + np.arange(100.0)
    result = compare_pressure(low_t, low_p, target_t, _ambient(np.full(100, 330.0)), 0.25)
    assert result.median_low == 350.0 and result.median_target == 330.0
    assert result.ratio == pytest.approx(330.0 / 350.0)
    assert result.droop_pct == pytest.approx(100.0 * (1.0 - 330.0 / 350.0))
    assert result.loss_pct == pytest.approx(100.0 * (1.0 - np.sqrt(330.0 / 350.0)))
    assert result.drift == 0.0 and result.se_ratio == 0.0
    # Flow follows the square root of the pressure: the loss is about half the droop.
    assert result.loss_pct == pytest.approx(result.droop_pct / 2.0, rel=0.03)


def test_the_drift_is_the_gap_between_the_references_two_halves() -> None:
    low_t = np.arange(100.0)
    low_p = _ambient(np.where(low_t < 50.0, 350.0, 352.0))
    result = compare_pressure(low_t, low_p, low_t + 200.0, _ambient(np.full(100, 340.0)), 0.25)
    assert result.median_low == 351.0
    assert result.drift == pytest.approx(2.0 / 351.0)
    assert result.flow_drift == result.drift


def test_the_drift_follows_time_not_the_order_the_reads_arrive_in() -> None:
    order = np.random.default_rng(3).permutation(100)
    low_t = np.arange(100.0)[order]
    low_p = _ambient(np.where(low_t < 50.0, 350.0, 352.0))
    result = compare_pressure(low_t, low_p, low_t + 200.0, _ambient(np.full(100, 340.0)), 0.25)
    assert result.drift == pytest.approx(2.0 / 351.0)


def test_at_ambient_manifold_the_flow_ratio_is_the_gauge_ratio_bit_for_bit() -> None:
    rng = np.random.default_rng(5)
    low_t, target_t = np.sort(rng.uniform(0, 100, 80)), np.sort(rng.uniform(200, 300, 40))
    low_rail, target_rail = 350.0 + rng.normal(0, 1, 80), 343.0 + rng.normal(0, 1, 40)
    result = compare_pressure(low_t, _ambient(low_rail), target_t, _ambient(target_rail), 0.25)
    assert result.flow_ratio == result.ratio
    assert result.se_flow_ratio == result.se_ratio
    assert result.flow_drift == result.drift
    assert result.loss_pct == 100.0 * (1.0 - float(np.sqrt(result.ratio)))


def test_boost_on_a_flat_returnless_rail_is_flow_lost_that_the_gauge_does_not_show() -> None:
    """The M01.14 figures: 38 kPa of boost under an injector model that
    compensates vacuum only. Rail flat at 350: no droop, flow -5.6 %; rail
    drooping to 330: droop 5.7 %, flow -8.7 % (the gauge ratio said -2.9 %).
    Idle vacuum at the reference enters neither: the model compensates it."""
    flat = _compare(np.full(100, 350.0), -45.0, np.full(100, 350.0), 38.0)
    assert flat.droop_pct == 0.0
    assert flat.loss_pct == pytest.approx(100.0 * (1.0 - np.sqrt(312.0 / 350.0)))
    assert flat.loss_pct == pytest.approx(5.58, abs=0.01)
    sagging = _compare(np.full(100, 350.0), -45.0, np.full(100, 330.0), 38.0)
    assert sagging.droop_pct == pytest.approx(100.0 * 20.0 / 350.0)
    assert sagging.loss_pct == pytest.approx(100.0 * (1.0 - np.sqrt(292.0 / 350.0)))
    assert sagging.loss_pct == pytest.approx(8.66, abs=0.01)
    assert 100.0 * (1.0 - np.sqrt(330.0 / 350.0)) == pytest.approx(2.90, abs=0.01)


def test_vacuum_the_model_compensates_dilutes_a_droop_and_ambient_bounds_it() -> None:
    """A 2 % droop read at 50 kPa of vacuum: the pressure across the injector
    is 393 against the 400 the model assumes, a smaller loss than the gauge
    ratio's, which ``ambient_upper_bound`` reports."""
    at_vacuum = _compare(np.full(100, 350.0), -45.0, np.full(100, 343.0), -50.0)
    at_ambient = _compare(np.full(100, 350.0), -45.0, np.full(100, 343.0), 0.0)
    assert at_vacuum.droop_pct == at_ambient.droop_pct
    assert at_vacuum.loss_pct == pytest.approx(100.0 * (1.0 - np.sqrt(393.0 / 400.0)))
    assert at_ambient.loss_pct == pytest.approx(100.0 * (1.0 - np.sqrt(343.0 / 350.0)))
    assert at_ambient.loss_pct - at_vacuum.loss_pct == pytest.approx(0.126, abs=0.001)


def test_a_model_that_compensates_boost_loses_only_the_rails_droop() -> None:
    flat = _compare(
        np.full(100, 350.0), -45.0, np.full(100, 350.0), 38.0, compensates="vacuum_and_boost"
    )
    assert flat.loss_pct == pytest.approx(0.0, abs=1e-12)
    sagging = _compare(
        np.full(100, 350.0), -45.0, np.full(100, 330.0), 38.0, compensates="vacuum_and_boost"
    )
    assert sagging.loss_pct == pytest.approx(100.0 * (1.0 - np.sqrt(292.0 / 312.0)))


def test_a_manifold_referenced_regulator_holds_the_pressure_across_the_injector() -> None:
    """The gauge tracks the manifold (305 at 45 kPa of vacuum, 388 at 38 of
    boost) while rail minus manifold holds 350: no droop and no loss, though the
    gauge "rose" 27 %. A pump that lets it fall to 330 across is a 5.7 % droop."""
    split: dict[str, Any] = {"regulator": "manifold_referenced", "compensates": "nothing"}
    held = _compare(np.full(100, 305.0), -45.0, np.full(100, 388.0), 38.0, **split)
    assert held.droop_pct == pytest.approx(0.0, abs=1e-12)
    assert held.loss_pct == pytest.approx(0.0, abs=1e-12)
    sagging = _compare(np.full(100, 305.0), -45.0, np.full(100, 368.0), 38.0, **split)
    assert sagging.droop_pct == pytest.approx(100.0 * 20.0 / 350.0)
    assert sagging.loss_pct == pytest.approx(100.0 * (1.0 - np.sqrt(330.0 / 350.0)))


def test_injector_pressure_needs_every_term_for_every_read() -> None:
    with pytest.raises(ValueError, match="one regulated"):
        InjectorPressure(np.zeros(3), np.zeros(3), np.zeros(2))


@pytest.mark.parametrize(
    ("droop", "margin", "sign", "refused"),
    [
        (5.0, 1.0, "+", None),
        (-5.0, 1.0, "-", None),
        (0.5, 1.0, None, DROOP_WITHIN_UNCERTAINTY),
        (1.0, 1.0, None, DROOP_WITHIN_UNCERTAINTY),
    ],
)
def test_a_droop_has_a_sign_only_beyond_its_margin(
    droop: float, margin: float, sign: str | None, refused: str | None
) -> None:
    assert droop_sign(droop, margin) == (sign, refused)


@pytest.mark.parametrize(
    ("loss", "margin", "sign", "refused"),
    [
        (3.0, 0.5, "+", None),
        (-3.0, 0.5, "-", None),
        (0.5, 0.5, "0", None),
        (1.8, 0.5, None, LOSS_STRADDLES_DETECTABLE),
    ],
)
def test_a_flow_loss_is_qualified_against_the_detectable_delivery_change(
    loss: float, margin: float, sign: str | None, refused: str | None
) -> None:
    assert flow_loss_sign(loss, margin, 2.0) == (sign, refused)
