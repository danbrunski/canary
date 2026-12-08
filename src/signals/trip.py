"""Per-trip summary: scalar metrics reduced from a wide telemetry frame.

:func:`summarize_trip` runs :func:`~src.signals.derived.compute_derived_channels`
and reads the final cumulative values, then times the acceleration events
(0-60 mph, 1/4-mile ET and trap speed) from the speed trace. It was part of
``derived.py`` until R26.5: a per-trip report is not a signal formula.
``src.signals.derived`` re-exports :class:`TripSummary` and
:func:`summarize_trip`. ``TripSummary.to_dict()`` is the persisted
``trip_summary.json`` payload (``tests/test_trip_summary_pin.py``).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from src.config import VehicleParameters
from src.signals.derived import (
    _GAL_PER_L,
    _MI_PER_KM,
    _cumulative_time_integral,
    _idle_indicators,
    _road_speed,
    _series,
    compute_derived_channels,
    fuel_basis,
    fuel_properties,
)
from src.signals.speed_correction import SpeedCorrection

if TYPE_CHECKING:
    from src.signals.afr import AfrCalibration

__all__ = ["TripSummary", "summarize_trip"]

_KPH_PER_MPH = 1.609344
_SIXTY_MPH_KPH = 60.0 * _KPH_PER_MPH
_QUARTER_MILE_M = 402.336
#: A launch starts at ≤ ~2 mph; a clean accel run never drops back to that.
_LAUNCH_SPEED_KPH = 2.0 * _KPH_PER_MPH
#: An accel run (0-60, 1/4-mile) is only trustworthy on a *dense* speed
#: trace; a gap longer than this breaks the run rather than interpolating
#: through it. Deliberately much tighter than the trip-integral cap
#: (``derived.MAX_INTEGRATION_DT_S``) — mis-timing a launch matters,
#: mis-crediting 30 s of cruise does not.
_ACCEL_MAX_SEGMENT_DT_S = 5.0


@dataclass(frozen=True)
class TripSummary:
    """Scalar trip metrics. ``None`` = inputs absent / event never occurred.

    Distance and every speed are road speed through the vehicle's
    :class:`~src.signals.speed_correction.SpeedCorrection`; ``speed_basis`` and
    ``fuel_basis`` say which correction and which fuel constants were used.
    Both are required: a vehicle with no measured ratio integrates the ECM's
    speed as reported and says so there, so a figure never reads as corrected
    when it was not (M01.2, M01.3(b)).
    """

    duration_s: float
    distance_km: float | None
    fuel_used_l: float | None
    avg_economy_l_per_100km: float | None
    avg_economy_mpg: float | None
    co2_kg: float | None
    idle_time_s: float | None
    #: Idle time over :attr:`engine_running_s` (M01.6). It divided by
    #: ``duration_s`` until 2026-11-13 (trip-summary schema v5), which counts
    #: key-on engine-off time, so a drive that sat at KOEO read a smaller idle
    #: fraction than it idled. ``None`` when the engine never ran or rpm or
    #: speed is absent.
    idle_fraction: float | None
    #: Time the engine ran (rpm >= ``ENGINE_RUNNING_MIN_RPM``, the definition
    #: ``vehicle_state`` shares) on the rows that carry rpm and speed, the
    #: idle-time integral's own rows: the denominator of :attr:`idle_fraction`.
    #: ``None`` when rpm or speed is absent; ``0.0`` when the engine never ran.
    engine_running_s: float | None
    max_speed_kph: float | None
    #: Trip average speed (distance / elapsed time), not average of the speed
    #: trace — cheap from the same totals ``summarize_trip`` already has, and
    #: the more standard "trip computer" definition. ``None`` whenever
    #: ``distance_km`` is ``None`` (no speed channel) or the trip has zero
    #: duration. Noted absent in review (Task 1.6).
    avg_speed_kph: float | None
    zero_to_60_mph_s: float | None
    quarter_mile_s: float | None
    quarter_mile_trap_kph: float | None
    #: :attr:`SpeedCorrection.basis`: the speed the distance, the speeds and
    #: the acceleration figures were computed on.
    speed_basis: str
    #: :func:`fuel_basis`: the fuel constants and the fuel-cut handling.
    fuel_basis: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _accel_metrics(
    speed_kph: pd.Series, t_s: pd.Series
) -> tuple[float | None, float | None, float | None]:
    """0-60 mph time and 1/4-mile ET / trap speed from the speed trace.

    A run starts at the **last** sample at or below launch speed (~2 mph):
    every such sample restarts the clock and zeroes the distance, so time
    spent waiting at the line is never counted (M01.1 — the clock used to
    start at the *first* stopped sample, and 30 s at 0 km/h turned a 9 s
    0-60 into 39 s). A run that drops back to launch speed is thereby
    abandoned and a new one begins; a non-finite speed or a gap outside
    ``(0, _ACCEL_MAX_SEGMENT_DT_S]`` ends the run. Distance is the
    trapezoid integral of speed. Reports the best (minimum) time across runs.

    Crossings are **linearly interpolated** between the two samples that
    straddle them, so a 1 Hz trace does not quantize the result to whole
    seconds: the 60 mph time interpolates speed, the quarter-mile ET
    interpolates the cumulative distance, and the trap speed is the speed
    interpolated at that same instant. The start is not interpolated: it is
    the last stopped sample, so the figures can read long by up to one
    sample interval of the moment the truck actually left the line.
    """
    speed = speed_kph.to_numpy(dtype=float)
    t = t_s.to_numpy(dtype=float)
    n = len(speed)
    best_060: float | None = None
    best_qm: float | None = None
    best_qm_trap: float | None = None
    #: Time of the last at-or-below-launch-speed sample of the current run;
    #: ``None`` while no run is in progress.
    launch_t: float | None = None
    dist_m = 0.0
    got_060 = False
    for j in range(n):
        v = speed[j]
        if not np.isfinite(v):
            launch_t = None
            continue
        if launch_t is not None:
            seg_dt = t[j] - t[j - 1]
            if seg_dt <= 0 or seg_dt > _ACCEL_MAX_SEGMENT_DT_S:
                launch_t = None
        if v <= _LAUNCH_SPEED_KPH:
            # At (or back at) the line: the clock restarts here.
            launch_t = float(t[j])
            dist_m = 0.0
            got_060 = False
            continue
        if launch_t is None:
            continue
        v_prev = speed[j - 1]
        t_prev = t[j - 1]
        # ``v_prev`` is in this run, so it is below 60 mph whenever
        # ``got_060`` is unset, and below ``v`` here — the fraction is in (0, 1].
        if not got_060 and v >= _SIXTY_MPH_KPH:
            frac = (_SIXTY_MPH_KPH - v_prev) / (v - v_prev)
            et_060 = float(t_prev + frac * seg_dt - launch_t)
            if best_060 is None or et_060 < best_060:
                best_060 = et_060
            got_060 = True
        seg_m = (v + v_prev) / 2.0 / 3.6 * seg_dt
        if dist_m + seg_m >= _QUARTER_MILE_M:
            frac = (_QUARTER_MILE_M - dist_m) / seg_m
            et_qm = float(t_prev + frac * seg_dt - launch_t)
            if best_qm is None or et_qm < best_qm:
                best_qm = et_qm
                best_qm_trap = float(v_prev + frac * (v - v_prev))
            # A run ends at the quarter mile; the next needs a new stop.
            launch_t = None
            continue
        dist_m += seg_m
    return best_060, best_qm, best_qm_trap


def summarize_trip(
    wide: pd.DataFrame,
    vehicle: VehicleParameters,
    *,
    speed_correction: SpeedCorrection,
    calibration: AfrCalibration | None = None,
) -> TripSummary:
    """Reduce a wide telemetry frame to a :class:`TripSummary`.

    Runs :func:`compute_derived_channels` internally, then reads the final
    cumulative values and computes the acceleration metrics from the speed
    trace. Safe on a frame missing any/all inputs — every optional metric
    becomes ``None``.
    """
    if wide.empty or "timestamp" not in wide.columns:
        return TripSummary(
            duration_s=0.0,
            distance_km=None,
            fuel_used_l=None,
            avg_economy_l_per_100km=None,
            avg_economy_mpg=None,
            co2_kg=None,
            idle_time_s=None,
            idle_fraction=None,
            engine_running_s=None,
            max_speed_kph=None,
            avg_speed_kph=None,
            zero_to_60_mph_s=None,
            quarter_mile_s=None,
            quarter_mile_trap_kph=None,
            speed_basis=speed_correction.basis,
            fuel_basis=fuel_basis(vehicle, wide),
        )
    enriched = compute_derived_channels(
        wide, vehicle, speed_correction=speed_correction, calibration=calibration
    )
    ts = pd.to_datetime(enriched["timestamp"], utc=True)
    duration_s = float((ts.iloc[-1] - ts.iloc[0]).total_seconds()) if len(ts) > 1 else 0.0
    fuel = fuel_properties(vehicle)

    def _last(col: str) -> float | None:
        if col not in enriched.columns:
            return None
        s = enriched[col].dropna()
        return float(s.iloc[-1]) if not s.empty else None

    distance_km = _last("derived:TRIP_DISTANCE_KM")
    fuel_used_l = _last("derived:FUEL_USED_L")
    idle_time_s = _last("derived:IDLE_TIME_S")
    avg_l100: float | None = None
    avg_mpg: float | None = None
    if fuel_used_l is not None and fuel_used_l > 0 and distance_km is not None and distance_km > 0:
        avg_l100 = fuel_used_l / distance_km * 100.0
        avg_mpg = (distance_km * _MI_PER_KM) / (fuel_used_l * _GAL_PER_L)
    speed = _road_speed(enriched, speed_correction)
    rpm = _series(enriched, "obd:RPM", "decoded:ECM_RPM")
    engine_running_s: float | None = None
    if rpm is not None and speed is not None:
        running = _cumulative_time_integral(enriched, _idle_indicators(rpm, speed)[1])
        engine_running_s = float(running.iloc[-1])
    max_speed = float(speed.max()) if speed is not None and speed.notna().any() else None
    avg_speed = (
        distance_km / (duration_s / 3600.0) if distance_km is not None and duration_s > 0 else None
    )
    zero_60: float | None = None
    qm: float | None = None
    qm_trap: float | None = None
    if speed is not None:
        t_s = (ts - ts.iloc[0]).dt.total_seconds().astype(float)
        zero_60, qm, qm_trap = _accel_metrics(
            speed.reset_index(drop=True), t_s.reset_index(drop=True)
        )
    return TripSummary(
        duration_s=duration_s,
        distance_km=distance_km,
        fuel_used_l=fuel_used_l,
        avg_economy_l_per_100km=avg_l100,
        avg_economy_mpg=avg_mpg,
        co2_kg=(fuel_used_l * fuel.co2_kg_per_l if fuel_used_l is not None else None),
        idle_time_s=idle_time_s,
        idle_fraction=(
            idle_time_s / engine_running_s
            if idle_time_s is not None and engine_running_s is not None and engine_running_s > 0
            else None
        ),
        engine_running_s=engine_running_s,
        max_speed_kph=max_speed,
        avg_speed_kph=avg_speed,
        zero_to_60_mph_s=zero_60,
        quarter_mile_s=qm,
        quarter_mile_trap_kph=qm_trap,
        speed_basis=speed_correction.basis,
        fuel_basis=fuel_basis(vehicle, wide),
    )
