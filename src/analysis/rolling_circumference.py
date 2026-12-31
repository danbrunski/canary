"""The driven tires' rolling circumference, measured from one drive (tire wear).

Engine speed and GPS ground speed on steady cruise fix the distance the driven
tires roll per revolution, given the gearbox and final-drive ratios:

    C = v / (rpm / (gear · final_drive))

Same-instant pairs only (:func:`~src.analysis.compare.align_pairs`), so no
average stands in for a measurement (AGENTS.md). GPS speed is received late, by
an amount that belongs to the receiver: the vehicle's profile declares it with
the dates the receiver was fitted (:mod:`src.vehicle.gnss_receivers`), and it
is taken off the GPS clock first. The drive's own fit (:func:`fit_gps_delay`)
is reported beside it and not acted on. A drive with no declared receiver uses
its own fit, but only when its two halves agree on it or either's delay gives
the same circumference; otherwise it is refused by name. A pair counts when the
five GPS samples centred on it (at most :data:`STEADY_SPAN_S` apart) hold speed
and rpm/speed within :data:`STEADY_TOLERANCE`, above :data:`MIN_SPEED_KPH`, and
its rpm/speed lies within :data:`GEAR_TOLERANCE` of one gear: a clutch-in coast
or a shift never qualifies. The drive's value is the median of those pairs.

Measured on the Xterra (H07.11, D03.35, M01.11): one drive's median has a
standard error of 0.03-0.14 % (80 % of drives), but drives differ by more:
0.139 % (σ) over 46 drives, 0.204 % before the GPS delay was taken off. One
millimetre of tread is 2π mm of circumference, 0.25 % on a 2.56 m tire, so one
drive resolves wear to about ±0.5 mm, and the trend is read from many. Absolute
tread depth needs a gauge reading as the baseline (:mod:`src.control.tires`);
this module measures circumference only.

**Tractive force is not controlled**, and the result says so. Within a drive the
circumference does fall with drive force (the tires slip), by 0.1-0.3 % per kN.
Keeping only low-force or level pairs did not narrow the drive-to-drive scatter
and cost 40-80 % of the pairs. A fixed -0.14 %/kN correction took
0.139 % to 0.128 %, too little to establish over 48 drives, and it would rest
on a torque model never checked against GPS on the supercharged engine
(M01.11, 2026-12-31; the numbers are in that checklist).

Each drive's result is its own sidecar, ``rolling_circumference.json``: the
digest writes it, trip end measures it alone when the digest is refused, and
``scripts/backfill_rolling_circumference.py`` covers stored sessions.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import numpy.typing as npt
import pandas as pd

from src.analysis.channels import read_channels, shared_session_read
from src.analysis.compare import AlignedPairs, ComparisonRefusedError, align_pairs
from src.signals.pairing import PairingPolicy, to_seconds
from src.storage.session_products import ROLLING_CIRCUMFERENCE_FILENAME
from src.storage.sessions import session_started_at
from src.storage.sidecar import write_json_sidecar
from src.vehicle.gnss_receivers import (
    GNSS_RECEIVERS_FILENAME,
    GnssReceiver,
    load_gnss_receivers,
)

if TYPE_CHECKING:
    from src.config import CanaryConfig

FloatArray = npt.NDArray[np.float64]
#: ``receiver``: declared for the receiver fitted then. ``drive_fit``: no
#: receiver is declared, and the drive's halves agree. ``immaterial``: they do
#: not, but the circumference is the same at any of their delays.
DelayBasis = Literal["receiver", "drive_fit", "immaterial"]

log = logging.getLogger(__name__)

GPS_SPEED_CHANNEL = "gps:speed"
#: Same-instant tolerance between an rpm sample and a GPS speed fix, once the
#: fix's delay is taken off.
PAIRING = PairingPolicy.within("60ms")
#: Steady cruise: speed and rpm/speed each within 1 % across five GPS fixes.
STEADY_TOLERANCE = 0.01
STEADY_SPAN_S = 6.0
#: Below this, GPS speed's own resolution is a larger share of the reading.
MIN_SPEED_KPH = 40.0
#: An rpm/speed further than this from every gear is a slip, a coast or a shift.
GEAR_TOLERANCE = 0.05
#: Fewer steady pairs than this and the drive gives no value, by name.
MIN_PAIRS = 50
#: Gear-choice prior when the profile has no circumference: a typical road
#: tire. Only picks the gear, never enters the measurement.
DEFAULT_PRIOR_M = 2.6

#: The GPS delays tried, seconds: past both ends of what any receiver here
#: showed, so a best fit at either end means the drive did not settle it.
GPS_DELAY_RANGE_S = (-1.0, 4.0)
GPS_DELAY_STEP_S = 0.05
#: A drive and its two halves whose fitted delays all lie within this agree.
DELAY_AGREEMENT_S = 0.3
#: A drive whose halves agree, further than this from its receiver's declared
#: delay, says the declaration is wrong: the stored drives are within 0.55 s.
DELAY_CONTRADICTS_S = 1.0
#: Halves that disagree do not matter when the circumference at each of their
#: delays is within this, %: a drive's own standard error is 0.03-0.14 %. Not a
#: bound on the error, since every fit can be wrong together: a cruise whose
#: speed drifts steadily was accepted up to 0.14 % off (simulated, M01.11).
DELAY_IMMATERIAL_PCT = 0.05
#: An rpm hole longer than this has no rpm to give a fix inside it. Mode 01 rpm
#: arrives about once a second.
MAX_RPM_GAP_S = 2.5
#: Engine speed changing faster than this (d ln rpm / dt, 1/s, over
#: :data:`RPM_RATE_STEP_S`) is a shift or the clutch, not the vehicle: 2 m/s² at
#: :data:`MIN_SPEED_KPH` is 0.18, and one gear step (22 % or more) inside a
#: second is above it.
MAX_IN_GEAR_RATE = 0.2
RPM_RATE_STEP_S = 0.5

#: Bumped when the method changes, so values from different methods are never
#: trended together (:mod:`src.control.tires` reads only this version; the
#: backfill script measures an older sidecar again). 2 (2026-12-31, M01.11): the
#: GPS delay is taken off; 1 paired each fix with the rpm at its receipt.
METHOD_VERSION = 2


@dataclass(frozen=True)
class RollingCircumference:
    """One drive's measurement, or why there is none."""

    available: bool
    method_version: int
    rpm_channel: str
    #: Median of the steady pairs' circumference, metres.
    median_m: float | None = None
    n_pairs: int = 0
    #: Standard error of the median, % of it (1.2533 σ / √n).
    se_pct: float | None = None
    #: Steady pairs per gear, ``{"5": 812, ...}``.
    gears: dict[str, int] | None = None
    speed_kph: tuple[float, float] | None = None
    #: How late GPS speed was, taken off before pairing.
    gps_delay_s: float | None = None
    #: Where the delay came from (:data:`DelayBasis`).
    gps_delay_basis: DelayBasis | None = None
    #: The declared receiver of this drive's date, if the profile has one.
    gps_receiver: str | None = None
    #: The drive's own fit (:meth:`GpsDelayFit.to_dict`).
    gps_delay_fit: dict[str, Any] | None = None
    #: Machine-readable kind when not available.
    reason: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "method_version": self.method_version,
            "rpm_channel": self.rpm_channel,
            "median_m": self.median_m,
            "n_pairs": self.n_pairs,
            "se_pct": self.se_pct,
            "gears": self.gears,
            "speed_kph": list(self.speed_kph) if self.speed_kph is not None else None,
            "gps_delay_s": self.gps_delay_s,
            "gps_delay_basis": self.gps_delay_basis,
            "gps_receiver": self.gps_receiver,
            "gps_delay_fit": self.gps_delay_fit,
            # Said on every result: drives differ by the force they cruised at.
            "tractive_force_controlled": False,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class GpsDelayFit:
    """How late one drive's own data say its GPS speed is (:func:`fit_gps_delay`)."""

    #: Best delay over the whole drive; ``None`` with no usable fix, or when the
    #: best is at an end of :data:`GPS_DELAY_RANGE_S`.
    delay_s: float | None
    #: The first and second half of the usable fixes, each fitted alone. These
    #: may sit at an end of the range. ``None`` with fewer than two usable fixes.
    halves_s: tuple[float, float] | None
    #: Fixes above :data:`MIN_SPEED_KPH`, and those of them the fit could use.
    fast_fixes: int
    usable_fixes: int
    #: ``False`` when some part scored every delay alike (its rpm never moved):
    #: its 0 is then a default, not a fit.
    tells_delays_apart: bool = True

    @property
    def enough_fixes(self) -> bool:
        return self.usable_fixes >= 2 * MIN_PAIRS

    @property
    def halves_agree(self) -> bool:
        """The drive and each independent half of it put the delay in one place."""
        if not self.enough_fixes or not self.tells_delays_apart:
            return False
        if self.delay_s is None or self.halves_s is None:
            return False
        if any(half in GPS_DELAY_RANGE_S for half in self.halves_s):
            return False
        fits = (self.delay_s, *self.halves_s)
        return max(fits) - min(fits) <= DELAY_AGREEMENT_S + 1e-9

    @property
    def _halves_place(self) -> float | None:
        """Where both halves put the delay, an end of the search included (it is
        then at least that far out); ``None`` when they do not agree."""
        if self.halves_s is None or not (self.enough_fixes and self.tells_delays_apart):
            return None
        first, second = self.halves_s
        return (first + second) / 2 if abs(first - second) <= DELAY_AGREEMENT_S + 1e-9 else None

    def to_dict(self, declared_s: float | None) -> dict[str, Any]:
        """The fit as a check on a declared delay: reported, never acted on."""
        fitted = self.delay_s if self.delay_s is not None else self._halves_place
        off = None if declared_s is None or fitted is None else round(fitted - declared_s, 3)
        return {
            "delay_s": self.delay_s,
            "halves_s": list(self.halves_s) if self.halves_s is not None else None,
            "halves_agree": self.halves_agree,
            "tells_delays_apart": self.tells_delays_apart,
            "minus_declared_s": off,
            "contradicts_declared": (
                off is not None
                and self._halves_place is not None
                and abs(off) > DELAY_CONTRADICTS_S
            ),
            "usable_fixes": self.usable_fixes,
        }


def _delay_score(error: FloatArray) -> float:
    """Mean square spread of ``error`` about its in-gear median, each fix capped
    at :data:`GEAR_TOLERANCE`."""
    in_gear = np.abs(error) < GEAR_TOLERANCE
    centre = float(np.median(error[in_gear])) if in_gear.any() else 0.0
    squared = np.where(in_gear, (error - centre) ** 2, GEAR_TOLERANCE**2)
    return float(np.mean(np.minimum(squared, GEAR_TOLERANCE**2)))


def fit_gps_delay(
    rpm_t: FloatArray,
    rpm: FloatArray,
    gps_t: FloatArray,
    gps_kph: FloatArray,
    *,
    overall_ratios: FloatArray,
    prior_m: float,
) -> GpsDelayFit:
    """How late GPS speed is on this drive, over all of it and each half alone.

    At the right delay, engine speed through the gear predicts every fix, on
    ramps as on cruise: the spread of ``ln(v / v_rpm)`` about its own median
    is smallest. The same fixes are scored at every delay, each at its nearest
    gear: those above :data:`MIN_SPEED_KPH` with no shift, clutch or rpm hole
    anywhere in the search around them (beside a shift, a wrong delay reads the
    cruise before it and fits better). One outside :data:`GEAR_TOLERANCE` scores
    the tolerance whatever its size. A drive whose rpm never changes scores
    all delays alike and gives 0; one that barely changes gives whatever its
    noise prefers. So one best fit is not evidence of a delay: ask
    :attr:`GpsDelayFit.halves_agree`.

    Tire slip makes the driven wheels lead on ramps, so this reads about 0.1 s
    long (M01.11), which moves a drive by 0.02 % (median).
    """
    low, high = GPS_DELAY_RANGE_S
    fast = gps_kph > MIN_SPEED_KPH
    t, v = gps_t[fast], gps_kph[fast]
    n_fast = len(t)
    if len(rpm_t) < 2 or not n_fast:
        return GpsDelayFit(None, None, n_fast, 0)
    # Every delay must read the fix's rpm from one unbroken stretch in gear.
    grid = np.arange(rpm_t[0], rpm_t[-1] + RPM_RATE_STEP_S, RPM_RATE_STEP_S)
    log_rpm = np.log(np.maximum(np.interp(grid, rpm_t, rpm), 1.0))
    after = np.minimum(np.searchsorted(rpm_t, grid[1:], side="left"), len(rpm_t) - 1)
    hole = rpm_t[after] - rpm_t[np.maximum(after - 1, 0)] > MAX_RPM_GAP_S
    broken = hole | (np.abs(np.diff(log_rpm)) > MAX_IN_GEAR_RATE * RPM_RATE_STEP_S)
    breaks = np.concatenate(([0], np.cumsum(broken)))
    first = np.floor((t - high - grid[0]) / RPM_RATE_STEP_S).astype(int)
    last = np.ceil((t - low - grid[0]) / RPM_RATE_STEP_S).astype(int)
    inside = (first >= 0) & (last < len(grid))
    inside[inside] = breaks[first[inside]] == breaks[last[inside]]
    t, v = t[inside], v[inside]
    if len(t) < 2:
        return GpsDelayFit(None, None, n_fast, len(t))
    count = round((high - low) / GPS_DELAY_STEP_S) + 1
    # Nearest zero first, so equal scores give the smallest delay.
    delays = sorted((round(low + i * GPS_DELAY_STEP_S, 6) for i in range(count)), key=abs)
    metres_per_minute = v * 1000.0 / 60.0
    middle = len(t) // 2
    parts = (slice(None), slice(None, middle), slice(middle, None))
    best, best_score, worst_score = [0.0] * 3, [np.inf] * 3, [0.0] * 3
    for delay in delays:
        turned = np.maximum(np.interp(t - delay, rpm_t, rpm), 1.0)
        errors = np.log(metres_per_minute[:, None] * overall_ratios / turned[:, None] / prior_m)
        error = errors[np.arange(len(t)), np.argmin(np.abs(errors), axis=1)]
        for i, part in enumerate(parts):
            score = _delay_score(error[part])
            worst_score[i] = max(worst_score[i], score)
            if score < best_score[i] - 1e-12:
                best[i], best_score[i] = delay, score
    whole = None if best[0] in GPS_DELAY_RANGE_S else best[0]
    apart = all(
        worst > lowest + 1e-12 for worst, lowest in zip(worst_score, best_score, strict=True)
    )
    return GpsDelayFit(whole, (best[1], best[2]), n_fast, len(t), tells_delays_apart=apart)


@dataclass(frozen=True)
class _Steady:
    """The steady-cruise pairs of one pairing."""

    circumference_m: FloatArray
    gear: npt.NDArray[np.int_]
    speed_kph: FloatArray

    @property
    def median_m(self) -> float:
        return float(np.median(self.circumference_m))


def measure_rolling_circumference(
    session_dir: Path,
    *,
    rpm_channels: list[str],
    gearbox_ratios: tuple[float, ...],
    final_drive: float,
    prior_m: float | None = None,
    receiver: GnssReceiver | None = None,
) -> RollingCircumference:
    """The driven tires' rolling circumference over ``session_dir``'s steady cruise.

    ``rpm_channels`` are tried in order (the vehicle's ``dyno.yaml``
    ``motion_sources.rpm``, best first); the first that pairs with GPS speed
    is used. ``prior_m`` (the profile's circumference, else
    :data:`DEFAULT_PRIOR_M`) only chooses each pair's gear: wear moves the
    circumference by well under :data:`GEAR_TOLERANCE`, so the prior's own
    error does not reach the result. A tire of a different size from the prior
    by more than that matches no gear and is refused by name.

    ``receiver`` is the one the profile declares for this drive's date. Its
    delay is used whatever the drive's own fit says; the fit is reported beside
    it. With none declared the drive must settle its own delay
    (:data:`DelayBasis`) or it is refused.

    Never raises for missing data: an absent GPS, no steady cruise, an
    unsettled GPS delay or too few pairs is returned with its ``reason``.
    """
    prior_m = DEFAULT_PRIOR_M if prior_m is None else prior_m

    def refused(channel: str, reason: str, detail: str) -> RollingCircumference:
        return RollingCircumference(
            available=False,
            method_version=METHOD_VERSION,
            rpm_channel=channel,
            gps_delay_s=receiver.speed_delay.seconds if receiver else None,
            gps_delay_basis="receiver" if receiver else None,
            gps_receiver=receiver.id if receiver else None,
            gps_delay_fit=fit.to_dict(declared_s) if fit is not None else None,
            reason=reason,
            detail=detail,
        )

    fit: GpsDelayFit | None = None
    declared_s = receiver.speed_delay.seconds if receiver is not None else None
    used = rpm_channels[0] if rpm_channels else ""
    if not gearbox_ratios or not final_drive:
        return refused(used, "not_configured", "the profile has no gearbox or final drive")
    overall = np.asarray(gearbox_ratios, dtype=float) * final_drive
    aligned: list[AlignedPairs] = []
    delays: tuple[float, ...] = ()
    for channel in rpm_channels:
        try:
            # One read of the session for the delay and the pairs.
            with shared_session_read(session_dir, [channel, GPS_SPEED_CHANNEL]):
                fit = _drive_fit(session_dir, channel, overall, prior_m)
                delays = _delays_to_pair_at(fit, declared_s)
                aligned = [
                    align_pairs(
                        session_dir, channel, GPS_SPEED_CHANNEL, policy=PAIRING, b_delay_s=delay
                    )
                    for delay in delays
                ]
        except (ComparisonRefusedError, FileNotFoundError, ValueError):
            aligned = []
            continue
        if len(aligned[0].pairs):
            used = channel
            break
    if fit is None or not aligned or aligned[0].empty:
        fit = None
        return refused(used, "inputs_missing", f"no {GPS_SPEED_CHANNEL} pairs with {rpm_channels}")
    steady = [_steady_pairs(one.pairs, overall, prior_m) for one in aligned]
    n_pairs = len(steady[0].circumference_m)
    if (
        receiver is None
        and not fit.enough_fixes
        and (fit.fast_fixes >= 2 * MIN_PAIRS or n_pairs >= MIN_PAIRS)
    ):
        return refused(
            used,
            "gps_delay_too_few_fixes",
            f"no GPS receiver is declared for this drive, and {fit.usable_fixes} of its "
            f"{fit.fast_fixes} fixes above {MIN_SPEED_KPH:.0f} km/h have {used} unbroken and in "
            f"gear around them to fit the GPS delay (need {2 * MIN_PAIRS})",
        )
    if n_pairs < MIN_PAIRS:
        return refused(
            used,
            "too_few_steady_pairs",
            f"{n_pairs} steady-cruise pairs above {MIN_SPEED_KPH:.0f} km/h "
            f"within {GEAR_TOLERANCE:.0%} of a gear at {prior_m:.3f} m (need {MIN_PAIRS})",
        )
    basis: DelayBasis = "receiver" if receiver is not None else "drive_fit"
    if receiver is None and not fit.halves_agree:
        if not _same_circumference(fit, steady):
            return refused(
                used,
                "gps_delay_unresolved",
                f"no GPS receiver is declared for this drive, and its own delay fit is "
                f"{fit.delay_s} s over the drive and {fit.halves_s} s over its halves "
                f"(searched {GPS_DELAY_RANGE_S[0]:g}..{GPS_DELAY_RANGE_S[1]:g} s), which "
                "give different circumferences",
            )
        basis = "immaterial"
    values = steady[0].circumference_m
    median = steady[0].median_m
    se = 1.2533 * float(values.std(ddof=1)) / np.sqrt(len(values))
    gears, counts = np.unique(steady[0].gear, return_counts=True)
    speed = steady[0].speed_kph
    return RollingCircumference(
        available=True,
        method_version=METHOD_VERSION,
        rpm_channel=used,
        median_m=round(median, 5),
        n_pairs=len(values),
        se_pct=round(float(se / median * 100.0), 4),
        gears={str(gear): int(count) for gear, count in zip(gears, counts, strict=True)},
        speed_kph=(round(float(speed.min()), 1), round(float(speed.max()), 1)),
        gps_delay_s=delays[0],
        gps_delay_basis=basis,
        gps_receiver=receiver.id if receiver is not None else None,
        gps_delay_fit=fit.to_dict(declared_s),
    )


def _delays_to_pair_at(fit: GpsDelayFit, declared_s: float | None) -> tuple[float, ...]:
    """The delays the drive is paired at; the first is the one a result reports.

    An unsettled drive is paired at each half's delay too, to see whether the
    choice matters."""
    if declared_s is not None:
        return (declared_s,)
    if fit.delay_s is None or fit.halves_s is None:
        return (0.0,)
    return (fit.delay_s,) if fit.halves_agree else (fit.delay_s, *fit.halves_s)


def _same_circumference(fit: GpsDelayFit, steady: list[_Steady]) -> bool:
    """Is the circumference the same at the drive's delay and at each half's?"""
    if fit.delay_s is None or any(len(s.circumference_m) < MIN_PAIRS for s in steady):
        return False
    medians = [s.median_m for s in steady]
    return (max(medians) / min(medians) - 1.0) * 100.0 <= DELAY_IMMATERIAL_PCT


def _steady_pairs(pairs: pd.DataFrame, overall: FloatArray, prior_m: float) -> _Steady:
    """The pairs in steady cruise and in gear, with the circumference each implies."""
    ordered = pairs.sort_values("timestamp_b").reset_index(drop=True)
    speed = ordered["b"].to_numpy(dtype=float)
    rpm = ordered["a"].to_numpy(dtype=float)
    seconds = (
        pd.to_datetime(ordered["timestamp_b"], utc=True) - pd.Timestamp(0, tz="UTC")
    ) / pd.Timedelta(seconds=1)
    t = seconds.to_numpy(dtype=float)
    kept: list[tuple[float, int, float]] = []
    for i in range(2, len(ordered) - 2):
        window = slice(i - 2, i + 3)
        if t[i + 2] - t[i - 2] > STEADY_SPAN_S or speed[i] <= MIN_SPEED_KPH:
            continue
        v, r = speed[window], rpm[window]
        if not np.all(v > 0):
            continue
        ratio = r / v
        if v.max() - v.min() > STEADY_TOLERANCE * v.mean():
            continue
        if ratio.max() - ratio.min() > STEADY_TOLERANCE * ratio.mean():
            continue
        # Each gear implies a circumference; the gear is the one nearest the
        # prior. Adjacent gears are 28 %+ apart, so within GEAR_TOLERANCE at
        # most one qualifies; a slip, coast or shift matches none.
        implied = speed[i] * 1000.0 / 60.0 / (rpm[i] / overall)
        errors = np.abs(implied / prior_m - 1.0)
        gear = int(np.argmin(errors))
        if errors[gear] <= GEAR_TOLERANCE:
            kept.append((float(implied[gear]), gear + 1, float(speed[i])))
    return _Steady(
        circumference_m=np.array([k[0] for k in kept], dtype=np.float64),
        gear=np.array([k[1] for k in kept], dtype=np.int_),
        speed_kph=np.array([k[2] for k in kept], dtype=np.float64),
    )


def _drive_fit(
    session_dir: Path, rpm_channel: str, overall_ratios: FloatArray, prior_m: float
) -> GpsDelayFit:
    """:func:`fit_gps_delay` over the whole drive's stored rpm and GPS speed."""
    long = read_channels(session_dir, [rpm_channel, GPS_SPEED_CHANNEL], acquired_time=True)
    series: list[FloatArray] = []
    for spec in (rpm_channel, GPS_SPEED_CHANNEL):
        side = long[long["spec"] == spec]
        times = to_seconds(side["timestamp"])
        order = np.argsort(times, kind="stable")
        series += [times[order], side["value"].to_numpy(dtype=np.float64)[order]]
    return fit_gps_delay(*series, overall_ratios=overall_ratios, prior_m=prior_m)


def declared_receiver(session_dir: Path, config: CanaryConfig) -> GnssReceiver | None:
    """The GPS receiver the vehicle's profile declares for this drive's date."""
    from src.vehicle.profiles import profile_dir

    started = session_started_at(session_dir.name)
    receivers = load_gnss_receivers(profile_dir(config) / GNSS_RECEIVERS_FILENAME)
    return receivers.at(started) if receivers is not None and started is not None else None


def is_current(block: object, receiver: GnssReceiver | None) -> bool:
    """Was this sidecar measured by this method, at the delay now declared for
    its receiver? A changed declaration makes the drives it covers stale."""
    if not isinstance(block, dict) or block.get("method_version") != METHOD_VERSION:
        return False
    if receiver is None:
        return block.get("gps_receiver") is None
    return (
        block.get("gps_receiver") == receiver.id
        and block.get("gps_delay_s") == receiver.speed_delay.seconds
    )


def measure_session(session_dir: Path, config: CanaryConfig) -> dict[str, Any]:
    """This drive's rolling circumference as the sidecar stores it, or why not.

    The rpm sources are the vehicle's ``dyno.yaml`` ``motion_sources.rpm``,
    else Mode 01 rpm; the gearbox, final drive and the gear-choice prior are
    the profile's. Never raises but ``MemoryError``: it is a report, and the
    digest and trip end call it beside work that must not fail with it.
    """
    from src.analysis.dyno_profile import DYNO_FILENAME, load_dyno_profile
    from src.vehicle.profiles import profile_dir

    params = config.vehicle.parameters
    try:
        dyno = load_dyno_profile(profile_dir(config) / DYNO_FILENAME)
        sources = dyno.motion_sources if dyno is not None else None
        rpm_channels = list(sources.rpm) if sources is not None and sources.rpm else ["obd:RPM"]
        return measure_rolling_circumference(
            session_dir,
            rpm_channels=rpm_channels,
            gearbox_ratios=tuple(params.gearbox_ratios),
            final_drive=params.final_drive or 0.0,
            prior_m=params.tire_loaded_circumference_m,
            receiver=declared_receiver(session_dir, config),
        ).to_dict()
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 — a report, not a gate
        log.warning("rolling circumference failed for %s", session_dir.name, exc_info=True)
        return {
            "available": False,
            "method_version": METHOD_VERSION,
            "kind": "failed",
            "error": f"{type(exc).__name__}: {exc}",
        }


def write_rolling_circumference(session_dir: Path, block: dict[str, Any]) -> Path:
    """Atomic write of the ``rolling_circumference.json`` sidecar."""
    path = session_dir / ROLLING_CIRCUMFERENCE_FILENAME
    write_json_sidecar(path, block)
    return path


__all__ = [
    "METHOD_VERSION",
    "GpsDelayFit",
    "RollingCircumference",
    "declared_receiver",
    "fit_gps_delay",
    "is_current",
    "measure_rolling_circumference",
    "measure_session",
    "write_rolling_circumference",
]
