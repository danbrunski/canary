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
    closed_loop_reads,
    compare_pressure,
    droop_sign,
    flow_loss_sign,
    long_reads,
    median_se,
    non_overlapping,
)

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


def test_a_known_droop_is_its_ratio_and_the_flow_it_costs() -> None:
    low_t = np.arange(100.0)
    low_p = np.full(100, 350.0)
    target_t = 200.0 + np.arange(100.0)
    result = compare_pressure(low_t, low_p, target_t, np.full(100, 330.0), 0.25)
    assert result.median_low == 350.0 and result.median_target == 330.0
    assert result.ratio == pytest.approx(330.0 / 350.0)
    assert result.droop_pct == pytest.approx(100.0 * (1.0 - 330.0 / 350.0))
    assert result.loss_pct == pytest.approx(100.0 * (1.0 - np.sqrt(330.0 / 350.0)))
    assert result.drift == 0.0 and result.se_ratio == 0.0
    # Flow follows the square root of the pressure: the loss is about half the droop.
    assert result.loss_pct == pytest.approx(result.droop_pct / 2.0, rel=0.03)


def test_the_drift_is_the_gap_between_the_references_two_halves() -> None:
    low_t = np.arange(100.0)
    low_p = np.where(low_t < 50.0, 350.0, 352.0)
    result = compare_pressure(low_t, low_p, low_t + 200.0, np.full(100, 340.0), 0.25)
    assert result.median_low == 351.0
    assert result.drift == pytest.approx(2.0 / 351.0)


def test_the_drift_follows_time_not_the_order_the_reads_arrive_in() -> None:
    order = np.random.default_rng(3).permutation(100)
    low_t = np.arange(100.0)[order]
    low_p = np.where(low_t < 50.0, 350.0, 352.0)
    result = compare_pressure(low_t, low_p, low_t + 200.0, np.full(100, 340.0), 0.25)
    assert result.drift == pytest.approx(2.0 / 351.0)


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
