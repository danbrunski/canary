"""R24.7: the per-sample helpers and the time-lookup migrations reproduce the
code they replaced.

Each ``_old_*`` is the deleted function, verbatim. A migrated site is only
equivalent if the helper gives the same array for every awkward anchor the copy
accepted: an anchor exactly on a read, duplicate stamps, an anchor before the
first read or after the last, NaN and infinite anchors, an empty channel.
"""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np
import pandas as pd
import pytest

from src.analysis.analog_pulsation import _rpm_by_seq
from src.signals.afr.baro import BaroSamples
from src.signals.series import (
    Series,
    held_state,
    held_value,
    nearest_value,
    steady_over_window,
    window_bounds,
    window_extremes,
    window_means,
    window_median,
)
from src.signals.time_lookup import (
    MISSING,
    bracketing_sample_indices,
    nearest_sample_indices,
    previous_sample_indices,
    values_or_nan,
)

# --- the deleted copies, verbatim --------------------------------------------


def _old_bracketed(series: Series, at: np.ndarray, max_age_s: float) -> np.ndarray:
    """fuel_plant_eval._bracketed."""
    out = np.full(len(at), np.nan)
    if series.empty:
        return out
    t, v = series.times, series.values
    i = np.searchsorted(t, at)
    lo, hi = np.clip(i - 1, 0, len(t) - 1), np.clip(i, 0, len(t) - 1)
    ok = (i > 0) & (i < len(t)) & (at - t[lo] <= max_age_s) & (t[hi] - at <= max_age_s)
    ok &= v[lo] == v[hi]
    out[ok] = v[lo[ok]]
    return out


def _old_bracketed_state(
    times: np.ndarray, state_t: np.ndarray, state_v: np.ndarray, within: float
) -> np.ndarray:
    """delivery_evidence._bracketed_state."""
    out = np.full(len(times), np.nan)
    if not len(times) or not len(state_t):
        return out
    after = np.searchsorted(state_t, times, side="left")
    before = np.searchsorted(state_t, times, side="right") - 1
    ok = (before >= 0) & (after < len(state_t))
    b, a = np.clip(before, 0, len(state_t) - 1), np.clip(after, 0, len(state_t) - 1)
    ok &= (times - state_t[b] <= within) & (state_t[a] - times <= within)
    ok &= state_v[b] == state_v[a]
    out[ok] = state_v[b][ok]
    return out


def _old_window(
    series: Series, at: np.ndarray, back_s: float, fwd_s: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """fuel_plant_eval._window."""
    lo = np.searchsorted(series.times, at - back_s, side="left")
    hi = np.searchsorted(series.times, at + fwd_s, side="right")
    mn = np.full(len(at), np.nan)
    mx = np.full(len(at), np.nan)
    for k, (a, b) in enumerate(zip(lo, hi, strict=True)):
        if b > a:
            mn[k] = series.values[a:b].min()
            mx[k] = series.values[a:b].max()
    return mn, mx, (hi - lo)


def _old_window_median(series: Series, at: np.ndarray, half_s: float) -> np.ndarray:
    """fuel_plant_eval._window_median."""
    lo = np.searchsorted(series.times, at - half_s, side="left")
    hi = np.searchsorted(series.times, at + half_s, side="right")
    out = np.full(len(at), np.nan)
    for k, (a, b) in enumerate(zip(lo, hi, strict=True)):
        if b > a:
            out[k] = float(np.median(series.values[a:b]))
    return out


def _old_window_means(
    times: np.ndarray, values: np.ndarray, at: np.ndarray, half: float
) -> tuple[np.ndarray, np.ndarray]:
    """delivery_evidence._window_means."""
    total = np.concatenate([[0.0], np.cumsum(values)])
    lo = np.searchsorted(times, at - half, side="left")
    hi = np.searchsorted(times, at + half, side="right")
    count = hi - lo
    mean = np.where(count > 0, (total[hi] - total[lo]) / np.maximum(count, 1), np.nan)
    return mean, count


def _old_steady(
    rpm_s: Series, maf_s: Series, t: np.ndarray, rpm: np.ndarray, maf: np.ndarray
) -> np.ndarray:
    """The inline block of plant_validation_ecu.ecu_output_reads (two channels), with
    the spans and read counts of a plant's steady rule."""
    rmin, rmax, rn = _old_window(rpm_s, t, 2.0, 0.0)
    mmin, mmax, mn = _old_window(maf_s, t, 2.0, 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        steady = ((rmax - rmin) / rpm <= 0.05) & ((mmax - mmin) / maf <= 0.1)
    return np.asarray(steady & (rn >= 3) & (mn >= 3))


def _old_baro_as_of(
    sample_times_s: np.ndarray, baro_times_s: np.ndarray, baro_kpa: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """BaroSamples.as_of, as (kpa, age_s)."""
    samples = np.asarray(sample_times_s, dtype=float)
    times = np.asarray(baro_times_s, dtype=float)
    values = np.asarray(baro_kpa, dtype=float)
    keep = np.isfinite(times) & np.isfinite(values)
    times, values = times[keep], values[keep]
    if not len(times):
        return np.full(len(samples), np.nan), np.full(len(samples), np.nan)
    order = np.argsort(times, kind="stable")
    times, values = times[order], values[order]
    index = np.searchsorted(times, samples, side="right") - 1
    found = (index >= 0) & np.isfinite(samples)
    kpa = np.full(len(samples), np.nan)
    age = np.full(len(samples), np.nan)
    kpa[found] = values[index[found]]
    age[found] = samples[found] - times[index[found]]
    return kpa, age


def _old_known_answer_bracket(
    times: np.ndarray, t: float, max_gap: float
) -> tuple[int, int] | None:
    """fuel_comp_inputs._bracket."""
    before = int(np.searchsorted(times, t, side="right")) - 1
    after = before + 1
    if before < 0 or after >= len(times):
        return None
    if t - times[before] > max_gap or times[after] - t > max_gap:
        return None
    return before, after


# --- fixtures ----------------------------------------------------------------


def _channels() -> Iterator[tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """Sorted stamps on a 1/8 s grid (duplicates and exact hits included), step-like
    values (so agreeing and disagreeing neighbours both occur), anchors on a
    1/16 s grid, and the non-finite and out-of-range ones."""
    rng = np.random.default_rng(24)
    for n in (0, 1, 2, 7, 40, 120):
        times = np.cumsum(rng.integers(0, 5, size=n) * 0.125) + 10.0
        values = rng.integers(0, 3, size=n).astype(float)
        span = float(times[-1] - 10.0) if n else 0.0
        at = np.concatenate(
            [np.arange(9.0, 11.5 + span, 0.0625), times, [np.nan, -np.inf, np.inf, 1e9]]
        )
        yield times, values, at


AGES = (0.0, 0.125, 0.5, 1.0, np.inf)


@pytest.mark.parametrize("age", AGES)
def test_held_value_is_the_deleted_bracketed(age: float) -> None:
    for times, values, at in _channels():
        series = Series(times, values)
        np.testing.assert_array_equal(held_value(series, at, age), _old_bracketed(series, at, age))


@pytest.mark.parametrize("age", AGES)
def test_held_state_is_the_deleted_bracketed_state(age: float) -> None:
    for times, values, at in _channels():
        np.testing.assert_array_equal(
            held_state(at, times, values, age), _old_bracketed_state(at, times, values, age)
        )


def test_the_two_bracket_rules_differ_only_on_an_anchor_that_is_a_read() -> None:
    """Why there are two functions (the module note): a step landing exactly on
    the anchor is not held for ``held_value`` and is for ``held_state``."""
    times = np.array([10.0, 11.0, 12.0])
    values = np.array([1.0, 2.0, 2.0])
    on_the_step = np.array([11.0])
    assert np.isnan(held_value(Series(times, values), on_the_step, 5.0)[0])
    assert held_state(on_the_step, times, values, 5.0)[0] == 2.0
    # An anchor on the very first read has no bracket for held_value.
    assert np.isnan(held_value(Series(times, values), np.array([10.0]), 5.0)[0])
    assert held_state(np.array([10.0]), times, values, 5.0)[0] == 1.0
    # Between reads, and on a read inside a flat stretch, they agree.
    between = np.array([11.5, 12.0])
    np.testing.assert_array_equal(
        held_value(Series(times, values), between, 5.0), held_state(between, times, values, 5.0)
    )


def test_nearest_value_is_nearest_sample_indices_values() -> None:
    for times, values, at in _channels():
        for age in AGES:
            index = nearest_sample_indices(times, at, max_age_s=age)
            np.testing.assert_array_equal(
                nearest_value(Series(times, values), at, age), values_or_nan(values, index)
            )


@pytest.mark.parametrize(("back", "fwd"), [(0.0, 0.0), (0.5, 0.0), (0.25, 0.25), (2.0, 0.5)])
def test_window_extremes_is_the_deleted_window(back: float, fwd: float) -> None:
    for times, values, at in _channels():
        series = Series(times, values)
        got = window_extremes(series, at, back, fwd)
        want = _old_window(series, at, back, fwd)
        for g, w in zip(got, want, strict=True):
            np.testing.assert_array_equal(g, w)
        lo, hi = window_bounds(times, at, back, fwd)
        np.testing.assert_array_equal(hi - lo, want[2])


@pytest.mark.parametrize("half", [0.0, 0.25, 1.0])
def test_window_median_and_means_are_the_deleted_copies(half: float) -> None:
    for times, values, at in _channels():
        series = Series(times, values)
        np.testing.assert_array_equal(
            window_median(series, at, half), _old_window_median(series, at, half)
        )
        mean, count = window_means(times, values, at, half)
        old_mean, old_count = _old_window_means(times, values, at, half)
        np.testing.assert_array_equal(mean, old_mean)
        np.testing.assert_array_equal(count, old_count)


def test_steady_over_window_is_the_deleted_inline_block() -> None:
    rng = np.random.default_rng(7)
    t = np.sort(rng.uniform(0.0, 60.0, 400))
    rpm = 2000.0 + np.cumsum(rng.normal(0, 8, 400))
    rpm[::37] = 0.0  # a zero centre divides by zero
    maf = 10.0 + np.cumsum(rng.normal(0, 0.1, 400))
    rpm_s, maf_s = Series(t, rpm), Series(t, maf)
    got = steady_over_window(
        rpm_s, t, window_s=2.0, centre=rpm, max_span=0.05, min_reads=3
    ) & steady_over_window(maf_s, t, window_s=2.0, centre=maf, max_span=0.1, min_reads=3)
    want = _old_steady(rpm_s, maf_s, t, rpm, maf)
    np.testing.assert_array_equal(got, want)
    assert got.dtype == bool
    assert got.any() and not got.all()


def test_steady_over_window_refuses_an_empty_window_and_a_nan_centre() -> None:
    series = Series(np.array([1.0, 2.0, 3.0]), np.array([5.0, 5.0, 5.0]))
    at = np.array([2.5, 50.0, 3.0])
    steady = steady_over_window(
        series, at, window_s=2.0, centre=np.array([5.0, 5.0, np.nan]), max_span=0.1, min_reads=1
    )
    assert steady.tolist() == [True, False, False]


# --- the time-lookup migrations ----------------------------------------------


def test_known_answer_bracket_is_the_deleted_bracket() -> None:
    for times, _values, at in _channels():
        for age in AGES:
            before, after = bracketing_sample_indices(times, at, max_age_s=age)
            for k, t in enumerate(at):
                if not np.isfinite(t):
                    continue  # the deleted copy never saw a non-finite stamp
                want = _old_known_answer_bracket(times, float(t), age)
                got = None if MISSING in (before[k], after[k]) else (int(before[k]), int(after[k]))
                assert got == want, (t, age)


def test_prior_purge_index_is_the_deleted_searchsorted() -> None:
    for times, _values, at in _channels():
        index = previous_sample_indices(times, at, max_age_s=np.inf)
        for k, t in enumerate(at):
            if not np.isfinite(t):
                continue
            assert int(index[k]) == int(np.searchsorted(times, t, side="right")) - 1


def test_baro_as_of_is_the_deleted_copy() -> None:
    rng = np.random.default_rng(3)
    for n_baro in (0, 1, 5, 60):
        baro_t = rng.uniform(0.0, 100.0, n_baro)  # unsorted on purpose
        baro_v = rng.normal(100.0, 2.0, n_baro).round(1)
        if n_baro > 4:
            baro_v[2] = np.nan
            baro_t[3] = np.nan
        samples = np.concatenate(
            [rng.uniform(-5.0, 110.0, 200), baro_t[np.isfinite(baro_t)], [np.nan, np.inf, -np.inf]]
        )
        got = BaroSamples.as_of(samples, baro_t, baro_v)
        kpa, age = _old_baro_as_of(samples, baro_t, baro_v)
        np.testing.assert_array_equal(got.kpa, kpa)
        np.testing.assert_array_equal(got.age_s, age)


def _old_rpm_by_seq(series: pd.DataFrame, rpm: pd.DataFrame) -> np.ndarray:
    """analog_pulsation._rpm_by_seq."""
    if rpm.empty:
        return np.full(len(series), np.nan)
    rpm = rpm.sort_values("timestamp")
    joined = pd.merge_asof(
        series[["timestamp"]].reset_index(),
        rpm[["timestamp", "value"]].rename(columns={"value": "rpm"}),
        on="timestamp",
        direction="backward",
        tolerance=pd.Timedelta(seconds=1),
    ).sort_values("index")
    return joined["rpm"].to_numpy(dtype=float)


def test_rpm_by_seq_is_the_deleted_merge_asof() -> None:
    t0 = pd.Timestamp("2026-10-04T20:00:00Z")
    rng = np.random.default_rng(5)
    # A 1/4 s grid, so a read exactly 1 s old (the tolerance edge) is exercised.
    series_t = np.sort(rng.integers(0, 400, 300)) * 0.25
    series = pd.DataFrame({"timestamp": t0 + pd.to_timedelta(series_t, unit="s")})
    rpm_t = np.sort(rng.integers(0, 400, 90)) * 0.25  # duplicates and gaps > 1 s
    rpm_v = rng.integers(600, 3000, 90).astype(float)
    rpm_v[7] = np.nan
    rpm = pd.DataFrame({"timestamp": t0 + pd.to_timedelta(rpm_t, unit="s"), "value": rpm_v})
    got = _rpm_by_seq(series, rpm)
    want = _old_rpm_by_seq(series, rpm)
    np.testing.assert_array_equal(got, want)
    assert np.isnan(got).any() and np.isfinite(got).any()
    assert np.isnan(_rpm_by_seq(series, rpm.iloc[0:0])).all()
