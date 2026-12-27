"""Charge-air pressure and temperature per session, for the charts (M02.3).

One point per port instant, thinned to at most one per :data:`THIN_SECONDS`:
the sample with the middle voltage of its slot, so every value shown was
observed at the time shown. Polled channels are joined on when they were
acquired, the nearest within :data:`MAX_AGE_S`; a miss is null, never a held
value. The scale is applied here, at read time
(:mod:`src.vehicle.charge_air`), and nothing is written back.

Pure analysis over session directories:
:mod:`src.control.workbench_jobs` runs it in the bounded single-flight child.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt
import pandas as pd

from src.analysis.channels import read_channels
from src.analysis.workbench import (
    AIRFLOW_SPEC,
    BARO_SPEC,
    RPM_SPEC,
    TIMING_SPEC,
    session_revision,
    session_span,
)
from src.operating import ENGINE_RUNNING_MIN_RPM
from src.paths import BINDINGS_YAML, DIDS_YAML
from src.storage.session_files import PARQUET_PATTERN
from src.vehicle.charge_air import (
    NOMINAL_SUPPLY_VOLTS,
    ChargeAirSensor,
    absolute_kpa_array,
    charge_temp_c_array,
)
from src.vehicle.tune_revisions import TuneRevisionRegistry, session_dated_at

THROTTLE_SPEC = "obd:THROTTLE_POS"
INLET_TEMP_SPEC = "obd:INTAKE_TEMP"

#: At most one point per this many seconds.
THIN_SECONDS = 0.1
#: Where boost stops following the pedal on the dev truck. The ECM held 53-65 %
#: at full pedal on its limited tunes, so 60 lost half the pulls (8 at 50, 4 at
#: 60 on _capture-tuning-2026-12-27T151142; medians within about 0.2 psi).
DEFAULT_MIN_THROTTLE = 50.0
#: A pull is throttle at or above ``min_throttle`` for at least this long ...
PULL_MIN_SECONDS = 1.5
#: ... with no gap between throttle readings longer than this.
PULL_MAX_GAP_SECONDS = 1.5
#: Points kept either side of a pull, so a trace has its lead-in and lift.
PULL_MARGIN_SECONDS = 2.0
#: ``steady``: within these fractions of both neighbors ... The pressure must
#: hold; engine speed may climb, as it does through a pull (4 % threw out most
#: of a fast one, and 12 % let the manifold still filling through).
STEADY_VOLTS_FRACTION = 0.04
STEADY_RPM_FRACTION = 0.08
#: ... this far away, interpolated between samples no further apart than the gap.
STEADY_STEP_SECONDS = 0.5
STEADY_MAX_GAP_SECONDS = 1.2

#: How far from a port instant each joined channel's sample may be. The engine
#: channels move in tenths of a second and are polled at 1.5 Hz or better. The
#: barometer and inlet air move over minutes, and an ordinary (non-capture)
#: drive polls the barometer only every 15 s (measured 2026-12-26), so a
#: tighter bound left most of such a drive without boost; 20 s is under 0.5 kPa
#: of altitude at road speed.
MAX_AGE_S: dict[str, float] = {
    "volts": 0.05,
    "ohms": 0.25,
    "rpm": 0.5,
    "throttle": 0.5,
    "maf": 0.5,
    "timing": 0.5,
    "baro": 20.0,
    "inlet": 20.0,
}

_Floats = npt.NDArray[np.float64]


def _empty_counts() -> dict[str, int]:
    return {
        "rows": 0,
        "kept": 0,
        "below_throttle": 0,
        "no_throttle": 0,
        "engine_off": 0,
        "no_baro": 0,
    }


def _entry(
    session: Path,
    registry: TuneRevisionRegistry | None,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    started = session_dated_at(session)
    return {
        "session": session.name,
        "revision": session_revision(session, registry)["revision"],
        "started_at": None if started is None else pd.Timestamp(started).isoformat(),
        "available": reason is None,
        "unavailable_reason": reason,
        "baro_kpa": None,
        "points": [],
        "pulls": [],
        "counts": _empty_counts(),
    }


def _series(long: pd.DataFrame, spec: str | None, origin: pd.Timestamp) -> pd.DataFrame:
    """``t`` (seconds from ``origin``) and ``value`` of one spec, time-ordered."""
    rows = long[long["spec"] == spec]
    seconds = (rows["timestamp"] - origin).dt.total_seconds()
    out = pd.DataFrame({"t": seconds.to_numpy(float), "value": rows["value"].to_numpy(float)})
    return pd.DataFrame(out.dropna().sort_values("t", kind="stable").reset_index(drop=True))


def _thin(series: pd.DataFrame) -> pd.DataFrame:
    """The middle-valued sample of each :data:`THIN_SECONDS` slot."""
    if series.empty:
        return series
    slot = np.floor(series["t"].to_numpy() / THIN_SECONDS).astype(np.int64)
    order = np.lexsort((series["value"].to_numpy(), slot))
    _, start, count = np.unique(slot[order], return_index=True, return_counts=True)
    middle = order[start + (count - 1) // 2]
    thinned: pd.DataFrame = series.iloc[middle].reset_index(drop=True)
    return thinned


def _join(points: pd.DataFrame, other: pd.DataFrame, max_age_s: float) -> _Floats:
    """``other``'s value nearest each point's instant, NaN beyond ``max_age_s``."""
    if other.empty or points.empty:
        return np.full(len(points), np.nan)
    joined = pd.merge_asof(
        points[["t"]],
        other,
        on="t",
        direction="nearest",
        tolerance=max_age_s,  # type: ignore[arg-type]  # float keys take a float
    )
    return np.asarray(joined["value"].to_numpy(float))


def _interpolated(series: pd.DataFrame, at: _Floats) -> _Floats:
    """Linear between the bracketing samples, NaN outside them or across a gap."""
    t = series["t"].to_numpy(float)
    if len(t) < 2:
        return np.full(len(at), np.nan)
    upper = np.clip(np.searchsorted(t, at, side="left"), 1, len(t) - 1)
    bracketed = (at >= t[0]) & (at <= t[-1]) & (t[upper] - t[upper - 1] <= STEADY_MAX_GAP_SECONDS)
    values = np.interp(at, t, series["value"].to_numpy(float))
    return np.asarray(np.where(bracketed, values, np.nan))


def _steady(series: pd.DataFrame, at: _Floats, fraction: float) -> npt.NDArray[np.bool_]:
    """Within ``fraction`` of both neighbors; unknown is not steady."""
    now = _interpolated(series, at)
    out = np.ones(len(at), dtype=bool)
    for step in (-STEADY_STEP_SECONDS, STEADY_STEP_SECONDS):
        other = _interpolated(series, at + step)
        with np.errstate(invalid="ignore"):
            out &= np.abs(other - now) <= fraction * np.abs(now)
    return out


def _stretches(throttle: pd.DataFrame, min_throttle: float) -> list[tuple[float, float]]:
    """``(start, end)`` of each pull."""
    out: list[tuple[float, float]] = []
    start: float | None = None
    end = 0.0

    def close() -> None:
        if start is not None and end - start >= PULL_MIN_SECONDS:
            out.append((start, end))

    for t, value in zip(throttle["t"].tolist(), throttle["value"].tolist(), strict=True):
        if value < min_throttle:
            close()
            start = None
            continue
        if start is None or t - end > PULL_MAX_GAP_SECONDS:
            close()
            start = t
        end = t
    close()
    return out


def _number(value: float, digits: int) -> float | None:
    return None if not np.isfinite(value) else round(float(value), digits)


def _peak(values: _Floats, digits: int) -> float | None:
    finite = values[np.isfinite(values)]
    return None if finite.size == 0 else round(float(finite.max()), digits)


#: Point fields and the decimals each carries.
_FIELDS: tuple[tuple[str, int], ...] = (
    ("t_s", 3),
    ("rpm", 1),
    ("volts", 4),
    ("ratio", 5),
    ("ohms", 1),
    ("map_kpa", 2),
    ("boost_kpa", 2),
    ("pressure_ratio", 4),
    ("charge_temp_c", 2),
    ("inlet_temp_c", 1),
    ("maf_g_s", 2),
    ("throttle_pct", 1),
    ("timing_deg", 1),
)


def charge_air_session(
    session: Path,
    *,
    sensor: ChargeAirSensor,
    slope_kpa_per_v: float,
    offset_kpa: float,
    registry: TuneRevisionRegistry | None,
    min_throttle: float = DEFAULT_MIN_THROTTLE,
    bindings_path: Path = BINDINGS_YAML,
    dids_path: Path = DIDS_YAML,
) -> dict[str, Any]:
    """One session's points, pulls and gate counts, or why it has none.

    ``counts`` accounts for every thinned port instant: ``rows`` is
    ``kept + below_throttle + no_throttle + engine_off``, and ``no_baro`` is how many of the
    kept points had no barometer reading near enough, so have no boost.
    """
    valid_from = pd.Timestamp(sensor.valid_from)
    refused = (
        f"recorded before {valid_from.strftime('%Y-%m-%dT%H:%M:%SZ')}, when the charge-air "
        "port was miswired: its readings are not converted"
    )
    _first, last, rows_stored = session_span(session)
    if not rows_stored and not any(session.glob(PARQUET_PATTERN)):
        return _entry(session, registry, reason="this session directory holds no telemetry")
    if last is not None and pd.Timestamp(last) < valid_from:
        return _entry(session, registry, reason=refused)

    pressure = sensor.pressure
    resistance_channel = sensor.temperature.resistance_channel
    voltage_channel = pressure.voltage_channel
    specs = [
        pressure.ratio_channel,
        *([voltage_channel] if voltage_channel else []),
        resistance_channel,
        RPM_SPEC,
        THROTTLE_SPEC,
        AIRFLOW_SPEC,
        TIMING_SPEC,
        BARO_SPEC,
        INLET_TEMP_SPEC,
    ]
    long = read_channels(
        session, specs, bindings_path=bindings_path, dids_path=dids_path, acquired_time=True
    )
    started = session_dated_at(session)
    if long.empty or started is None:
        return _entry(
            session,
            registry,
            reason=f"this session did not record {pressure.ratio_channel} (the charge-air port)",
        )
    origin = pd.Timestamp(started)

    ratio = _series(long, pressure.ratio_channel, origin)
    if ratio.empty:
        return _entry(
            session,
            registry,
            reason=(
                f"this session holds no reading of {pressure.ratio_channel}: the charge-air "
                "port was not collected, or only reported a fault"
            ),
        )
    valid_from_s = (valid_from - origin).total_seconds()
    ratio = ratio[ratio["t"] >= valid_from_s].reset_index(drop=True)
    if ratio.empty:
        return _entry(session, registry, reason=refused)

    baro = _series(long, BARO_SPEC, origin)
    if baro.empty:
        return _entry(
            session,
            registry,
            reason=(
                f"this session did not record {BARO_SPEC}, so boost above ambient cannot be "
                "computed"
            ),
        )
    window = sensor.diagnostic_window_v
    volts_full = NOMINAL_SUPPLY_VOLTS * ratio["value"].to_numpy(float)
    if not ((volts_full >= window[0]) & (volts_full <= window[1])).any():
        return _entry(
            session,
            registry,
            reason=(
                f"every reading of {pressure.ratio_channel} is outside the sensor's "
                f"{window[0]}-{window[1]} V window: a fault or an unplugged sensor, not a pressure"
            ),
        )

    throttle = _series(long, THROTTLE_SPEC, origin)
    if throttle.empty and min_throttle > 0:
        return _entry(
            session,
            registry,
            reason=(
                f"this session did not record {THROTTLE_SPEC}, so points cannot be filtered by "
                "throttle; ask with min_throttle=0 to see them all"
            ),
        )

    points = _thin(ratio)
    t = points["t"].to_numpy(float)
    joined: dict[str, _Floats] = {
        name: _join(points, _series(long, spec, origin), MAX_AGE_S[name])
        for name, spec in (
            ("volts", voltage_channel),
            ("ohms", resistance_channel),
            ("rpm", RPM_SPEC),
            ("throttle", THROTTLE_SPEC),
            ("maf", AIRFLOW_SPEC),
            ("timing", TIMING_SPEC),
            ("baro", BARO_SPEC),
            ("inlet", INLET_TEMP_SPEC),
        )
    }
    point_ratio = points["value"].to_numpy(float)
    sensor_volts = NOMINAL_SUPPLY_VOLTS * point_ratio
    map_kpa = absolute_kpa_array(
        sensor_volts, slope_kpa_per_v=slope_kpa_per_v, offset_kpa=offset_kpa, window_v=window
    )
    ambient = joined["baro"]
    boost = map_kpa - ambient
    columns: dict[str, _Floats] = {
        "t_s": t,
        "rpm": joined["rpm"],
        "volts": joined["volts"] if voltage_channel else sensor_volts,
        "ratio": point_ratio,
        "ohms": joined["ohms"],
        "map_kpa": map_kpa,
        "boost_kpa": boost,
        "pressure_ratio": map_kpa / ambient,
        "charge_temp_c": charge_temp_c_array(joined["ohms"], sensor.temperature.table_ohm_degc),
        "inlet_temp_c": joined["inlet"],
        "maf_g_s": joined["maf"],
        "throttle_pct": joined["throttle"],
        "timing_deg": joined["timing"],
    }
    rpm_series = _series(long, RPM_SPEC, origin)
    steady = _steady(rpm_series, t, STEADY_RPM_FRACTION) & _steady(
        pd.DataFrame({"t": t, "value": sensor_volts}), t, STEADY_VOLTS_FRACTION
    )

    rpm_t = rpm_series["t"].to_numpy(float)
    rpm_v = rpm_series["value"].to_numpy(float)

    def ran(start: float, end: float) -> bool:
        during = rpm_v[(rpm_t >= start) & (rpm_t <= end)]
        return not len(during) or float(during.max()) >= ENGINE_RUNNING_MIN_RPM

    pulls = [pull for pull in _stretches(throttle, min_throttle) if ran(*pull)]
    keep = np.ones(len(t), dtype=bool)
    no_throttle = np.zeros(len(t), dtype=bool)
    engine_off = np.zeros(len(t), dtype=bool)
    if min_throttle > 0:
        seen = joined["throttle"]
        with np.errstate(invalid="ignore"):
            keep = seen >= min_throttle
        for start, end in pulls:
            keep |= (t >= start - PULL_MARGIN_SECONDS) & (t <= end + PULL_MARGIN_SECONDS)
        no_throttle = ~keep & np.isnan(seen)
        # The pedal floored with the engine off is throttle, and no boost.
        with np.errstate(invalid="ignore"):
            engine_off = keep & (joined["rpm"] < ENGINE_RUNNING_MIN_RPM)
        keep &= ~engine_off

    counts = {
        "rows": len(t),
        "kept": int(keep.sum()),
        "below_throttle": int((~keep & ~no_throttle & ~engine_off).sum()),
        "no_throttle": int(no_throttle.sum()),
        "engine_off": int(engine_off.sum()),
        "no_baro": int((keep & np.isnan(ambient)).sum()),
    }
    kept = np.flatnonzero(keep)
    rounded = {name: [_number(columns[name][i], digits) for i in kept] for name, digits in _FIELDS}
    rows: list[dict[str, Any]] = [
        {**{name: rounded[name][n] for name, _ in _FIELDS}, "steady": bool(steady[i])}
        for n, i in enumerate(kept)
    ]

    entry = _entry(session, registry)
    entry["baro_kpa"] = round(float(np.median(baro["value"])), 1)
    entry["points"] = rows
    entry["pulls"] = [
        {
            "start_s": round(start, 3),
            "duration_s": round(end - start, 3),
            "peak_rpm": _peak(rpm_v[(rpm_t >= start) & (rpm_t <= end)], 1),
            "peak_boost_kpa": _peak(boost[(t >= start) & (t <= end)], 2),
        }
        for start, end in pulls
    ]
    entry["counts"] = counts
    return entry


def charge_air(
    sessions: list[Path],
    *,
    sensor: ChargeAirSensor,
    scale: Mapping[str, Any],
    registry: TuneRevisionRegistry | None,
    min_throttle: float = DEFAULT_MIN_THROTTLE,
    over_budget: Mapping[str, str] | None = None,
    bindings_path: Path = BINDINGS_YAML,
    dids_path: Path = DIDS_YAML,
) -> dict[str, Any]:
    """The ``GET /control/analysis/charge-air`` body, sessions in the order given.

    ``scale`` is the effective scale block (:func:`~src.vehicle.charge_air.scale_payload`),
    resolved by the caller so a saved override and a request's identity agree.
    ``over_budget`` names sessions that are reported, not read.
    """
    skipped = over_budget or {}
    results = [
        _entry(session, registry, reason=skipped[session.name])
        if session.name in skipped
        else charge_air_session(
            session,
            sensor=sensor,
            slope_kpa_per_v=float(scale["slope_kpa_per_v"]),
            offset_kpa=float(scale["offset_kpa"]),
            registry=registry,
            min_throttle=min_throttle,
            bindings_path=bindings_path,
            dids_path=dids_path,
        )
        for session in sessions
    ]
    return {"scale": dict(scale), "sessions": results}


__all__ = [
    "DEFAULT_MIN_THROTTLE",
    "INLET_TEMP_SPEC",
    "MAX_AGE_S",
    "THIN_SECONDS",
    "THROTTLE_SPEC",
    "charge_air",
    "charge_air_session",
]
