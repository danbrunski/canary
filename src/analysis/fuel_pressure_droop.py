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
* :class:`InjectorPressure` and :func:`injector_pressure`: a group's reads as
  the pressure the regulator holds and the manifold terms around it, from the
  fuel system's declaration (M01.14);
* :func:`compare_pressure`: the closed-loop low-airflow reference against a
  target group: the regulated pressure's ratio and droop, the injector flow
  lost (from the pressure *across* the injector), their standard errors and the
  low-airflow drift between the drive's halves;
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

from src.analysis.fuel_system import Compensation, Regulator
from src.signals.pairing import to_seconds
from src.signals.series import held_state, window_means

__all__ = [
    "CLOSED_LOOP_STATUS",
    "ClosedLoopReads",
    "InjectorPressure",
    "PressureComparison",
    "closed_loop_reads",
    "compare_pressure",
    "droop_sign",
    "flow_loss_sign",
    "injector_pressure",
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
class InjectorPressure:
    """One group's reads as the pressure across the injector needs them (M01.14).

    All three are per read, kPa, and required: no comparison can be formed
    without saying what the manifold did.

    * ``regulated``: the pressure the regulator holds. The rail gauge pressure
      for a ``returnless`` regulator, rail gauge minus manifold-over-ambient
      (the pressure across the injector) for a ``manifold_referenced`` one.
      Its fall is the droop: what the pump and regulator did.
    * ``uncompensated``: manifold pressure above what the regulator and the
      injector model allow for; positive takes flow the ECM does not know it
      lost. Boost, on a returnless rail under a vacuum-only injector model.
    * ``compensated``: the manifold term the injector model adds to the
      pressure it assumes (ambient minus the manifold pressure it
      compensates to). Vacuum, under that model.

    The pressure across the injector is ``regulated - uncompensated +
    compensated`` above the regulated reference's nominal, and the model
    assumes ``nominal + compensated``.
    """

    regulated: FloatArray
    uncompensated: FloatArray
    compensated: FloatArray

    def __post_init__(self) -> None:
        if not len(self.regulated) == len(self.uncompensated) == len(self.compensated):
            raise ValueError("one regulated, uncompensated and compensated value per read")

    @property
    def effective(self) -> FloatArray:
        """The regulated pressure less the manifold pressure nobody compensates."""
        return self.regulated - self.uncompensated

    def keep(self, mask: NDArray[np.bool_]) -> InjectorPressure:
        return InjectorPressure(
            self.regulated[mask], self.uncompensated[mask], self.compensated[mask]
        )


def injector_pressure(
    rail_gauge_kpa: FloatArray,
    manifold_over_ambient_kpa: FloatArray,
    *,
    regulator: Regulator,
    compensates: Compensation,
) -> InjectorPressure:
    """Split each read's pressure across the injector as :class:`InjectorPressure`.

    ``manifold_over_ambient_kpa`` is manifold absolute minus baro per read:
    positive is boost, negative vacuum, zero at ambient (the
    ``ambient_upper_bound`` source passes zeros). The pressure across the
    injector is ``rail_gauge - manifold_over_ambient``
    (:func:`src.analysis.fuel_plant.injector_delta_p_kpa`). The injector model
    compensates to ``m_hat``: the manifold under ``vacuum_and_boost``, the
    manifold clipped at ambient under ``vacuum`` (it cannot represent boost),
    ambient under ``nothing``.
    """
    rail = np.asarray(rail_gauge_kpa, dtype=float)
    over = np.asarray(manifold_over_ambient_kpa, dtype=float)
    if compensates == "vacuum":
        compensated_over = np.minimum(over, 0.0)
    elif compensates == "vacuum_and_boost":
        compensated_over = over
    else:
        compensated_over = np.zeros_like(over)
    if regulator == "manifold_referenced":
        # The regulator holds rail minus manifold; the declaration requires an
        # injector model that compensates nothing (FuelSystemDeclaration).
        return InjectorPressure(rail - over, np.zeros_like(over), np.zeros_like(over))
    return InjectorPressure(rail, over - compensated_over, -compensated_over)


@dataclass(frozen=True)
class PressureComparison:
    """A target group's pressures against the closed-loop low-airflow
    reference of the same drive.

    ``ratio`` is ``median_target / median_low`` of the *regulated* pressure
    (:class:`InjectorPressure`) and ``se_ratio`` its standard error (a
    fraction, from :func:`median_se` on each side); ``drift`` is the
    difference between the medians of the reference's two halves in time, as a
    fraction of its median: what the pressure did with airflow held low.
    ``droop_pct`` is ``100 * (1 - ratio)``.

    ``flow_ratio`` is the injector flow factor's square, the pressure across
    the injector over the pressure the injector model assumes: the reference's
    median effective pressure ``P`` stands for the model's nominal, and each
    target read contributes ``P (e + c) / (P + c)`` (``e`` its effective
    pressure, ``c`` the compensated manifold term), the gauge pressure that at
    ambient manifold would flow as that read did relative to the model.
    ``flow_ratio`` is the median of those over ``P``; ``se_flow_ratio`` and
    ``flow_drift`` are its error and the reference drift, the same way.
    ``loss_pct`` is ``100 * (1 - sqrt(flow_ratio))``: flow scales with the
    square root of the pressure across the injector. With the manifold at
    ambient (both terms zero) the flow ratio is the regulated ratio exactly.
    """

    median_low: float
    median_target: float
    ratio: float
    se_ratio: float
    drift: float
    droop_pct: float
    flow_ratio: float
    se_flow_ratio: float
    flow_drift: float
    loss_pct: float


def _median_ratio(
    low_t: FloatArray, low: FloatArray, target_t: FloatArray, target: FloatArray, window_s: float
) -> tuple[float, float, float, float, float]:
    """``(median_low, median_target, ratio, se_ratio, drift)``."""
    med_low, med_target = float(np.median(low)), float(np.median(target))
    se_low = median_se(low_t, low, window_s)
    se_target = median_se(target_t, target, window_s)
    halves = np.array_split(low[np.argsort(low_t)], 2)
    drift = abs(float(np.median(halves[0])) - float(np.median(halves[1]))) / med_low
    ratio = med_target / med_low
    se_ratio = ratio * float(np.hypot(se_low / med_low, se_target / med_target))
    return med_low, med_target, ratio, se_ratio, drift


def compare_pressure(
    low_t: FloatArray,
    low: InjectorPressure,
    target_t: FloatArray,
    target: InjectorPressure,
    window_s: float,
) -> PressureComparison:
    """Compare the ``target`` group's reads (at ``target_t``, window means) with
    the reference ``low`` (at ``low_t``)."""
    med_low, med_target, ratio, se_ratio, drift = _median_ratio(
        low_t, low.regulated, target_t, target.regulated, window_s
    )
    nominal = float(np.median(low.effective))
    e, c = target.effective, target.compensated
    # P (e + c) / (P + c), written so that c = 0 returns e bit for bit.
    equivalent = e + c * (nominal - e) / (nominal + c)
    _, _, flow_ratio, se_flow_ratio, flow_drift = _median_ratio(
        low_t, low.effective, target_t, equivalent, window_s
    )
    return PressureComparison(
        median_low=med_low,
        median_target=med_target,
        ratio=ratio,
        se_ratio=se_ratio,
        drift=drift,
        droop_pct=100.0 * (1.0 - ratio),
        flow_ratio=flow_ratio,
        se_flow_ratio=se_flow_ratio,
        flow_drift=flow_drift,
        loss_pct=100.0 * (1.0 - float(np.sqrt(flow_ratio))),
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
