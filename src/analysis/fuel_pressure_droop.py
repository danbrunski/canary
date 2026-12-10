"""The arithmetic of the fuel-pressure droop evidence, without a ledger (R25.5).

:func:`~src.analysis.delivery_evidence.mint_fuel_pressure_droop` is the tool: it
reads a stored session, applies the fault model's policy and appends evidence.
What it computes lives here so the numbers can be read, and tested, apart from
the record that carries them:

* :func:`long_reads` and :func:`closed_loop_reads`: a channel as sorted reads,
  and the MAF reads that count as closed-loop pressure observations (the mean
  rail pressure inside the declared window, the fuel status held on both sides);
* :func:`non_overlapping` and :func:`median_se`: the standard error of a median
  over windows that share no sample (M01.14);
* :func:`compare_pressure`: the closed-loop low-airflow reference against a
  target group: ratio, droop, the injector flow lost to it, its standard error
  and the low-airflow drift between the drive's halves;
* :func:`droop_sign` and :func:`flow_loss_sign`: the sign a result may carry,
  and why it may not.

The record keeps what is about the drive and the vehicle (which gates applied,
whether the drive informed the constants, which noise floor): none of that is
arithmetic.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from numpy.typing import NDArray

from src.signals.pairing import to_seconds
from src.signals.series import held_state, window_means

__all__ = [
    "CLOSED_LOOP_STATUS",
    "ClosedLoopReads",
    "PressureComparison",
    "closed_loop_reads",
    "compare_pressure",
    "droop_sign",
    "flow_loss_sign",
    "long_reads",
    "median_se",
    "non_overlapping",
]

FloatArray = NDArray[np.float64]

#: SAE J1979 PID 0x03 fuel system status: 2 = closed loop using the oxygen
#: sensor (4 = open loop for load, :data:`src.analysis.tuning.OPEN_LOOP`).
CLOSED_LOOP_STATUS = 2.0

#: Why a high-airflow droop that sits inside its own uncertainty carries no sign.
DROOP_WITHIN_UNCERTAINTY = (
    "within the drive's own uncertainty; no healthy-droop floor exists to call the pressure steady"
)
#: Why a flow loss whose margin straddles the delivery error's detectable change carries none.
LOSS_STRADDLES_DETECTABLE = (
    "the flow loss and its margin straddle the delivery error's detectable "
    "change: it neither explains nor rules out a detectable lean"
)


def long_reads(frame: pd.DataFrame, spec: str) -> tuple[FloatArray, FloatArray, pd.Series]:
    """``spec``'s reads from a long frame, stably sorted by timestamp:
    ``(seconds, values, UTC stamps)``. A value that is not a number is NaN and
    stays (a held state reads on either side of it)."""
    rows = frame[frame["spec"] == spec].sort_values("timestamp", kind="stable")
    stamps = pd.to_datetime(rows["timestamp"], utc=True)
    times = np.asarray(to_seconds(stamps), dtype=float)
    values = pd.to_numeric(rows["value"], errors="coerce").to_numpy(dtype=float)
    return times, values, stamps


def non_overlapping(times: FloatArray, half: float) -> NDArray[np.intp]:
    """Indices of ``times`` whose ``±half`` windows share no sample.

    Greedy in time order: a read is kept when it lies more than ``2 * half``
    after the last one kept (:func:`~src.signals.series.window_means` includes both window ends,
    so windows exactly ``2 * half`` apart would share an edge sample).
    """
    order = np.argsort(times, kind="stable")
    kept: list[int] = []
    last = -np.inf
    for i in order:
        if times[i] > last + 2.0 * half:
            kept.append(int(i))
            last = float(times[i])
    return np.asarray(kept, dtype=int)


def median_se(times: FloatArray, values: FloatArray, half: float) -> float:
    """Standard error of the median of window means ``values`` taken at ``times``.

    Normal approximation, 1.2533 sd / sqrt n, over **non-overlapping windows
    only** (M01.14): MAF reads at 4-15 Hz put their ±0.25 s windows 60-90 %
    over one another, so neighbouring means share most of their samples and
    counting each as independent made the error about 2x too tight. Windows
    that share no sample are independent while the pressure noise decorrelates
    within a window (the 100 Hz trace's aliased pulsation does). Deterministic,
    unlike a block bootstrap, so re-minting a drive reproduces its record; per
    pull would leave a drive a handful of values. The median itself is still
    taken over every read.
    """
    independent = values[non_overlapping(times, half)]
    if len(independent) < 2:
        return float("inf")
    return float(1.2533 * np.std(independent, ddof=1) / np.sqrt(len(independent)))


@dataclass(frozen=True)
class ClosedLoopReads:
    """The pressure and MAF channels of one drive, on one clock.

    ``mean`` is the rail pressure averaged inside ``±window_s`` of each MAF read
    (the 100 Hz trace aliases injector pulsation, so one sample is not a
    pressure) and ``usable`` marks the MAF reads that count: enough pressure
    samples in the window, running, and a closed-loop fuel status held on both
    sides of the read (fuel status is polled far slower than MAF).
    """

    pressure_t: FloatArray
    pressure_v: FloatArray
    maf_t: FloatArray
    maf_v: FloatArray
    maf_stamps: pd.Series
    mean: FloatArray
    usable: NDArray[np.bool_]

    def low(self, policy: dict[str, Any]) -> NDArray[np.bool_]:
        """Usable reads below the low-airflow limit: the reference group."""
        return self.usable & (self.maf_v < float(policy["low_airflow_max_gs"]))

    def high(self, policy: dict[str, Any]) -> NDArray[np.bool_]:
        """Usable reads at or above the high-airflow limit."""
        return self.usable & (self.maf_v >= float(policy["high_airflow_min_gs"]))


def closed_loop_reads(
    frame: pd.DataFrame, policy: dict[str, Any], *, pressure: str, maf: str, fuel_status: str
) -> ClosedLoopReads:
    """The reads of ``frame`` (a ``read_channels`` long frame) the droop uses,
    under the fault model residual's ``policy``."""
    p_t, p_v, _ = long_reads(frame, pressure)
    finite = np.isfinite(p_v)
    p_t, p_v = p_t[finite], p_v[finite]
    maf_t, maf_v, maf_stamps = long_reads(frame, maf)
    fs_t, fs_v, _ = long_reads(frame, fuel_status)
    status = held_state(maf_t, fs_t, fs_v, float(policy["fuel_status_bracket_s"]))
    mean, count = window_means(p_t, p_v, maf_t, float(policy["window_s"]))
    usable = (
        (count >= int(policy["min_samples_per_window"]))
        & np.isfinite(maf_v)
        & (maf_v >= float(policy["running_min_maf_gs"]))
        & (status == CLOSED_LOOP_STATUS)
    )
    return ClosedLoopReads(p_t, p_v, maf_t, maf_v, maf_stamps, mean, usable)


@dataclass(frozen=True)
class PressureComparison:
    """A target group's rail pressure against the closed-loop low-airflow
    reference of the same drive.

    ``ratio`` is ``median_target / median_low`` and ``se_ratio`` its standard
    error (a fraction, from :func:`median_se` on each side); ``drift`` is the
    difference between the medians of the reference's two halves in time, as a
    fraction of its median: what the pressure did with airflow held low.
    ``droop_pct`` is ``100 * (1 - ratio)``; ``loss_pct`` the injector flow lost
    to it, ``100 * (1 - sqrt(ratio))`` (flow scales with the square root of the
    pressure across the injector).
    """

    median_low: float
    median_target: float
    ratio: float
    se_ratio: float
    drift: float
    droop_pct: float
    loss_pct: float


def compare_pressure(
    low_t: FloatArray,
    low_p: FloatArray,
    target_t: FloatArray,
    target_p: FloatArray,
    window_s: float,
) -> PressureComparison:
    """Compare window-mean pressures ``target_p`` (read at ``target_t``) with the
    reference ``low_p`` (at ``low_t``)."""
    med_low, med_target = float(np.median(low_p)), float(np.median(target_p))
    se_low = median_se(low_t, low_p, window_s)
    se_target = median_se(target_t, target_p, window_s)
    halves = np.array_split(low_p[np.argsort(low_t)], 2)
    drift = abs(float(np.median(halves[0])) - float(np.median(halves[1]))) / med_low
    ratio = med_target / med_low
    se_ratio = ratio * float(np.hypot(se_low / med_low, se_target / med_target))
    return PressureComparison(
        median_low=med_low,
        median_target=med_target,
        ratio=ratio,
        se_ratio=se_ratio,
        drift=drift,
        droop_pct=100.0 * (1.0 - ratio),
        loss_pct=100.0 * (1.0 - float(np.sqrt(ratio))),
    )


def droop_sign(droop: float, margin: float) -> tuple[str | None, str | None]:
    """``(sign, refusal)`` for a high-airflow droop and its margin (percent).

    ``+`` fell, ``-`` rose, beyond the margin; inside it there is no sign, and
    the refusal says no healthy-droop floor exists to call it steady.
    """
    if droop - margin > 0:
        return "+", None
    if droop + margin < 0:
        return "-", None
    return None, DROOP_WITHIN_UNCERTAINTY


def flow_loss_sign(loss: float, margin: float, detectable: float) -> tuple[str | None, str | None]:
    """``(sign, refusal)`` for a flow loss against the delivery error's
    detectable change (all percent): ``+`` when the loss alone could produce a
    lean the delivery residual detects, ``-`` the opposite, ``0`` when it could
    not; a loss whose margin straddles the detectable change carries none."""
    if loss - margin >= detectable:
        return "+", None
    if loss + margin <= -detectable:
        return "-", None
    if abs(loss) + margin < detectable:
        return "0", None
    return None, LOSS_STRADDLES_DETECTABLE
