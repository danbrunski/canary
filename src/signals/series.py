"""Per-sample helpers over one channel's reads (R24.7).

The fuel-plant evaluation, the plant validation and the delivery evidence each
asked the same four questions of a recorded channel, and each wrote the answer
out: the channel as sorted ``(times, values)``, the value *around* an anchor
(nearest read, mean of a window, the state when the reads on both sides
agree), and whether the signal held steady over a window. This is that code,
once. It sits beside :mod:`src.signals.time_lookup` (which owns previous /
next / nearest / bracket *indices*) and :mod:`src.signals.pairing` (which owns
one-to-one pairs) and decides nothing they do not: a read may serve many
anchors here, which is why none of this may stand in for a comparison between
two signals (:func:`src.analysis.compare.compare_channels` is the only one).

All times are float seconds on one clock and every ``times`` is sorted
ascending; neither is checked (the callers sort, as :mod:`time_lookup` says).

Two bracket rules, kept apart on purpose
----------------------------------------

:func:`held_value` and :func:`held_state` both return a value only where the
reads either side of an anchor agree and lie within a declared age, and they
answer **differently when an anchor sits exactly on a read**:

* :func:`held_value` pairs the read *strictly before* the anchor with the
  first read *at or after* it, so an anchor on a read agrees only when the
  read before that one holds the same value (a step that lands exactly on the
  anchor is not "held"), and an anchor on the first read has no bracket.
* :func:`held_state` pairs the read *at or before* the anchor with the first
  read *at or after* it, so an anchor on a read is bracketed by that read
  twice and takes its value.

Unifying them would change which samples are eligible in one of the two
analyses, so each keeps its rule and a test pins the difference. A third rule,
the at-or-*after* bracket of ``fuel_comp_restore._bracket``, is a different
question again and stays in its module.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from numpy.typing import NDArray

from src.signals.pairing import PairingPolicy, match_ordered, to_seconds
from src.signals.time_lookup import nearest_sample_indices, values_or_nan

FloatArray = NDArray[np.float64]


@dataclass(frozen=True)
class Series:
    """One channel's finite reads, sorted by time."""

    times: FloatArray
    values: FloatArray

    @property
    def empty(self) -> bool:
        return len(self.times) == 0


def series_of(long: pd.DataFrame, spec: str) -> Series:
    """``spec``'s finite reads from a long frame (``spec``, ``timestamp``,
    ``value``), stably sorted by timestamp."""
    rows = long[long["spec"] == spec].sort_values("timestamp", kind="stable")
    rows = rows[np.isfinite(rows["value"].to_numpy(dtype=float))]
    return Series(to_seconds(rows["timestamp"]), rows["value"].to_numpy(dtype=float))


def pair_series(anchor: FloatArray, series: Series, tolerance_s: float) -> FloatArray:
    """One-to-one, anchor-referenced pairing; unmatched anchors are NaN."""
    out = np.full(len(anchor), np.nan)
    if series.empty or not len(anchor):
        return out
    policy = PairingPolicy.within(f"{tolerance_s}s", reference="a")
    matched = match_ordered(anchor, series.times, policy)
    out[matched.index_a] = series.values[matched.index_b]
    return out


def nearest_value(series: Series, at: FloatArray, max_age_s: float) -> FloatArray:
    """Nearest read within ``max_age_s`` (reuse allowed: slow environment only)."""
    index = nearest_sample_indices(series.times, at, max_age_s=max_age_s)
    return values_or_nan(series.values, index)


def held_value(series: Series, at: FloatArray, max_age_s: float) -> FloatArray:
    """A piecewise-constant reference: the value when the reads either side agree.

    The commanded-phi word is polled near 1 Hz; between two equal reads no more
    than ``max_age_s`` away it held that value, while a nearest-read would
    stamp a step on the wrong side. The read strictly before the anchor and the
    first read at or after it (see the module note on exact hits).
    """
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


def held_state(
    times: FloatArray, state_t: FloatArray, state_v: FloatArray, within: float
) -> FloatArray:
    """A polled state at each time, only where it is bracketed.

    Fuel status is polled far slower than MAF. A time takes the status only
    when the reads just before and just after it agree and both lie within
    ``within`` seconds: a held state, never one carried across a transition or
    a gap (NaN otherwise). The read at or before the time and the first read at
    or after it (see the module note on exact hits).
    """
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


def window_bounds(
    times: FloatArray, at: FloatArray, back_s: float, fwd_s: float
) -> tuple[NDArray[np.intp], NDArray[np.intp]]:
    """``(lo, hi)`` slice bounds of the reads in ``[at - back_s, at + fwd_s]``
    (both ends included), one pair per anchor."""
    lo = np.searchsorted(times, at - back_s, side="left")
    hi = np.searchsorted(times, at + fwd_s, side="right")
    return lo, hi


def window_extremes(
    series: Series, at: FloatArray, back_s: float, fwd_s: float
) -> tuple[FloatArray, FloatArray, NDArray[np.intp]]:
    """Min, max and count of reads in ``[at - back, at + fwd]`` (NaN, NaN, 0
    where the window holds none)."""
    lo, hi = window_bounds(series.times, at, back_s, fwd_s)
    mn = np.full(len(at), np.nan)
    mx = np.full(len(at), np.nan)
    for k, (a, b) in enumerate(zip(lo, hi, strict=True)):
        if b > a:
            mn[k] = series.values[a:b].min()
            mx[k] = series.values[a:b].max()
    return mn, mx, hi - lo


def window_median(series: Series, at: FloatArray, half_s: float) -> FloatArray:
    """Median of one channel's own reads around each anchor (an anti-alias
    filter on a 100 Hz pressure trace, not a cross-signal aggregate)."""
    lo, hi = window_bounds(series.times, at, half_s, half_s)
    out = np.full(len(at), np.nan)
    for k, (a, b) in enumerate(zip(lo, hi, strict=True)):
        if b > a:
            out[k] = float(np.median(series.values[a:b]))
    return out


def window_means(
    times: FloatArray, values: FloatArray, at: FloatArray, half: float
) -> tuple[FloatArray, NDArray[np.intp]]:
    """Mean of ``values`` within ``±half`` s of each ``at`` (both ends
    included), and the count."""
    total = np.concatenate([[0.0], np.cumsum(values)])
    lo, hi = window_bounds(times, at, half, half)
    count = hi - lo
    mean = np.where(count > 0, (total[hi] - total[lo]) / np.maximum(count, 1), np.nan)
    return mean, count


def steady_over_window(
    series: Series,
    at: FloatArray,
    *,
    window_s: float,
    centre: FloatArray,
    max_span: float,
    min_reads: int,
) -> NDArray[np.bool_]:
    """Whether ``series`` held steady over the ``window_s`` before each anchor:
    its range over the window, relative to ``centre`` (the value the caller
    judges the span against, per anchor), is within ``max_span``, and the window
    holds at least ``min_reads`` reads. A zero or NaN ``centre``, or a window
    with no reads, is not steady."""
    mn, mx, n = window_extremes(series, at, window_s, 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        steady = (mx - mn) / centre <= max_span
    return np.asarray(steady & (n >= min_reads), dtype=bool)
