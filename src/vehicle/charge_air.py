"""The charge-air sensor (TMAP): its profile data, its converters and the
operator's scale override (M02).

A session stores what the HAT's two sensor ports read: volts, ratio and ohms.
``charge_air_sensor.yaml`` (found by
:func:`~src.vehicle.platforms.vehicle_data_file`) says how to read them as
pressure and temperature, and **that is applied when data is read, never
stored**, so a later calibration re-scales every past recording. The dashboard
may override the pressure line; the override is a file under the daemon's
state directory (``daemon.charge_air_override``), never the tracked profile.

A scale not checked under boost must not reach a fuel or engine-model verdict,
so nothing here writes a ``sensor:MANIFOLD_PRESSURE`` channel and only the
charge-air analysis reads it (``tests/test_charge_air.py`` pins the importers).

Volts are the sensor's ratiometric output at a 5.000 V supply,
``5 x ratio``; that is what the pressure line's slope is per.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
import numpy.typing as npt
import yaml
from pydantic import AwareDatetime, Field, ValidationError, model_validator

from src.atomic_write import atomic_write_text
from src.config import CanaryConfig
from src.strict_model import StrictModel
from src.vehicle.profiles.scope import config_data_file
from src.yaml_load import load_yaml

SENSOR_FILENAME = "charge_air_sensor.yaml"

#: A ratiometric sensor reads ``volts = NOMINAL_SUPPLY_VOLTS * ratio``.
NOMINAL_SUPPLY_VOLTS = 5.0

#: A pressure sensor output outside this window is a fault (short, open wire,
#: unplugged), not a pressure. Overridable per sensor in its profile file.
DIAGNOSTIC_WINDOW_V: tuple[float, float] = (0.25, 4.8)

#: Slopes a pressure line may have, kPa per volt: wider than any automotive
#: 1 to 7 bar sensor, narrow enough to refuse a figure in psi or per ratio.
SLOPE_LIMITS_KPA_PER_V: tuple[float, float] = (20.0, 150.0)

#: ``provisional``: a guess. ``manufacturer``: the maker's curve for this exact
#: part, not checked under boost. ``calibrated``: checked against a reference
#: under boost.
Status = Literal["provisional", "manufacturer", "calibrated"]

_RATIO_SUFFIX = "_RATIO"
_VOLTAGE_SUFFIX = "_VOLTAGE"


class ChargeAirScaleError(ValueError):
    """An override the store refuses, with the reason as its message."""


class ChargeAirOverrideError(ValueError):
    """A stored override file that cannot be read. ``DELETE`` removes it."""


# ---------------------------------------------------------------------------
# Profile data


class CalibrationPoint(StrictModel):
    at: AwareDatetime
    ratio: float = Field(gt=0.0, lt=1.0)
    kpa: float = Field(gt=0.0, allow_inf_nan=False)
    reference: str = Field(min_length=1)


class PressureScale(StrictModel):
    ratio_channel: str = Field(min_length=1)
    slope_kpa_per_v: float = Field(ge=SLOPE_LIMITS_KPA_PER_V[0], le=SLOPE_LIMITS_KPA_PER_V[1])
    offset_kpa: float = Field(allow_inf_nan=False)
    status: Status
    #: How well the slope is known, ``(low, high)``; absent when not stated.
    slope_range_kpa_per_v: tuple[float, float] | None = None
    evidence: str = Field(min_length=1)
    calibration_points: list[CalibrationPoint] = Field(default_factory=list)

    @model_validator(mode="after")
    def _range(self) -> PressureScale:
        span = self.slope_range_kpa_per_v
        if span is not None and not span[0] <= self.slope_kpa_per_v <= span[1]:
            raise ValueError(f"slope {self.slope_kpa_per_v} is outside its own range {span}")
        return self

    @property
    def voltage_channel(self) -> str | None:
        """The port's terminal voltage, stored beside its ratio."""
        if not self.ratio_channel.endswith(_RATIO_SUFFIX):
            return None
        return self.ratio_channel.removesuffix(_RATIO_SUFFIX) + _VOLTAGE_SUFFIX


class TemperatureScale(StrictModel):
    resistance_channel: str = Field(min_length=1)
    status: Status
    #: ``(ohm, degC)``, coldest first.
    table_ohm_degc: list[tuple[float, float]] = Field(min_length=2)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _monotonic(self) -> TemperatureScale:
        ohms = [row[0] for row in self.table_ohm_degc]
        temps = [row[1] for row in self.table_ohm_degc]
        if any(value <= 0 for value in ohms):
            raise ValueError("table_ohm_degc: resistances must be positive")
        if any(b >= a for a, b in zip(ohms, ohms[1:], strict=False)) or any(
            b <= a for a, b in zip(temps, temps[1:], strict=False)
        ):
            raise ValueError(
                "table_ohm_degc: an NTC's resistance falls as temperature rises; list the "
                "rows coldest first, strictly monotonic"
            )
        return self


class ChargeAirSensor(StrictModel):
    """``charge_air_sensor.yaml``."""

    schema_version: Literal[1]
    device: str = Field(min_length=1)
    #: Readings before this instant are refused (the port was miswired).
    valid_from: AwareDatetime
    valid_from_evidence: str = Field(min_length=1)
    pressure: PressureScale
    temperature: TemperatureScale
    diagnostic_window_v: tuple[float, float] = DIAGNOSTIC_WINDOW_V


def load_charge_air_sensor(config: CanaryConfig) -> ChargeAirSensor:
    """The scoped vehicle's sensor file.

    ``FileNotFoundError`` naming where it looked when the profile (or its
    platform) has none; ``ValueError`` naming the file when it is invalid.
    """
    found = config_data_file(config, SENSOR_FILENAME)
    try:
        return ChargeAirSensor.model_validate(load_yaml(found.path.read_text()))
    except (yaml.YAMLError, ValidationError) as exc:
        raise ValueError(f"{found} is invalid: {exc}") from exc


# ---------------------------------------------------------------------------
# Converters


def absolute_kpa_array(
    volts: npt.ArrayLike,
    *,
    slope_kpa_per_v: float,
    offset_kpa: float,
    window_v: tuple[float, float] = DIAGNOSTIC_WINDOW_V,
) -> npt.NDArray[np.float64]:
    """Absolute kPa per sample; NaN outside the diagnostic window."""
    values = np.asarray(volts, dtype=float)
    inside = (values >= window_v[0]) & (values <= window_v[1])
    return np.asarray(np.where(inside, slope_kpa_per_v * values + offset_kpa, np.nan))


def absolute_kpa(
    volts: float,
    *,
    slope_kpa_per_v: float,
    offset_kpa: float,
    window_v: tuple[float, float] = DIAGNOSTIC_WINDOW_V,
) -> float | None:
    value = float(
        absolute_kpa_array(
            volts, slope_kpa_per_v=slope_kpa_per_v, offset_kpa=offset_kpa, window_v=window_v
        )
    )
    return None if math.isnan(value) else value


def absolute_kpa_from_ratio(
    ratio: float,
    *,
    slope_kpa_per_v: float,
    offset_kpa: float,
    window_v: tuple[float, float] = DIAGNOSTIC_WINDOW_V,
) -> float | None:
    return absolute_kpa(
        NOMINAL_SUPPLY_VOLTS * ratio,
        slope_kpa_per_v=slope_kpa_per_v,
        offset_kpa=offset_kpa,
        window_v=window_v,
    )


def charge_temp_c_array(
    ohms: npt.ArrayLike, table_ohm_degc: Sequence[tuple[float, float]]
) -> npt.NDArray[np.float64]:
    """degC, linear in ln(ohm) between table rows; NaN outside the table."""
    values = np.asarray(ohms, dtype=float)
    # np.interp needs ascending x; the table is coldest (highest ohm) first.
    rows = list(reversed(table_ohm_degc))
    low, high = rows[0][0], rows[-1][0]
    inside = (values >= low) & (values <= high)
    with np.errstate(invalid="ignore", divide="ignore"):
        temps = np.interp(np.log(values), np.log([r[0] for r in rows]), [r[1] for r in rows])
    return np.asarray(np.where(inside, temps, np.nan))


def charge_temp_c(ohms: float, table_ohm_degc: Sequence[tuple[float, float]]) -> float | None:
    value = float(charge_temp_c_array(ohms, table_ohm_degc))
    return None if math.isnan(value) else value


# ---------------------------------------------------------------------------
# The operator's override


class MeasuredPoint(StrictModel):
    """One sensor voltage and the absolute pressure measured at it."""

    volts: float
    kpa: float


class ScaleOverride(StrictModel):
    """The stored override file."""

    schema_version: Literal[1] = 1
    slope_kpa_per_v: float = Field(ge=SLOPE_LIMITS_KPA_PER_V[0], le=SLOPE_LIMITS_KPA_PER_V[1])
    offset_kpa: float = Field(allow_inf_nan=False)
    status: Status
    note: str | None = None
    updated_at: AwareDatetime
    #: The measured points the line was fitted to; empty for a typed line.
    points: list[MeasuredPoint] = Field(default_factory=list)


def fit_line(
    points: Sequence[MeasuredPoint], window_v: tuple[float, float] = DIAGNOSTIC_WINDOW_V
) -> tuple[float, float]:
    """Least-squares ``(slope, offset)`` through two or more measured points."""
    if len(points) < 2:
        raise ChargeAirScaleError("give two or more points, at different volts")
    volts = np.array([p.volts for p in points], dtype=float)
    kpa = np.array([p.kpa for p in points], dtype=float)
    if not (np.isfinite(volts).all() and np.isfinite(kpa).all()):
        raise ChargeAirScaleError("every point's volts and kpa must be a finite number")
    if (kpa <= 0).any():
        raise ChargeAirScaleError("kpa is absolute pressure, so it is above zero")
    if (volts < window_v[0]).any() or (volts > window_v[1]).any():
        raise ChargeAirScaleError(
            f"a point is outside the sensor's {window_v[0]}-{window_v[1]} V window: "
            "that is a fault reading, not a pressure"
        )
    if np.ptp(volts) < 1e-6:
        raise ChargeAirScaleError("the points share one voltage, so they fix no slope")
    slope, offset = np.polyfit(volts, kpa, 1)
    return float(slope), float(offset)


def build_override(
    sensor: ChargeAirSensor,
    *,
    status: Status,
    updated_at: datetime,
    slope_kpa_per_v: float | None = None,
    offset_kpa: float | None = None,
    points: Sequence[MeasuredPoint] | None = None,
    note: str | None = None,
) -> ScaleOverride:
    """The override a request describes: a typed line, or measured points."""
    typed = slope_kpa_per_v is not None or offset_kpa is not None
    if typed == (points is not None):
        raise ChargeAirScaleError(
            "give either slope_kpa_per_v and offset_kpa, or points, not both or neither"
        )
    fitted: list[MeasuredPoint] = []
    if points is not None:
        fitted = list(points)
        slope, offset = fit_line(fitted, sensor.diagnostic_window_v)
    else:
        if slope_kpa_per_v is None or offset_kpa is None:
            raise ChargeAirScaleError("give both slope_kpa_per_v and offset_kpa")
        slope, offset = slope_kpa_per_v, offset_kpa
    if not (math.isfinite(slope) and math.isfinite(offset)):
        raise ChargeAirScaleError("slope and offset must be finite numbers")
    low, high = SLOPE_LIMITS_KPA_PER_V
    if not low <= slope <= high:
        fit = " fitted to the points" if points is not None else ""
        raise ChargeAirScaleError(f"slope {slope:.4g} kPa/V{fit} is outside {low:g}-{high:g} kPa/V")
    return ScaleOverride(
        slope_kpa_per_v=slope,
        offset_kpa=offset,
        status=status,
        note=(note or "").strip() or None,
        updated_at=updated_at,
        points=fitted,
    )


def load_override(path: Path) -> ScaleOverride | None:
    """``None`` when none is stored. An unreadable file is refused, never
    skipped: the profile's scale would be served as if nothing were set."""
    if not path.exists():
        return None
    try:
        return ScaleOverride.model_validate(load_yaml(path.read_text()))
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise ChargeAirOverrideError(
            f"the stored charge-air scale override {path} cannot be read: {exc}"
        ) from exc


def save_override(path: Path, override: ScaleOverride) -> None:
    payload = override.model_dump(mode="json")
    atomic_write_text(path, yaml.safe_dump(payload, sort_keys=False), mkdir=True)


def delete_override(path: Path) -> bool:
    """Back to the profile's scale; whether there was an override to remove."""
    existed = path.exists()
    path.unlink(missing_ok=True)
    return existed


def scale_payload(sensor: ChargeAirSensor, override: ScaleOverride | None) -> dict[str, Any]:
    """The ``GET /control/charge-air/scale`` body: what applies now, and the
    profile's own line beside it.

    ``temperature_status`` is the NTC table's, which an override of the pressure
    line does not change."""
    profile = sensor.pressure
    profile_scale = {
        "slope_kpa_per_v": profile.slope_kpa_per_v,
        "offset_kpa": profile.offset_kpa,
        "status": profile.status,
    }
    span = profile.slope_range_kpa_per_v
    if override is None:
        scale: dict[str, Any] = {
            **profile_scale,
            "temperature_status": sensor.temperature.status,
            "slope_range_kpa_per_v": None if span is None else list(span),
            "source": "profile",
            "device": sensor.device,
            "evidence": profile.evidence,
            "updated_at": None,
            "note": None,
            "calibration_points": [
                point.model_dump(mode="json") for point in profile.calibration_points
            ],
        }
        return {"scale": scale, "profile_scale": profile_scale}
    # The profile's range says how well the slope is known. It still applies to
    # a provisional override whose slope lies inside it (an offset tweak learns
    # nothing about the slope), and to nothing else.
    keeps_range = (
        override.status == "provisional"
        and span is not None
        and span[0] <= override.slope_kpa_per_v <= span[1]
    )
    updated = override.updated_at.isoformat()
    scale = {
        "slope_kpa_per_v": override.slope_kpa_per_v,
        "offset_kpa": override.offset_kpa,
        "status": override.status,
        "temperature_status": sensor.temperature.status,
        "slope_range_kpa_per_v": list(span) if keeps_range and span is not None else None,
        "source": "override",
        "device": sensor.device,
        "evidence": (
            f"Saved override: least-squares line through {len(override.points)} measured points."
            if override.points
            else "Saved override: slope and offset as entered."
        ),
        "updated_at": updated,
        "note": override.note,
        "calibration_points": [
            {
                "at": updated,
                "ratio": point.volts / NOMINAL_SUPPLY_VOLTS,
                "kpa": point.kpa,
                "reference": "measured point (override)",
            }
            for point in override.points
        ],
    }
    return {"scale": scale, "profile_scale": profile_scale}


def current_scale(config: CanaryConfig) -> dict[str, Any]:
    """:func:`scale_payload` for the scoped vehicle, override applied."""
    sensor = load_charge_air_sensor(config)
    return scale_payload(sensor, load_override(config.daemon.charge_air_override))


__all__ = [
    "DIAGNOSTIC_WINDOW_V",
    "NOMINAL_SUPPLY_VOLTS",
    "SENSOR_FILENAME",
    "SLOPE_LIMITS_KPA_PER_V",
    "CalibrationPoint",
    "ChargeAirOverrideError",
    "ChargeAirScaleError",
    "ChargeAirSensor",
    "MeasuredPoint",
    "PressureScale",
    "ScaleOverride",
    "Status",
    "TemperatureScale",
    "absolute_kpa",
    "absolute_kpa_array",
    "absolute_kpa_from_ratio",
    "build_override",
    "charge_temp_c",
    "charge_temp_c_array",
    "current_scale",
    "delete_override",
    "fit_line",
    "load_charge_air_sensor",
    "load_override",
    "save_override",
    "scale_payload",
]
