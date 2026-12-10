"""R26.8 / R26.10: vectorized session-frame code against the loops it replaced.

Each section keeps the pre-change implementation as an oracle, verbatim, and
asserts exact equality (NaN positions, dtypes, index, order) over frames that
include the cases a vectorization gets wrong: empty, one row, NaN runs,
duplicate timestamps, a sample exactly on a boundary, a clock that steps back.
Per-sample output, not a summary: AGENTS.md "never compare aggregates".
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd
import pytest

from src.analysis import session_deviations as sd
from src.analysis.channels_align import AS_OF_ATTR, _with_held_buckets, align_long
from src.analysis.channels_plan import parse_spec
from src.analysis.events.idle_period import _emit, detect_idle_periods
from src.analysis.events.stop import detect_stops
from src.behavior.behavior_models import (
    Axis1D,
    Axis2D,
    BehaviorModel1D,
    BehaviorModel2D,
    DeviationConfig,
    GridBinnedMeanFit,
    GridCell,
    PolynomialFit,
)
from src.signals.bins import bin_index
from src.signals.committees import (
    ACCEL_MAX_SPAN_SECONDS,
    ACCEL_SPAN_SECONDS,
    STANDARD_GRAVITY,
    speed_accel_g,
)
from src.storage.session_products import DetectedEvent
from src.timefmt import format_timestamp

# ---------------------------------------------------------------------------
# R26.8: align_long, one groupby("spec") for the per-spec boolean filter
# ---------------------------------------------------------------------------


def _align_long_per_spec_filter(
    long: pd.DataFrame,
    specs: list[str],
    *,
    grid: str = "1s",
    require_all: bool = True,
    cell_agg: Any = "last",
    max_staleness: pd.Timedelta | str | None = None,
    with_age: bool = False,
) -> pd.DataFrame:
    """``align_long`` as it was before R26.8's groupby (the oracle)."""
    from src.analysis.channels_align import as_of_validity

    names = [parse_spec(text).text for text in specs]
    if long.empty:
        return pd.DataFrame(columns=["timestamp", *names])

    held = {name: seconds for name, seconds in as_of_validity(long).items() if name in names}
    if held and cell_agg == "mean":
        raise ValueError("mean over held")
    tolerance = pd.Timedelta(max_staleness) if max_staleness is not None else None
    emit_age = with_age or tolerance is not None

    long = long.copy()
    long["bucket"] = long["timestamp"].dt.floor(grid)
    buckets = pd.DatetimeIndex(sorted(long["bucket"].unique()), name="timestamp")
    if held:
        buckets = _with_held_buckets(long, buckets, held, pd.Timedelta(grid))
    out = pd.DataFrame(index=buckets)

    for name in names:
        rows = long[long["spec"] == name]
        cell = rows.groupby("bucket", sort=True).agg(value=("value", cell_agg))
        series = cell["value"].reindex(buckets)
        seen = pd.Series(cell.index, index=cell.index).reindex(buckets)
        spec_tolerance = tolerance
        if name in held:
            validity = pd.Timedelta(seconds=held[name])
            spec_tolerance = validity if tolerance is None else max(tolerance, validity)
        if spec_tolerance is not None:
            series = series.ffill()
            seen = seen.ffill()
        age = (
            buckets.to_series().reset_index(drop=True).to_numpy() - seen.to_numpy()
        ) / pd.Timedelta(seconds=1)
        age_series = pd.Series(age, index=buckets, dtype="float64")
        if spec_tolerance is not None:
            too_old = age_series > spec_tolerance.total_seconds()
            series = series.mask(too_old)
            age_series = age_series.mask(too_old)
        out[name] = series
        if emit_age:
            out[f"{name}__age_s"] = age_series

    if require_all:
        out = out.dropna(subset=names)
    else:
        out = out.dropna(subset=names, how="all")
    return out.reset_index()


def _long_frame(rng: np.random.Generator, n: int, specs: list[str]) -> pd.DataFrame:
    base = pd.Timestamp("2026-08-05T14:27:20Z")
    # Out-of-order rows and duplicate timestamps on purpose.
    offsets = rng.integers(0, max(n // 2, 1), size=n) * 0.37
    which = rng.integers(0, len(specs), size=n)
    values = rng.normal(size=n)
    values[rng.random(n) < 0.15] = np.nan
    return pd.DataFrame(
        {
            "timestamp": base + pd.to_timedelta(offsets, unit="s"),
            "spec": pd.array([specs[k] for k in which], dtype="string"),
            "value": values,
            "unit": pd.array(["u"] * n, dtype="string"),
        }
    )


ALIGN_CASES: list[dict[str, Any]] = [
    {},
    {"require_all": False},
    {"cell_agg": "mean"},
    {"cell_agg": "mean", "require_all": False, "grid": "500ms"},
    {"max_staleness": "3s"},
    {"max_staleness": "3s", "with_age": True, "require_all": False},
    {"with_age": True, "grid": "2s"},
]


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("kwargs", ALIGN_CASES, ids=lambda k: str(sorted(k.items())))
def test_align_long_groupby_equals_per_spec_filter(seed: int, kwargs: dict[str, Any]) -> None:
    rng = np.random.default_rng(seed)
    specs = ["obd:SPEED", "obd:RPM", "obd:MAF"]
    long = _long_frame(rng, 300, specs)
    # A requested spec with no rows at all: its column is all NaN, require_all
    # then empties the frame, require_all=False keeps the others.
    asked = [*specs, "obd:ENGINE_LOAD"]
    new = align_long(long, asked, **kwargs)
    old = _align_long_per_spec_filter(long, asked, **kwargs)
    pd.testing.assert_frame_equal(new, old, check_exact=True)
    assert list(new.columns) == list(old.columns)


@pytest.mark.parametrize("kwargs", ALIGN_CASES[:2] + ALIGN_CASES[4:], ids=str)
def test_align_long_groupby_equals_per_spec_filter_with_held_and_repeats(
    kwargs: dict[str, Any],
) -> None:
    rng = np.random.default_rng(11)
    specs = ["obd:SPEED", "decoded:RPM_A", "obd:MAF"]
    long = _long_frame(rng, 200, specs)
    long.attrs[AS_OF_ATTR] = {"decoded:RPM_A": 2.0}
    # A spec asked for twice, and a spec in a different spelling of itself.
    asked = ["decoded:RPM_A", "obd:SPEED", "obd:SPEED", "obd:MAF"]
    pd.testing.assert_frame_equal(
        align_long(long, asked, **kwargs),
        _align_long_per_spec_filter(long, asked, **kwargs),
        check_exact=True,
    )


@pytest.mark.parametrize("n", [0, 1, 2])
def test_align_long_groupby_tiny_frames(n: int) -> None:
    rng = np.random.default_rng(3)
    long = _long_frame(rng, n, ["obd:SPEED", "obd:RPM"]) if n else _long_frame(rng, 1, ["a"])[:0]
    for require_all in (True, False):
        pd.testing.assert_frame_equal(
            align_long(long, ["obd:SPEED", "obd:RPM"], require_all=require_all),
            _align_long_per_spec_filter(long, ["obd:SPEED", "obd:RPM"], require_all=require_all),
            check_exact=True,
        )


def test_align_long_groupby_keeps_object_and_categorical_spec_columns() -> None:
    rng = np.random.default_rng(5)
    long = _long_frame(rng, 120, ["obd:SPEED", "obd:RPM"])
    for dtype in ("object", "category"):
        shaped = long.assign(spec=long["spec"].astype(dtype))
        pd.testing.assert_frame_equal(
            align_long(shaped, ["obd:SPEED", "obd:RPM", "obd:MAF"], require_all=False),
            _align_long_per_spec_filter(
                shaped, ["obd:SPEED", "obd:RPM", "obd:MAF"], require_all=False
            ),
            check_exact=True,
        )


# ---------------------------------------------------------------------------
# R26.10: speed_accel_g
# ---------------------------------------------------------------------------


def _speed_accel_g_loop(
    speed_kmh: pd.Series,
    timestamps: pd.Series,
    *,
    span_seconds: float = ACCEL_SPAN_SECONDS,
    max_span_seconds: float = ACCEL_MAX_SPAN_SECONDS,
) -> pd.Series:
    """``speed_accel_g`` as it was before R26.10 (the oracle)."""
    times = pd.to_datetime(timestamps, utc=True)
    if not len(times):
        return pd.Series(dtype=float, index=speed_kmh.index)
    seconds = (times - times.iloc[0]).dt.total_seconds().to_numpy(dtype=float)
    values = pd.to_numeric(speed_kmh, errors="coerce").to_numpy(dtype=float)
    out = [math.nan] * len(values)
    start = 0
    for i in range(len(values)):
        while start + 1 < i and seconds[i] - seconds[start + 1] >= span_seconds:
            start += 1
        if start >= i:
            continue
        elapsed = seconds[i] - seconds[start]
        if elapsed < span_seconds or elapsed > max_span_seconds:
            continue
        delta = values[i] - values[start]
        if math.isnan(delta):
            continue
        out[i] = (delta / 3.6) / elapsed / STANDARD_GRAVITY
    return pd.Series(out, index=speed_kmh.index, dtype=float)


def _times(offsets: np.ndarray, base: str = "2026-08-05T14:27:20Z") -> pd.Series:
    return pd.Series(pd.Timestamp(base) + pd.to_timedelta(offsets, unit="s"))


def _assert_same_accel(speed: pd.Series, stamps: pd.Series, **kwargs: float) -> None:
    new = speed_accel_g(speed, stamps, **kwargs)
    old = _speed_accel_g_loop(speed, stamps, **kwargs)
    pd.testing.assert_series_equal(new, old, check_exact=True)
    assert new.dtype == old.dtype
    assert np.array_equal(np.isnan(new.to_numpy()), np.isnan(old.to_numpy()))


@pytest.mark.parametrize("seed", range(6))
def test_speed_accel_g_matches_the_loop_on_jittery_clocks_with_holes_and_nan(seed: int) -> None:
    rng = np.random.default_rng(seed)
    n = 800
    gaps = rng.choice([0.0, 0.05, 0.1, 0.25, 0.5, 1.0], size=n, p=[0.1, 0.3, 0.3, 0.1, 0.1, 0.1])
    gaps[rng.random(n) < 0.02] = rng.uniform(5.0, 30.0)  # holes past max_span
    offsets = np.cumsum(gaps)
    speed = pd.Series(np.cumsum(rng.normal(size=n)) + 40.0, index=pd.RangeIndex(100, 100 + n))
    speed[rng.random(n) < 0.1] = np.nan
    speed.iloc[200:230] = np.nan  # a NaN run
    _assert_same_accel(speed, _times(offsets).set_axis(speed.index))
    for span, max_span in ((0.5, 1.0), (1.0, 2.0), (2.0, 5.0), (3.3, 9.9)):
        _assert_same_accel(
            speed,
            _times(offsets).set_axis(speed.index),
            span_seconds=span,
            max_span_seconds=max_span,
        )


@pytest.mark.parametrize("step", [0.1, 0.2, 0.25, 0.3, 0.37, 0.5, 1.0 / 3.0])
def test_speed_accel_g_matches_the_loop_on_a_regular_clock_at_the_span_boundary(
    step: float,
) -> None:
    # A span that is an exact multiple of the step: the float subtraction and
    # its algebraic twin disagree on some rows, and the loop's own subtraction
    # is the contract.
    n = 400
    offsets = np.arange(n) * step
    speed = pd.Series(np.sin(np.arange(n) / 9.0) * 30.0 + 50.0)
    for span in (step, 2 * step, 5 * step, 2.0, 1.0):
        _assert_same_accel(speed, _times(offsets), span_seconds=span, max_span_seconds=span * 3)


def test_speed_accel_g_matches_the_loop_on_duplicate_timestamps() -> None:
    offsets = np.repeat(np.arange(60) * 0.5, 3)
    speed = pd.Series(np.arange(len(offsets), dtype=float))
    _assert_same_accel(speed, _times(offsets))
    _assert_same_accel(speed.iloc[:20], _times(np.zeros(20)), span_seconds=1.0)  # one instant


@pytest.mark.parametrize("n", [0, 1, 2, 3, 5])
def test_speed_accel_g_matches_the_loop_on_tiny_frames(n: int) -> None:
    offsets = np.arange(n) * 1.0
    speed = pd.Series(np.arange(n, dtype=float) * 3.0)
    _assert_same_accel(speed, _times(offsets), span_seconds=1.0)
    _assert_same_accel(speed, _times(offsets))


def test_speed_accel_g_matches_the_loop_on_unsorted_and_missing_clocks() -> None:
    rng = np.random.default_rng(1)
    offsets = np.cumsum(rng.uniform(0.1, 0.6, size=200))
    offsets[50], offsets[51] = offsets[51], offsets[50]  # a step back
    offsets[120] = offsets[119] - 3.0
    speed = pd.Series(rng.normal(size=200) + 30.0)
    _assert_same_accel(speed, _times(offsets))
    stamps = _times(np.cumsum(rng.uniform(0.1, 0.6, size=200)))
    stamps.iloc[30] = pd.NaT
    _assert_same_accel(speed, stamps)


@pytest.mark.parametrize("span", [0.0, -1.0])
def test_speed_accel_g_keeps_the_scalar_rule_for_a_non_positive_span(span: float) -> None:
    offsets = np.arange(30) * 0.5
    speed = pd.Series(np.arange(30, dtype=float))
    with np.errstate(all="ignore"):
        try:
            old = _speed_accel_g_loop(speed, _times(offsets), span_seconds=span)
        except ZeroDivisionError:
            with pytest.raises(ZeroDivisionError):
                speed_accel_g(speed, _times(offsets), span_seconds=span)
            return
    pd.testing.assert_series_equal(
        speed_accel_g(speed, _times(offsets), span_seconds=span), old, check_exact=True
    )


def test_speed_accel_g_matches_the_loop_on_non_float_input_and_inf() -> None:
    offsets = np.arange(50) * 0.5
    ints = pd.Series(np.arange(50) * 2)
    _assert_same_accel(ints, _times(offsets))
    strings = pd.Series([str(v) if v % 7 else "bad" for v in range(50)])
    _assert_same_accel(strings, _times(offsets))
    infs = pd.Series(np.arange(50, dtype=float))
    infs.iloc[10] = np.inf
    infs.iloc[11] = np.inf
    _assert_same_accel(infs, _times(offsets))


# ---------------------------------------------------------------------------
# R26.10: idle_period and stop detectors
# ---------------------------------------------------------------------------


def _detect_idle_periods_loop(segmented: pd.DataFrame, mode_segments: list[Any]) -> list[Any]:
    """``detect_idle_periods`` as it was before R26.10 (the oracle)."""
    del mode_segments
    speed_col = "obd:SPEED"
    if speed_col not in segmented.columns or segmented.empty:
        return []
    speed = pd.to_numeric(segmented[speed_col], errors="coerce")
    timestamps = pd.to_datetime(segmented["timestamp"], utc=True)
    is_idle = (speed <= 1.0).fillna(False)

    events: list[DetectedEvent] = []
    run_start: int | None = None
    for idx in range(len(segmented)):
        if is_idle.iloc[idx]:
            if run_start is None:
                run_start = idx
        else:
            if run_start is not None:
                events.extend(_emit(timestamps, run_start, idx))
                run_start = None
    if run_start is not None:
        events.extend(_emit(timestamps, run_start, len(segmented)))
    return events


def _last_rolling_speed(speed: pd.Series, start_idx: int) -> float | None:
    for i in range(start_idx - 1, -1, -1):
        value = speed.iloc[i]
        if pd.notna(value) and value > 8.0:
            return float(value)
    return None


def _advance_past_run(is_stopped: pd.Series, start_idx: int) -> int:
    idx = start_idx
    while idx < len(is_stopped) and bool(is_stopped.iloc[idx]):
        idx += 1
    return idx


def _detect_stops_loop(segmented: pd.DataFrame, mode_segments: list[Any]) -> list[Any]:
    """``detect_stops`` as it was before R26.10 (the oracle)."""
    del mode_segments
    speed_col = "obd:SPEED"
    if speed_col not in segmented.columns or segmented.empty:
        return []
    speed = pd.to_numeric(segmented[speed_col], errors="coerce").ffill()
    timestamps = pd.to_datetime(segmented["timestamp"], utc=True)
    is_stopped = (speed <= 1.0).fillna(False)

    events: list[DetectedEvent] = []
    n = len(segmented)
    idx = 0
    while idx < n:
        if not is_stopped.iloc[idx]:
            idx += 1
            continue
        pre_speed = _last_rolling_speed(speed, idx)
        if pre_speed is None or pre_speed < 8.0:
            idx = _advance_past_run(is_stopped, idx)
            continue
        run_end = _advance_past_run(is_stopped, idx)
        duration = (timestamps.iloc[run_end - 1] - timestamps.iloc[idx]).total_seconds()
        if duration >= 2.0:
            events.append(
                DetectedEvent(
                    timestamp=format_timestamp(timestamps.iloc[idx]),
                    kind="stop",
                    fields={
                        "pre_stop_speed_kph": round(float(pre_speed), 2),
                        "stopped_duration_seconds": round(float(duration), 2),
                    },
                )
            )
        idx = run_end
    return events


def _speed_frame(speeds: Sequence[float | None], step: float = 1.0) -> pd.DataFrame:
    base = pd.Timestamp("2026-08-05T14:27:20Z")
    return pd.DataFrame(
        {
            "timestamp": base + pd.to_timedelta(np.arange(len(speeds)) * step, unit="s"),
            "obd:SPEED": pd.Series(list(speeds), dtype="float64"),
        }
    )


def _random_drive(rng: np.random.Generator, n: int) -> list[float | None]:
    speeds: list[float | None] = []
    level = 0.0
    while len(speeds) < n:
        run = int(rng.integers(1, 40))
        level = float(rng.choice([0.0, 0.5, 1.0, 1.0001, 5.0, 8.0, 8.5, 30.0, 60.0]))
        for _ in range(run):
            roll = rng.random()
            speeds.append(None if roll < 0.08 else level + float(rng.choice([0.0, 0.0, 0.2])))
    return speeds[:n]


@pytest.mark.parametrize("seed", range(12))
def test_idle_period_and_stop_detectors_match_their_loops_on_random_drives(seed: int) -> None:
    rng = np.random.default_rng(seed)
    frame = _speed_frame(_random_drive(rng, 1500), step=float(rng.choice([0.25, 0.5, 1.0])))
    assert detect_idle_periods(frame, []) == _detect_idle_periods_loop(frame, [])
    assert detect_stops(frame, []) == _detect_stops_loop(frame, [])


def test_the_random_drives_exercise_both_detectors() -> None:
    # The oracle comparison above is vacuous if no drive ever yields an event.
    rng = np.random.default_rng(0)
    frame = _speed_frame(_random_drive(rng, 1500))
    assert len(detect_idle_periods(frame, [])) >= 3
    assert len(detect_stops(frame, [])) >= 3


EDGE_DRIVES: dict[str, Sequence[float | None]] = {
    "single_stopped": [0.0],
    "single_rolling": [30.0],
    "single_nan": [None],
    "two_stopped": [0.0, 0.0],
    "all_stopped": [0.0] * 30,
    "opens_stopped": [0.0] * 20 + [40.0] * 5 + [0.0] * 20,
    "ends_stopped": [40.0] * 5 + [0.0] * 20,
    "starts_rolling_ends_rolling": [40.0] * 5 + [0.0] * 20 + [40.0] * 5,
    "nan_run_inside_stop": [40.0] * 5 + [0.0] * 3 + [None] * 10 + [0.0] * 5 + [40.0],
    "nan_leading": [None] * 5 + [0.0] * 20 + [40.0] * 5 + [0.0] * 20,
    "nan_after_stop_ffilled": [40.0] * 3 + [0.0] * 3 + [None] * 4 + [40.0] * 3,
    "creep_below_floor": [5.0] * 5 + [0.0] * 20 + [5.0] * 3 + [0.0] * 20,
    "exactly_on_floor": [8.0] * 5 + [0.0] * 20 + [8.0001] * 5 + [0.0] * 20,
    "exactly_on_stop_threshold": [30.0] * 3 + [1.0] * 12 + [30.0] * 3 + [1.0000001] * 12,
    "short_stop_one_tick": [30.0] * 3 + [0.0] + [30.0] * 3 + [0.0, 0.0, 0.0] + [30.0],
    "negative": [30.0] * 3 + [-1.0] * 12 + [30.0],
}


@pytest.mark.parametrize("name", EDGE_DRIVES)
def test_idle_period_and_stop_detectors_match_their_loops_on_edge_drives(name: str) -> None:
    frame = _speed_frame(EDGE_DRIVES[name])
    assert detect_idle_periods(frame, []) == _detect_idle_periods_loop(frame, [])
    assert detect_stops(frame, []) == _detect_stops_loop(frame, [])


def test_detectors_match_their_loops_on_duplicate_timestamps_and_odd_inputs() -> None:
    frame = _speed_frame([40.0] * 4 + [0.0] * 30 + [40.0] * 3 + [0.0] * 30)
    frame["timestamp"] = frame["timestamp"].iloc[np.arange(len(frame)) // 3].to_numpy()
    assert detect_idle_periods(frame, []) == _detect_idle_periods_loop(frame, [])
    assert detect_stops(frame, []) == _detect_stops_loop(frame, [])
    ints = frame.assign(**{"obd:SPEED": (frame["obd:SPEED"].fillna(0) * 2).astype("int64")})
    assert detect_stops(ints, []) == _detect_stops_loop(ints, [])
    assert detect_idle_periods(ints, []) == _detect_idle_periods_loop(ints, [])
    text = frame.assign(**{"obd:SPEED": frame["obd:SPEED"].astype(str)})
    assert detect_stops(text, []) == _detect_stops_loop(text, [])
    shifted = frame.set_index(pd.RangeIndex(500, 500 + len(frame)))
    assert detect_stops(shifted, []) == _detect_stops_loop(shifted, [])
    assert detect_idle_periods(shifted, []) == _detect_idle_periods_loop(shifted, [])
    assert detect_stops(frame.iloc[:0], []) == [] == detect_idle_periods(frame.iloc[:0], [])
    assert detect_stops(frame.drop(columns="obd:SPEED"), []) == []


# ---------------------------------------------------------------------------
# R26.10: session_deviations cell binning
# ---------------------------------------------------------------------------


def _timing_model() -> BehaviorModel2D:
    return BehaviorModel2D(
        name="timing_vs_rpm_load",
        kind="surface_2d",
        output="obd:TIMING_ADVANCE",
        axes=(
            Axis2D(name="rpm", channel="obd:RPM", bin_edges=[0.0, 1000.0, 2000.0]),
            Axis2D(name="load", channel="obd:ENGINE_LOAD", bin_edges=[0.0, 50.0, 100.0]),
        ),
        fit=GridBinnedMeanFit(
            kind="grid_binned_mean",
            cells=[GridCell(mean=10.0 + 5.0 * k, std=1.0, count=20) for k in range(4)],
            sample_count=80,
            fitted_at="2026-01-01T00:00:00Z",
        ),
        deviation=DeviationConfig(kind="absolute", warning_band=3.0, critical_band=8.0),
    )


def _coolant_model() -> BehaviorModel1D:
    return BehaviorModel1D(
        name="coolant_warmup",
        kind="surface_1d",
        output="obd:COOLANT_TEMP",
        axis=Axis1D(name="t", channel="obd:RUN_TIME", domain=(0.0, 600.0)),
        fit=PolynomialFit(
            kind="poly",
            coefficients=[25.0, 0.15],
            sample_count=100,
            fitted_at="2026-01-01T00:00:00Z",
        ),
        deviation=DeviationConfig(kind="absolute", warning_band=5.0, critical_band=15.0),
    )


def _bin_2d_loop(model: Any, xs: list[float], ys: list[float], deviations: list[float]) -> Any:
    x_axis, y_axis = model.axes
    x_edges = np.asarray(x_axis.bin_edges, dtype=float)
    y_edges = np.asarray(y_axis.bin_edges, dtype=float)
    buckets: dict[tuple[int, int], list[float]] = {}
    for x, y, dev in zip(xs, ys, deviations, strict=True):
        buckets.setdefault((bin_index(x, x_edges), bin_index(y, y_edges)), []).append(dev)
    return [
        {
            "x_bin": [float(x_edges[i]), float(x_edges[i + 1])],
            "y_bin": [float(y_edges[j]), float(y_edges[j + 1])],
            "n": len(devs),
            "mean_deviation": sum(devs) / len(devs) if devs else None,
        }
        for (i, j), devs in sorted(buckets.items())
    ]


def _bin_1d_loop(model: Any, xs: list[float], deviations: list[float]) -> Any:
    lo, hi = model.axis.domain
    edges = np.linspace(lo, hi, sd.ONE_D_COMPARISON_CELLS + 1)
    buckets: dict[int, list[float]] = {}
    for x, dev in zip(xs, deviations, strict=True):
        buckets.setdefault(bin_index(x, edges), []).append(dev)
    return [
        {
            "x_bin": [float(edges[i]), float(edges[i + 1])],
            "y_bin": None,
            "n": len(devs),
            "mean_deviation": sum(devs) / len(devs) if devs else None,
        }
        for i, devs in sorted(buckets.items())
    ]


@pytest.mark.parametrize("seed", range(4))
def test_session_deviation_binning_matches_the_scalar_loop(seed: int) -> None:
    rng = np.random.default_rng(seed)
    n = 600
    # Edge values, out-of-range values both ways, NaN and inf, ordinary values.
    pool = [-5.0, 0.0, 50.0, 100.0, 1000.0, 2000.0, 2500.0, 600.0, math.nan, math.inf, -math.inf]
    xs = [
        float(rng.choice(pool)) if rng.random() < 0.3 else float(rng.uniform(-100, 2200))
        for _ in range(n)
    ]
    ys = [
        float(rng.choice(pool)) if rng.random() < 0.3 else float(rng.uniform(-10, 120))
        for _ in range(n)
    ]
    devs = [float(v) for v in rng.normal(size=n)]
    model2 = _timing_model()
    assert sd._bin_2d_deviations(model2, xs, ys, devs) == _bin_2d_loop(model2, xs, ys, devs)
    model1 = _coolant_model()
    assert sd._bin_1d_deviations(model1, xs, devs) == _bin_1d_loop(model1, xs, devs)


def test_session_deviation_binning_matches_the_scalar_loop_when_empty_or_single() -> None:
    model2, model1 = _timing_model(), _coolant_model()
    assert sd._bin_2d_deviations(model2, [], [], []) == _bin_2d_loop(model2, [], [], []) == []
    assert sd._bin_1d_deviations(model1, [], []) == _bin_1d_loop(model1, [], []) == []
    one = ([500.0], [20.0], [1.5])
    assert sd._bin_2d_deviations(model2, *one) == _bin_2d_loop(model2, *one)
    assert sd._bin_1d_deviations(model1, [500.0], [1.5]) == _bin_1d_loop(model1, [500.0], [1.5])
