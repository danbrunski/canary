"""The dyno's shared vocabulary: refusals, motion samples, stored motion sources.

The leaf of the dyno modules. Everything here is needed by input preparation
(:mod:`src.analysis.dyno_inputs`), by every estimator and by the stored
profile, and imports none of them: a refusal, the one window of motion an
estimator reads (:class:`MotionSamples`), the channels a window is built from
(:class:`MotionSources`, a section of ``dyno.yaml``), the array validation,
and the least-squares helper the three calibration fits share.

Moved verbatim out of ``dyno.py`` (R16); :mod:`src.analysis.dyno` re-exports
every public name.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import numpy as np
import numpy.typing as npt
from pydantic import Field, model_validator

from src.strict_model import StrictModel

FloatArray = npt.NDArray[np.float64]


#: Fewest samples any fit accepts. At the 10 Hz GNSS / smoothed-derivative
#: rate H07.3 delivers, five seconds.
MIN_SAMPLES = 50


RefusalKind = Literal[
    "invalid_input",
    "not_configured",
    "inputs_missing",
    "too_few_samples",
    "accel_span_too_small",
    "not_flat",
    "grade_unresolvable",
    "grade_correlated",
    "not_stationary",
    "speed_span_too_small",
    "single_direction",
    "too_many_directions",
    # estimate_pitch_offset (M01.7): a heading weighted by distance that covered none
    "no_distance",
    "non_physical",
    "same_gear",
    "rpm_overlap_too_small",
    "alpha_difference_too_small",
    "too_few_pull_pairs",
    "not_same_day_same_rom",
    "no_spread",
    "no_floor",
    "conditions_mismatch",
    "direction_mismatch",
    "no_overlap",
    "frame_mismatch",
    "gps_quality",
    "inputs_gap",
    "speed_too_coarse",
    "speed_scale_mismatch",
    "imu_unavailable",
    "gear_change",
    "clutch_slip",
    "gear_ratio_mismatch",
    "not_wot",
    "grade_varies",
    "rpm_span_too_small",
    "too_few_bins",
    "correction_refused",
    # dyno_pulls (H07.7): a found window that is no single-gear pull
    "gear_unresolved",
    "lift_or_shift",
]


@dataclass(frozen=True)
class DynoRefusal:
    """No result, and which kind of "no" it is."""

    estimator: str
    kind: RefusalKind
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": False,
            "estimator": self.estimator,
            "kind": self.kind,
            "reason": self.reason,
        }


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def as_float_array(name: str, values: Any) -> FloatArray:
    array = np.asarray(values, dtype=np.float64)
    if array.ndim != 1:
        raise ValueError(f"{name} must be one-dimensional")
    bad = int(np.count_nonzero(~np.isfinite(array)))
    if bad:
        raise ValueError(f"{name} has {bad} non-finite values; drop them upstream (H07.3)")
    return array


@dataclass(frozen=True)
class MotionSamples:
    """One window of motion on a single time base (what H07.3 produces).

    ``speed_mps`` is absolute road speed (GPS, or broadcast speed scaled by the
    measured ECU/GPS ratio); ``accel_mps2`` its smoothed derivative;
    ``sf_lon_mps2`` the IMU's longitudinal specific force, forward positive,
    gravity kept (``imu:SF_LON``, H02.4). ``altitude_m`` (GPS) is needed only
    by the squat fit's flat gate, ``rpm`` by the two-gear inertia fit and the
    power computation.

    ``imu_reference_id`` is the frame of record ``sf_lon_mps2`` was resolved
    in (``imu_frame.json``'s ``specific_force.reference_id``;
    :func:`src.analysis.dyno_inputs.read_motion_inputs` sets it). A pitch
    offset carries the id it was measured in, and every estimator that applies
    one refuses (``frame_mismatch``) samples from another frame. ``None`` is a
    frame of its own: synthetic data, which matches only an offset that also
    says ``None``.
    """

    t_s: FloatArray
    speed_mps: FloatArray
    accel_mps2: FloatArray
    sf_lon_mps2: FloatArray
    altitude_m: FloatArray | None = None
    rpm: FloatArray | None = None
    imu_reference_id: str | None = None

    def __post_init__(self) -> None:
        columns: dict[str, FloatArray] = {
            "t_s": as_float_array("t_s", self.t_s),
            "speed_mps": as_float_array("speed_mps", self.speed_mps),
            "accel_mps2": as_float_array("accel_mps2", self.accel_mps2),
            "sf_lon_mps2": as_float_array("sf_lon_mps2", self.sf_lon_mps2),
        }
        if self.altitude_m is not None:
            columns["altitude_m"] = as_float_array("altitude_m", self.altitude_m)
        if self.rpm is not None:
            columns["rpm"] = as_float_array("rpm", self.rpm)
        lengths = {name: len(values) for name, values in columns.items()}
        if len(set(lengths.values())) != 1:
            raise ValueError(f"MotionSamples columns differ in length: {lengths}")
        if len(columns["t_s"]) > 1 and np.any(np.diff(columns["t_s"]) <= 0):
            raise ValueError("t_s must be strictly increasing (one acquisition clock)")
        for name, values in columns.items():
            object.__setattr__(self, name, values)

    def __len__(self) -> int:
        return len(self.t_s)


class SquatLike(Protocol):
    @property
    def deg_per_g(self) -> float: ...


class RoadLoadLike(Protocol):
    def force(self, speed_mps: FloatArray) -> FloatArray: ...


def lstsq(design: FloatArray, target: FloatArray) -> tuple[FloatArray, FloatArray, float]:
    """Coefficients, their standard errors, and the residual sd."""
    coef, *_ = np.linalg.lstsq(design, target, rcond=None)
    residual = target - design @ coef
    dof = max(len(target) - design.shape[1], 1)
    sigma2 = float(residual @ residual) / dof
    cov = sigma2 * np.linalg.pinv(design.T @ design)
    se = np.sqrt(np.clip(np.diag(cov), 0.0, None))
    return (
        np.asarray(coef, dtype=np.float64),
        np.asarray(se, dtype=np.float64),
        math.sqrt(sigma2),
    )


#: The absolute speed reference (H07 rules: absolute speed comes from GPS).
GPS_SPEED_CHANNEL = "gps:speed"

#: What a speed-scale residual costs a power curve (M01.10). ``P = F·v``, and
#: both ``v`` and the inertial term's ``a`` scale with the speed ratio; so does
#: the squat slope, which is fitted on ``a`` and absorbs a scale error as
#: "squat" (:data:`src.analysis.dyno_squat.SQUAT_SLOPE_MEANING`). With ``r``
#: the scaled speed's error (``scaled / GPS − 1``), power reads up to
#: ``(1 + r)²`` times the truth. The IMU's ``m·f`` term alone does not scale,
#: so that is the bound, not the exact error.
#:
#: The band ``(1 + |r|)² − 1`` bounds ``|(1 + r)² − 1|`` for either sign: for
#: ``r ≥ 0`` the two are equal; for ``r < 0`` the error is
#: ``1 − (1 − |r|)² = 2|r| − r²``, below the band's ``2|r| + r²`` by ``2r²``.
#: (``r`` is defined against the scaled speed on purpose: written as
#: ``GPS / scaled − 1`` the same band understated a −3 % ratio: 6.09 % for a
#: true 6.28 %.)
SPEED_SCALE_POWER_MEANING = (
    "speed_scale_residual is scaled / GPS speed - 1 at the fitted lag; power carries it up "
    "to squared (P = F*v, and the acceleration and the squat slope fitted on it scale too): "
    "power_band = (1 + |r|)^2 - 1, about 2x the speed error and never below |(1 + r)^2 - 1|"
)


def speed_scale_power_band(residual: float) -> float:
    """The power error a speed-scale residual implies, at most: ``(1 + |r|)² − 1``.

    ``residual`` is ``scaled / GPS − 1``. Exact for a speed that reads fast,
    conservative by ``2r²`` for one that reads slow
    (:data:`SPEED_SCALE_POWER_MEANING`).
    """
    return (1.0 + abs(residual)) ** 2 - 1.0


class SpeedSource(StrictModel):
    """A speed channel the dyno may differentiate, with its measured scale (H07.3).

    ECU and broadcast speeds read under true road speed on most vehicles (tire
    growth, a conservative speedometer) by an amount that differs between
    copies of the same quantity, so each channel carries its own ratio, as
    measured, never a platform default.
    """

    #: ``source:channel`` as the session reader names it (``decoded:`` counts
    #: are scaled through the bindings catalog first).
    channel: str = Field(min_length=1)
    #: ``channel / gps:speed`` on gated, same-instant pairs at steady speed.
    #: Absolute speed is ``channel / ratio_to_gps``.
    ratio_to_gps: float = Field(gt=0.5, lt=1.5)
    evidence: str = Field(min_length=1)


class MotionSources(StrictModel):
    """Which channels a dyno window is built from, best first (H07.3).

    Channel names are vehicle facts (a broadcast id on one vehicle is nothing
    on another), so they live here and not in code. GPS speed is the
    reference and the last resort, with ratio 1 by definition; it is never
    listed.
    """

    speed: list[SpeedSource] = Field(default_factory=list)
    rpm: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _distinct(self) -> MotionSources:
        channels = [source.channel for source in self.speed]
        if GPS_SPEED_CHANNEL in channels:
            raise ValueError(
                f"{GPS_SPEED_CHANNEL} is the reference every ratio is measured against; "
                "it is used when no listed source has data, and is not listed"
            )
        for label, names in (("speed", channels), ("rpm", self.rpm)):
            if len(set(names)) != len(names):
                raise ValueError(f"motion_sources.{label} lists a channel twice: {names}")
        return self


#: The explicit "nobody measured it" a ``dyno.yaml`` states for driven-wheel
#: slip (M01.11). Absence is not this: a profile that says nothing about slip
#: cannot report power (the workbench names it ``missing``).
SLIP_NOT_MEASURED = "not_measured"

#: What the driven-wheel slip band means for a power curve (M01.11; operator
#: decision 2026-12-10, option (c): keep hub power, state the slip as a band).
DRIVEN_WHEEL_SLIP_MEANING = (
    "power is hub power: F * v with v the driven wheels' speed, which divided by engine "
    "angular speed is the axle torque over the gear. Under drive force the driven tires "
    "slip against the road, so the power that reaches the road is less: road power ~= hub "
    "power * (1 - slip), slip being driven-wheel speed over ground speed less 1, beyond what "
    "the speed channel's steady-cruise ratio already holds. A chassis dyno's roller sees "
    "road power. The band is stated, never applied: no road-power figure is computed"
)

#: How well one gear's slip is known. ``resolved`` carries a 95 % CI;
#: ``thin`` is a median from few windows or sessions; ``not_resolved`` is a
#: median nobody should quote.
SlipResolution = Literal["resolved", "thin", "not_resolved"]


class GearSlip(StrictModel):
    """Driven-wheel slip in one gear under the band's stated condition (M01.11)."""

    gear: int = Field(ge=1)
    #: Median slip, a fraction (0.019 is +1.9 %): driven over reference speed, less 1.
    slip: float = Field(gt=-0.1, lt=0.2)
    resolution: SlipResolution
    #: 95 % CI of the median, ``[low, high]``; required when ``resolved``.
    ci95: tuple[float, float] | None = None
    #: Interquartile range of the samples, when it was measured.
    iqr: tuple[float, float] | None = None
    n_samples: int = Field(ge=1)
    n_windows: int | None = Field(default=None, ge=1)
    n_sessions: int = Field(ge=1)
    #: Median axle force of the samples, kN.
    axle_force_kn: float | None = None

    @model_validator(mode="after")
    def _ci_holds_the_median(self) -> GearSlip:
        if self.resolution == "resolved" and self.ci95 is None:
            raise ValueError(f"gear {self.gear}: a resolved slip states its 95 % CI (ci95)")
        for label, pair in (("ci95", self.ci95), ("iqr", self.iqr)):
            if pair is not None and not pair[0] <= self.slip <= pair[1]:
                raise ValueError(
                    f"gear {self.gear}: {label} {list(pair)} does not hold the median {self.slip}"
                )
        return self


class ForceSlip(StrictModel):
    """Median driven-wheel slip over one axle-force bin (the slip curve, M01.11)."""

    force_kn_min: float
    force_kn_max: float
    slip: float = Field(gt=-0.1, lt=0.2)
    n_samples: int = Field(ge=1)

    @model_validator(mode="after")
    def _ordered(self) -> ForceSlip:
        if self.force_kn_max <= self.force_kn_min:
            raise ValueError(
                f"force bin {self.force_kn_min}..{self.force_kn_max} kN is empty or reversed"
            )
        return self


class DrivenWheelSlip(StrictModel):
    """A vehicle's measured driven-wheel slip, stated as a band on power (M01.11).

    A vehicle fact, so it lives in ``dyno.yaml`` with its provenance. It
    describes one speed channel (``speed_channel``, which must be a listed
    motion source) measured against one reference; a power curve built on
    another speed source does not carry it.
    """

    #: The driven-wheel speed the band is about (a ``motion_sources.speed`` channel).
    speed_channel: str = Field(min_length=1)
    #: What the slip was measured against (an undriven-wheel or ground speed).
    reference_channel: str = Field(min_length=1)
    #: When the per-gear figures hold, e.g. full throttle and in gear.
    condition: str = Field(min_length=1)
    #: What ``by_gear`` is relative to (e.g. less the calibration ratio's own slip).
    by_gear_baseline: str = Field(min_length=1)
    by_gear: list[GearSlip] = Field(min_length=1)
    #: The slip curve against axle force; each bin's baseline is ``by_force_baseline``.
    by_force: list[ForceSlip] = Field(default_factory=list)
    by_force_baseline: str | None = None
    measured: dt.date
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> DrivenWheelSlip:
        gears = [g.gear for g in self.by_gear]
        if len(set(gears)) != len(gears):
            raise ValueError(f"driven_wheel_slip.by_gear lists a gear twice: {gears}")
        if self.speed_channel == self.reference_channel:
            raise ValueError("driven_wheel_slip: a speed cannot be its own slip reference")
        if self.by_force and not self.by_force_baseline:
            raise ValueError(
                "driven_wheel_slip.by_force needs by_force_baseline: what it is against"
            )
        for a, b in zip(self.by_force, self.by_force[1:], strict=False):
            if b.force_kn_min < a.force_kn_max:
                raise ValueError(
                    "driven_wheel_slip.by_force bins must be ascending and not overlap: "
                    f"{a.force_kn_min}..{a.force_kn_max} then {b.force_kn_min}..{b.force_kn_max}"
                )
        return self

    def for_gear(self, gear: int) -> GearSlip | None:
        return next((g for g in self.by_gear if g.gear == gear), None)


#: What ``dyno.yaml`` states for slip: a measured band or :data:`SLIP_NOT_MEASURED`.
SlipDeclaration = DrivenWheelSlip | Literal["not_measured"]
