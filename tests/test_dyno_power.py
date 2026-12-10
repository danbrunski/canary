"""Wheel and engine power from WOT pulls (H07.7).

The generator drives a truck forward from a known engine torque curve through
every physical effect the computation claims to handle, each written out here
and not taken from ``src.analysis.dyno``: grade that changes along the road,
a steady wind (headwind one way), body squat, the IMU's residual pitch offset,
driveline losses taken *after* the crank's inertia (``η`` at the crank),
wheel-side and engine-side inertia, and measurement noise. The computation
must recover the torque curve within 2 % over the band, and each refusal must
name its cause.
"""

from __future__ import annotations

import inspect
import json
import math
from dataclasses import replace
from pathlib import Path
from typing import cast

import numpy as np
import numpy.typing as npt
import pandas as pd
import pytest
from pydantic import ValidationError

from src.analysis.dyno import (
    ENGINE_ESTIMATE_LABEL,
    DrivenWheelSlip,
    DynoPower,
    DynoProfile,
    DynoRefusal,
    J1349Correction,
    Leg,
    MotionSamples,
    MotionSources,
    PitchOffset,
    PowerPull,
    RoadLoadConditions,
    RoadLoadFit,
    SpeedSource,
    compute_power,
    estimate_pitch_offset,
    fit_road_load,
    load_dyno_profile,
    record_dyno_floor,
)
from src.analysis.dyno_inputs import (
    DEFAULT_HZ,
    SPEED_SCALE_TOLERANCE,
    DynoInputs,
    GpsSpeedCheck,
    ImuSpecificForce,
    build_motion_inputs,
)
from src.analysis.dyno_power import TIRE_PRESSURE_MATCH_TOLERANCE_KPA
from src.analysis.dyno_road_load import ROAD_LOAD_BARO_MAX_KPA, ROAD_LOAD_BARO_MIN_KPA
from src.signals.committees import STANDARD_GRAVITY as G
from tests.dyno_builders import (
    ENGINE_INERTIA,
    ETA,
    FINAL_DRIVE,
    GEAR,
    GEARBOX,
    MASS,
    MOUNT_OFFSET_DEG,
    PAIR,
    RADIUS,
    SILENT,
    SQUAT_DEG_PER_G,
    WHEEL_SIDE_KG_M2,
    WIND,
    A,
    B,
    C,
    DynoNoise,
    DynoTrajectory,
    Squat,
    dyno_conditions,
    dyno_driveline,
    dyno_edit,
    dyno_imu,
    dyno_offset,
    dyno_power,
    dyno_pull,
    dyno_trajectory,
    pair_road_load,
    pair_road_load_fit,
    road_conditions,
    road_grade,
    torque,
)

#: The producer's frame id for the chain test's synthetic IMU.
CHAIN_FRAME = "synthetic-frame"
SPEED_RATIO = 0.932


def _through_the_producer(path: DynoTrajectory, rng: np.random.Generator) -> PowerPull:
    """Each instrument at its own rate (speed and rpm at 100 Hz in their
    broadcast resolution, the IMU at 208 Hz, GPS at 1 Hz), through H07.3's
    ``build_motion_inputs`` at its default 20 Hz and smoothing."""
    origin = pd.Timestamp("2026-09-26T12:00:00Z")

    def series(t: np.ndarray, values: np.ndarray) -> pd.Series:
        return pd.Series(values, index=origin + pd.to_timedelta(t, unit="s"))

    duration = float(path.t[-1])
    t_can = np.arange(0.0, duration, 0.01) + rng.uniform(-0.0005, 0.0005)
    t_can = np.clip(t_can, 0.0, duration)
    t_imu = np.arange(0.0, duration, 1.0 / 208.0)
    t_gps = np.arange(0.0, duration, 1.0)
    v_can = np.interp(t_can, path.t, path.v)
    channels = {
        "decoded:SPEED": series(t_can, np.round(v_can * SPEED_RATIO * 3.6, 1)),
        "decoded:RPM": series(
            t_can,
            np.round(np.interp(t_can, path.t, path.rpm) * 8) / 8 + rng.normal(0, 5, len(t_can)),
        ),
        "decoded:PEDAL": series(t_can, np.full(len(t_can), 4.10)),
        "gps:speed": series(t_gps, np.interp(t_gps, path.t, path.v) * 3.6),
        "gps:num_satellites": series(t_gps, np.full(len(t_gps), 12.0)),
        "gps:hdop": series(t_gps, np.full(len(t_gps), 0.8)),
    }
    imu = ImuSpecificForce(
        series=series(t_imu, path.sf(t_imu) + rng.normal(0.0, 0.05, len(t_imu))),
        reference_id=CHAIN_FRAME,
    )
    inputs = build_motion_inputs(
        channels,
        start=origin + pd.Timedelta(seconds=0.4),
        end=origin + pd.Timedelta(seconds=duration - 0.4),
        sources=MotionSources(
            speed=[SpeedSource(channel="decoded:SPEED", ratio_to_gps=SPEED_RATIO, evidence="t")],
            rpm=["decoded:RPM"],
        ),
        imu=imu,
        demand_channel="decoded:PEDAL",
    )
    assert isinstance(inputs, DynoInputs), inputs
    assert inputs.hz == DEFAULT_HZ
    motion = inputs.motion()
    assert isinstance(motion, MotionSamples), motion
    return PowerPull(
        path.heading,
        path.gear,
        motion,
        inputs.demand,
        speed_scale_residual=inputs.gps_check.speed_scale_residual,
    )


def _cruise_pair(noise: DynoNoise, speed: float = 22.0) -> list[Leg]:
    """Steady speed over x = 0-600 m both ways: grade flips sign, μ does not."""
    legs = []
    for heading, sign in (("northbound", 1.0), ("southbound", -1.0)):
        x = np.linspace(0.0, 600.0, 600)
        theta = np.arctan(sign * road_grade(x))
        n = len(x)
        zeros = np.zeros(n)
        legs.append(
            Leg(
                heading,
                MotionSamples(
                    t_s=cast(npt.NDArray[np.float64], np.arange(n) * (600.0 / speed / n)),
                    speed_mps=np.full(n, speed),
                    accel_mps2=zeros + noise(0.02, n),
                    sf_lon_mps2=dyno_imu(zeros, theta, SQUAT_DEG_PER_G, MOUNT_OFFSET_DEG)
                    + noise(0.03, n),
                ),
            )
        )
    return legs


def _coast(heading: str, noise: DynoNoise, *, v0: float = 31.0, v_end: float = 6.0) -> Leg:
    """Clutch in, on the same road and wind: only the wheel side turns."""
    sign = 1.0 if heading == "northbound" else -1.0
    m_total = MASS + WHEEL_SIDE_KG_M2 / RADIUS**2
    dt_sim, x, v = 0.01, (0.0 if sign > 0 else 1500.0), v0
    rows = []
    step = 0
    while v > v_end:
        theta = math.atan(sign * float(road_grade(x)))
        air = v + sign * WIND
        accel = -(A + B * v + C * air * abs(air) + MASS * G * math.sin(theta)) / m_total
        if step % 10 == 0:
            rows.append((step * dt_sim, v, accel, theta))
        v += accel * dt_sim
        x += sign * v * dt_sim
        step += 1
    t, speed, accel, theta = np.array(rows).T
    n = len(t)
    sf = dyno_imu(accel, theta, SQUAT_DEG_PER_G, MOUNT_OFFSET_DEG)
    return Leg(
        heading,
        MotionSamples(
            t_s=t,
            speed_mps=speed,
            accel_mps2=accel + noise(0.005, n),
            sf_lon_mps2=sf + noise(0.005, n),
        ),
    )


def _ok(result: DynoPower | DynoRefusal) -> DynoPower:
    assert isinstance(result, DynoPower), result
    return result


def _refused(result: object, kind: str) -> DynoRefusal:
    assert isinstance(result, DynoRefusal), result
    assert result.kind == kind, result
    assert result.reason
    return result


def _torque_error(power: DynoPower) -> np.ndarray:
    """Relative error of the engine torque estimate against the true curve."""
    error: np.ndarray = power.curve.engine_torque_nm_estimate / torque(power.curve.rpm) - 1.0
    return error


# ---------------------------------------------------------------------------
# Known answers
# ---------------------------------------------------------------------------


def test_power_is_exact_without_noise() -> None:
    power = _ok(dyno_power(PAIR))
    # The algebra alone: every term the generator applied is removed.
    assert np.max(np.abs(_torque_error(power))) < 1e-3
    omega = power.curve.rpm * 2 * math.pi / 60
    np.testing.assert_allclose(
        power.curve.wheel_power_kw, ETA * torque(power.curve.rpm) * omega / 1000.0, rtol=1e-3
    )
    assert power.curve.rpm[0] >= 2500.0 and power.curve.rpm[-1] <= 5500.0
    assert power.curve.rpm[-1] - power.curve.rpm[0] >= 2500.0
    # Each heading alone carries the wind's ±2·C·w·v: into the headwind the
    # pair-averaged road load under-reads the drag, so that heading reads low
    # (and the tailwind one high). The pair cancels it.
    north = power.per_heading["northbound"].engine_torque_nm_estimate / torque(power.curve.rpm)
    south = power.per_heading["southbound"].engine_torque_nm_estimate / torque(power.curve.rpm)
    assert np.max(north - 1.0) < -0.004 and np.min(south - 1.0) > 0.004
    assert power.direction == "pair" and power.n_pulls == 2


@pytest.mark.parametrize("seed", [31, 32, 33])
def test_a_known_torque_curve_is_recovered_within_2_percent_end_to_end(seed: int) -> None:
    # Everything measured from the synthetic drive itself: the road load from
    # a coast-down pair (fit_road_load), the pitch offset from a steady-cruise
    # pair (estimate_pitch_offset), two noisy pulls each way.
    rng = np.random.default_rng(seed)
    noise = DynoNoise(rng)
    driveline = dyno_driveline()
    coasts = [_coast(h, noise) for h in ("northbound", "southbound") for _ in range(3)]
    fit = fit_road_load(coasts, driveline=driveline, test_mass_kg=MASS, squat=Squat())
    assert isinstance(fit, RoadLoadFit), fit
    road_load = fit.to_record(road_conditions())
    offset = estimate_pitch_offset(_cruise_pair(noise), squat=Squat())
    assert isinstance(offset, PitchOffset), offset
    pulls = [dyno_pull(h, noise=noise) for h in ("northbound", "southbound") for _ in range(2)]
    power = _ok(dyno_power(pulls, road_load=road_load, pitch_offset=offset, driveline=driveline))
    error = _torque_error(power)
    assert np.max(np.abs(error)) < 0.02, np.max(np.abs(error))
    assert power.curve.rpm[-1] - power.curve.rpm[0] >= 2500.0
    assert power.imu_pitch_offset_deg == offset.deg


@pytest.mark.parametrize(("gear", "seed"), [(2, 41), (3, 42)])
def test_a_known_torque_curve_is_recovered_through_the_producer_at_its_rate(
    gear: int, seed: int
) -> None:
    # The whole chain at the rate it runs: instruments at their own rates and
    # resolutions, H07.3 at 20 Hz with its 0.5 s smoothing, then H07.7. A
    # 2nd-gear pull climbs ~565 rpm/s, under two 20 Hz samples per 50 rpm bin.
    rng = np.random.default_rng(seed)
    pulls = [
        _through_the_producer(dyno_trajectory(h, gear=gear), rng)
        for h in ("northbound", "southbound")
    ]
    power = _ok(
        dyno_power(
            pulls,
            pitch_offset=dyno_offset(frame=CHAIN_FRAME),
            conditions=dyno_conditions(gear=gear),
        )
    )
    error = _torque_error(power)
    assert np.max(np.abs(error)) < 0.02, np.max(np.abs(error))
    assert power.curve.rpm[-1] - power.curve.rpm[0] >= 2000.0
    assert power.imu_reference_id == CHAIN_FRAME


def test_second_gear_at_the_producers_rate_is_computed_not_crashed() -> None:
    # 20 Hz, noise-free, 2nd gear: 1-2 samples per 50 rpm bin. The per-bin ask
    # follows the pull's own rate, so every bin counts.
    pair = [dyno_pull(h, noise=SILENT, gear=2, hz=DEFAULT_HZ) for h in ("northbound", "southbound")]
    power = _ok(dyno_power(pair, conditions=dyno_conditions(gear=2)))
    assert np.max(np.abs(_torque_error(power))) < 2e-3
    # Too sparse to be a curve: 1st gear sampled at 5 Hz leaves most bins empty
    # (the 50-sample floor is lowered so the bin gate, not it, is what speaks).
    sparse = [
        dyno_pull(h, noise=SILENT, gear=1, hz=5.0, rpm_end=5500.0)
        for h in ("northbound", "southbound")
    ]
    refusal = _refused(
        dyno_power(sparse, conditions=dyno_conditions(gear=1), min_samples=5), "too_few_bins"
    )
    assert "5.0 Hz" in refusal.reason


def test_each_physics_term_is_needed() -> None:
    # Noise-free, so each number is the term's own size (2,500-5,500 rpm, 3rd).
    def worst(**overrides: object) -> float:
        return float(np.max(np.abs(_torque_error(_ok(dyno_power(PAIR, **overrides))))))

    assert worst() < 1e-3
    # Squat left in the specific force: 1.5 deg/g at ~0.17 g.
    assert worst(squat=None) > 0.015
    # The IMU pitch offset left in: 0.3 deg is ~119 N.
    assert worst(pitch_offset=dyno_offset(0.0)) > 0.02
    # Rolling resistance and aero ignored.
    zero_load = pair_road_load().model_copy(
        update={"a_n": 1e-9, "b_n_per_mps": 0.0, "c_n_per_mps2": 1e-9}
    )
    assert worst(road_load=zero_load) > 0.05
    # Engine inertia overstated (0.25 against 0.18): the spin-up share is wrong.
    assert worst(driveline=dyno_driveline(0.25)) > 0.003
    # A driveline that puts η at the wheels (I_e reflected without it) reads
    # m_eff high by (1 − η)·I_e·N²/r².
    lossless_inertia = dyno_driveline(ENGINE_INERTIA / ETA)
    assert worst(driveline=lossless_inertia) > 0.002


def test_engine_figures_are_wheel_over_eta_and_labelled_estimates() -> None:
    power = _ok(dyno_power(PAIR))
    curve = power.curve
    np.testing.assert_allclose(curve.engine_power_kw_estimate, curve.wheel_power_kw / ETA)
    omega = curve.rpm * 2 * math.pi / 60
    np.testing.assert_allclose(curve.wheel_torque_nm, curve.wheel_power_kw * 1000.0 / omega)
    np.testing.assert_allclose(curve.engine_torque_nm_estimate, curve.wheel_torque_nm / ETA)
    assert power.engine_estimate == ENGINE_ESTIMATE_LABEL and "estimate" in power.engine_estimate
    assert power.driveline_efficiency == pytest.approx(ETA)
    assert power.inertia == "estimated" and power.squat_corrected
    assert power.correction == "none" and power.corrected is None


def test_sae_j1349_is_named_applied_only_to_na_and_never_to_the_comparable_curve() -> None:
    correction = J1349Correction(vapour_pressure_kpa=1.0, vapour_pressure_source="stated")
    power = _ok(dyno_power(PAIR, correction=correction))
    # 80 kPa baro less 1 kPa vapour, 25 °C intake: 1.18·99/79 − 0.18.
    assert power.correction_factor == pytest.approx(1.18 * 99.0 / 79.0 - 0.18)
    assert power.corrected is not None
    np.testing.assert_allclose(
        power.corrected.wheel_power_kw, power.curve.wheel_power_kw * power.correction_factor
    )
    # What floors and comparisons read is always uncorrected.
    np.testing.assert_allclose(power.dyno_curve("wheel_power_kw").value, power.curve.wheel_power_kw)
    reference = _ok(
        dyno_power(
            PAIR,
            conditions=dyno_conditions(baro_kpa=100.0, intake_temp_c=25.0),
            correction=J1349Correction(vapour_pressure_kpa=1.0, vapour_pressure_source="stated"),
        )
    )
    assert reference.correction_factor == pytest.approx(1.0)
    refusal = _refused(
        dyno_power(PAIR, correction=correction, conditions=dyno_conditions(induction="boosted")),
        "correction_refused",
    )
    assert "naturally aspirated" in refusal.reason
    with pytest.raises(ValidationError):
        J1349Correction(vapour_pressure_kpa=1.0, vapour_pressure_source="")


def test_power_curves_feed_the_noise_floor() -> None:
    rng = np.random.default_rng(5)
    curves = []
    for _ in range(3):
        noise = DynoNoise(rng)
        pulls = [dyno_pull(h, noise=noise) for h in ("northbound", "southbound")]
        curves.append(_ok(dyno_power(pulls)).dyno_curve("wheel_power_kw"))
    floor = record_dyno_floor(curves, band_edges_rpm=[2500, 3500, 4500, 5500])
    assert not isinstance(floor, DynoRefusal), floor
    assert floor.conditions.gear == GEAR


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_argument_refusals_name_their_cause() -> None:
    north, south = PAIR
    _refused(dyno_power([]), "inputs_missing")
    fourth = dyno_pull("southbound", noise=SILENT, gear=4, rpm_end=4500.0)
    _refused(dyno_power([north, fourth]), "invalid_input")
    refusal = _refused(dyno_power(PAIR, conditions=dyno_conditions(gear=2)), "conditions_mismatch")
    assert "gear 3" in refusal.reason and "gear 2" in refusal.reason
    single_load = pair_road_load().model_copy(update={"directions": "single"})
    _refused(dyno_power(PAIR, road_load=single_load), "single_direction")
    # A fit that was never recorded says nothing of the air its C belongs to.
    refusal = _refused(dyno_power(PAIR, road_load=pair_road_load_fit()), "inputs_missing")
    assert "baro_kpa" in refusal.reason and "M01.8" in refusal.reason
    # The pitch offset belongs to one IMU frame.
    framed = [
        PowerPull(p.heading, p.gear, replace(p.samples, imu_reference_id="b"), p.demand)
        for p in PAIR
    ]
    refusal = _refused(dyno_power(framed, pitch_offset=dyno_offset(frame="a")), "frame_mismatch")
    assert "'a'" in refusal.reason and "'b'" in refusal.reason
    assert _ok(dyno_power(framed, pitch_offset=dyno_offset(frame="b"))).imu_reference_id == "b"


def test_direction_refusals_and_the_single_label() -> None:
    north, south = PAIR
    refusal = _refused(dyno_power([north]), "single_direction")
    assert "wind" in refusal.reason
    _refused(dyno_power([north], allow_single_direction=True), "direction_mismatch")
    single = _ok(
        dyno_power(
            [north], allow_single_direction=True, conditions=dyno_conditions(direction="single")
        )
    )
    assert single.direction == "single"
    _refused(dyno_power(PAIR, conditions=dyno_conditions(direction="single")), "direction_mismatch")
    east = PowerPull("eastbound", GEAR, south.samples, south.demand)
    _refused(dyno_power([north, south, east]), "too_many_directions")
    low = dyno_pull("northbound", noise=SILENT, rpm_end=3700.0)
    high = dyno_pull("southbound", noise=SILENT, rpm_start=3900.0)
    _refused(dyno_power([low, high]), "no_overlap")


def test_pull_refusals_name_their_cause() -> None:
    north, south = PAIR
    n = len(north.samples)
    part = np.zeros(n, dtype=bool)
    part[n // 2 : n // 2 + 60] = True
    ratio_4_over_3 = GEARBOX[3] / GEARBOX[2]
    north_rpm = north.samples.rpm
    assert north_rpm is not None

    _refused(dyno_power([dyno_edit(north, rpm=None), south]), "inputs_missing")
    refusal = _refused(dyno_power([dyno_edit(north, demand=None), south]), "inputs_missing")
    assert "operator-demand" in refusal.reason
    # A shift into 4th halfway: the engine speed drops onto 4th's line.
    shifted = np.where(part, north_rpm * ratio_4_over_3, north_rpm)
    refusal = _refused(dyno_power([dyno_edit(north, rpm=shifted), south]), "gear_change")
    assert "gear 4" in refusal.reason
    # The engine flares 8 % above the road speed's line: the clutch slipped.
    flared = np.where(part, north_rpm * 1.08, north_rpm)
    _refused(dyno_power([dyno_edit(north, rpm=flared), south]), "clutch_slip")
    # Speed 10 % high everywhere: rpm under the line, which slip cannot do.
    fast = north.samples.speed_mps * 1.10
    refusal = _refused(dyno_power([dyno_edit(north, speed_mps=fast), south]), "gear_ratio_mismatch")
    assert "speed scale" in refusal.reason
    lifted = np.where(part, 3.5, north.demand)  # type: ignore[arg-type]
    refusal = _refused(dyno_power([dyno_edit(north, demand=lifted), south]), "not_wot")
    assert "3.5" in refusal.reason
    rolling = dyno_pull(
        "northbound",
        noise=SILENT,
        grade=lambda x: 0.03 * np.sin(2 * math.pi * np.asarray(x, dtype=float) / 150.0),
    )
    refusal = _refused(dyno_power([rolling, south]), "grade_varies")
    assert "IMU" in refusal.reason
    short = dyno_pull("northbound", noise=SILENT, rpm_end=3200.0)
    _refused(dyno_power([short, south]), "rpm_span_too_small")
    below_floor = dyno_pull("northbound", noise=SILENT, rpm_start=1500.0, rpm_end=2520.0)
    _refused(dyno_power([below_floor, south]), "too_few_samples")


# ---------------------------------------------------------------------------
# M01.8: the road load's air, and the conditions it was coasted in
# ---------------------------------------------------------------------------

#: Dry-air gas constant, J/(kg K): written out here, not taken from the code.
R_DRY = 287.05
#: An Xterra-sized Cd*A (0.45 x 3.06 m^2), so C at 80 kPa and 25 C is the
#: 0.643 N/(m/s)^2 behind M01.8's "62 N at 100 km/h".
CD_A = 1.376


def _rho(baro_kpa: float, temp_c: float) -> float:
    return baro_kpa * 1000.0 / (R_DRY * (temp_c + 273.15))


def test_a_fit_at_80_kpa_applied_at_70_kpa_carries_no_extra_drag_m01_8() -> None:
    # M01.8's known answer: C = 1/2*rho*Cd*A fitted at 80 kPa, 25 C. Used
    # unscaled at 70 kPa it overstates aero drag by C*v^2*(1 - 70/80): 62 N at
    # 100 km/h (1.7 kW) and 121 N at 140 km/h (4.7 kW).
    c_fit = 0.5 * _rho(80.0, 25.0) * CD_A
    assert c_fit == pytest.approx(0.643, abs=1e-3)
    record = (
        pair_road_load_fit()
        .to_record(road_conditions(baro_kpa=80.0, ambient_temp_c=25.0))
        .model_copy(update={"c_n_per_mps2": c_fit})
    )
    v100, v140 = 100.0 / 3.6, 140.0 / 3.6
    speeds = np.array([v100, v140])
    true_at_70 = (
        record.a_n + record.b_n_per_mps * speeds + 0.5 * _rho(70.0, 25.0) * CD_A * speeds**2
    )
    unscaled = record.force(speeds) - true_at_70
    assert unscaled[0] == pytest.approx(62.0, abs=0.5)
    assert unscaled[1] == pytest.approx(121.6, abs=0.5)
    assert unscaled[0] * v100 / 1000.0 == pytest.approx(1.7, abs=0.05)
    assert unscaled[1] * v140 / 1000.0 == pytest.approx(4.7, abs=0.05)
    # Moved into the run's air, the overstatement is gone.
    air = record.in_air(70.0, 25.0)
    assert air.density_ratio == pytest.approx(70.0 / 80.0, rel=1e-12)
    np.testing.assert_allclose(air.force(speeds) - true_at_70, 0.0, atol=1e-9)
    assert air.c_n_per_mps2 == pytest.approx(0.5 * _rho(70.0, 25.0) * CD_A, rel=1e-12)
    assert air.c_fit_n_per_mps2 == c_fit and air.a_n == record.a_n
    # Temperature enters too, by the ambient reading on both sides: 80 kPa
    # at 5 C against a fit at 80 kPa and 25 C is 298.15/278.15 denser.
    assert record.in_air(80.0, 5.0).density_ratio == pytest.approx(298.15 / 278.15)
    assert "ambient_temp_c" in air.temperature_source
    assert "intake_temp_c" in air.temperature_source


def test_compute_power_moves_the_road_loads_c_into_the_runs_air() -> None:
    # The same pulls, run conditions at 80 kPa (the coast-downs' air) and at
    # 70 kPa: the wheel force differs by exactly the aero term the thinner air
    # removes, C*(1 - 70/80)*v^2 at each rpm's road speed.
    at_80 = _ok(dyno_power(PAIR))
    at_70 = _ok(dyno_power(PAIR, conditions=dyno_conditions(baro_kpa=70.0)))
    assert at_80.road_load_air.density_ratio == 1.0
    assert at_70.road_load_air.density_ratio == pytest.approx(70.0 / 80.0)
    assert at_70.road_load_air.fit_baro_kpa == 80.0 and at_70.road_load_air.run_baro_kpa == 70.0
    v = at_70.curve.rpm * 2 * math.pi / 60 * RADIUS / (GEARBOX[GEAR - 1] * FINAL_DRIVE)
    expected = -C * (1.0 - 70.0 / 80.0) * v**2
    np.testing.assert_allclose(
        at_70.curve.wheel_force_n - at_80.curve.wheel_force_n, expected, rtol=1e-3, atol=0.05
    )
    # The unscaled answer was 80 kPa's, and the generator's road load is the
    # 80 kPa one, so it recovers the torque curve exactly there.
    assert np.max(np.abs(_torque_error(at_80))) < 1e-3


def test_a_stored_road_load_without_baro_is_refused_naming_the_field(tmp_path: Path) -> None:
    from src.analysis.dyno import load_dyno_profile
    from src.analysis.dyno_profile import DYNO_FILENAME

    old = road_conditions().model_dump(mode="json")
    del old["baro_kpa"]
    with pytest.raises(ValidationError, match="baro_kpa"):
        RoadLoadConditions.model_validate(old)
    with pytest.raises(ValidationError, match="M01.8"):
        RoadLoadConditions.model_validate({**old, "baro_kpa": None})
    # A value in another unit is refused, not scaled 10x: 800 hPa, 11.6 psi.
    for wrong in (800.0, 11.6, 0.0):
        with pytest.raises(ValidationError, match="hPa"):
            RoadLoadConditions.model_validate({**old, "baro_kpa": wrong})
    for edge in (ROAD_LOAD_BARO_MIN_KPA, 63.0, ROAD_LOAD_BARO_MAX_KPA):
        assert RoadLoadConditions.model_validate({**old, "baro_kpa": edge}).baro_kpa == edge
    record = pair_road_load().model_dump(mode="json")
    del record["conditions"]["baro_kpa"]
    path = tmp_path / DYNO_FILENAME
    path.write_text(json.dumps({"schema_version": 1, "road_load": record}))
    with pytest.raises(ValidationError, match="baro_kpa"):
        load_dyno_profile(path)


def test_a_runs_mass_payload_and_tires_against_the_borrowed_road_load_are_named() -> None:
    # Everything matching and stated: nothing to name.
    stated = dyno_conditions(tire_pressure_front_kpa=240.0, tire_pressure_rear_kpa=240.0)
    assert _ok(dyno_power(PAIR, conditions=stated)).road_load_mismatches == ()
    # Tires not stated: unchecked, not matched.
    unstated = _ok(dyno_power(PAIR)).road_load_mismatches
    assert [(m.field, m.status) for m in unstated] == [
        ("tire_pressure_front_kpa", "unstated"),
        ("tire_pressure_rear_kpa", "unstated"),
    ]
    assert all("unchecked" in m.detail and m.run is None for m in unstated)
    # Heavier, a different payload, a soft front tire: each named, not refused.
    differ = _ok(
        dyno_power(
            PAIR,
            test_mass_kg=MASS + 73.0,
            conditions=dyno_conditions(
                payload_kg=200.0, tire_pressure_front_kpa=220.0, tire_pressure_rear_kpa=240.0
            ),
        )
    ).road_load_mismatches
    named = {m.field: m for m in differ}
    assert set(named) == {"test_mass_kg", "payload_kg", "tire_pressure_front_kpa"}
    assert all(m.status == "differs" for m in differ)
    assert named["test_mass_kg"].run == MASS + 73.0 and named["test_mass_kg"].road_load == MASS
    assert "+73 kg" in named["test_mass_kg"].detail
    assert named["payload_kg"].road_load == 127.0
    assert "220 kPa" in named["tire_pressure_front_kpa"].detail


def test_tire_pressures_within_the_gauge_tolerance_match_and_mass_and_payload_stay_exact() -> None:
    tol = TIRE_PRESSURE_MATCH_TOLERANCE_KPA
    assert tol == 3.5  # about 0.5 psi, under a tire gauge's resolution

    def named(front: float, **kw: float) -> set[str]:
        conditions = dyno_conditions(
            tire_pressure_front_kpa=front, tire_pressure_rear_kpa=240.0, **kw
        )
        return {m.field for m in _ok(dyno_power(PAIR, conditions=conditions)).road_load_mismatches}

    # The road load was coasted at 240 kPa. 34 psi is 234.4 kPa; 240.42 is noise.
    assert named(240.42) == set()
    assert named(240.0 + tol) == set() and named(240.0 - tol) == set()
    # Past the tolerance it is a different pressure, and the detail states the rule.
    assert named(240.0 + tol + 0.1) == {"tire_pressure_front_kpa"}
    assert named(247.0) == {"tire_pressure_front_kpa"}
    detail = next(
        m.detail
        for m in _ok(
            dyno_power(
                PAIR,
                conditions=dyno_conditions(
                    tire_pressure_front_kpa=247.0, tire_pressure_rear_kpa=240.0
                ),
            )
        ).road_load_mismatches
    )
    assert "+7.0 kPa" in detail and "3.5 kPa" in detail
    # The tolerance is for tires only: a payload 0.3 kg off is still named.
    assert named(240.0, payload_kg=127.3) == {"payload_kg"}


# ---------------------------------------------------------------------------
# M01.9: J1349 outside its range
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("baro_kpa", "factor"), [(82.0, 1.262), (70.0, 1.513), (63.0, 1.704)])
def test_j1349_at_this_trucks_altitudes_is_flagged_extrapolated(
    baro_kpa: float, factor: float
) -> None:
    # M01.9's figures: 25 C, 1 kPa vapour, the factor at 82 / 70 / 63 kPa.
    correction = J1349Correction(vapour_pressure_kpa=1.0, vapour_pressure_source="stated")
    power = _ok(
        dyno_power(PAIR, conditions=dyno_conditions(baro_kpa=baro_kpa), correction=correction)
    )
    assert power.correction_factor == pytest.approx(factor, abs=5e-4)
    flagged = power.correction_range
    assert flagged is not None and not flagged.in_range
    assert flagged.flag == (
        f"extrapolated: {baro_kpa - 1.0:.1f} kPa dry is outside J1349's range (90-105 kPa)"
    )
    assert flagged.dry_pressure_kpa == baro_kpa - 1.0 and flagged.temperature_c == 25.0
    # The plain density ratio beside it: dry air against 99 kPa at 25 C.
    assert flagged.density_ratio == pytest.approx((baro_kpa - 1.0) / 99.0)
    assert flagged.temperature_source.startswith("intake_temp_c")
    assert "engine-bay" in flagged.temperature_source
    assert "0.85" in flagged.applied_to and "wheel" in flagged.applied_to
    assert "not verified" in flagged.range_source


def test_j1349_range_flag_inside_and_on_temperature() -> None:
    correction = J1349Correction(vapour_pressure_kpa=1.0, vapour_pressure_source="stated")
    inside = _ok(
        dyno_power(PAIR, conditions=dyno_conditions(baro_kpa=100.0), correction=correction)
    )
    assert inside.correction_range is not None and inside.correction_range.in_range
    assert inside.correction_range.flag.startswith("within J1349's range")
    assert inside.correction_range.density_ratio == pytest.approx(1.0)
    hot = _ok(
        dyno_power(
            PAIR,
            conditions=dyno_conditions(baro_kpa=100.0, intake_temp_c=45.0),
            correction=correction,
        )
    )
    assert hot.correction_range is not None and not hot.correction_range.in_range
    assert hot.correction_range.flag == (
        "extrapolated: 45.0 C intake air is outside J1349's range (15-35 C)"
    )
    # No correction asked: no corrected curve, so no flag either.
    assert _ok(dyno_power(PAIR)).correction_range is None


# ---------------------------------------------------------------------------
# M01.10: the speed scale, squared into power
# ---------------------------------------------------------------------------


def test_the_speed_scale_residual_and_its_power_band_are_carried_into_the_result() -> None:
    north, south = PAIR
    # Unchecked pulls (synthetic, no GPS check): named, never read as zero.
    silent = _ok(dyno_power(PAIR)).speed_scale
    assert silent.speed_scale_residual is None and silent.power_band is None
    assert silent.n_unchecked == 2
    # 0x6F7's 0.9203 used for 0x2D1's 0.932: the scaled speed reads 1.27 %
    # fast (scaled / GPS - 1 > 0), passes the 3 % tolerance and is up to 2.6 %
    # of power. -0.03 is a speed 3 % slow: the band bounds it at 6.09 %.
    borrowed = 0.932 / 0.9203 - 1.0
    assert borrowed > 0
    pulls = [
        replace(north, speed_scale_residual=borrowed),
        replace(south, speed_scale_residual=-0.03),
    ]
    scale = _ok(dyno_power(pulls)).speed_scale
    assert scale.residuals == (borrowed, -0.03) and scale.n_unchecked == 0
    assert scale.speed_scale_residual == -0.03
    assert scale.power_band == pytest.approx(0.0609)
    alone = _ok(dyno_power([replace(north, speed_scale_residual=borrowed), south])).speed_scale
    assert alone.speed_scale_residual == borrowed and alone.n_unchecked == 1
    # Exact for a speed that reads fast: (0.932 / 0.9203)^2 - 1.
    assert alone.power_band == pytest.approx((0.932 / 0.9203) ** 2 - 1.0, rel=1e-12)
    assert alone.power_band == pytest.approx(0.02559, abs=1e-5)
    assert "squared" in alone.meaning and "2x" in alone.meaning


@pytest.mark.parametrize("ratio", [*np.linspace(0.90, 1.10, 41), 0.9203 / 0.932, 0.97, 1.03])
def test_the_power_band_bounds_the_squared_error_for_either_sign(ratio: float) -> None:
    # GpsSpeedCheck.ratio is GPS / scaled, so power reads 1/ratio^2 of the
    # truth when the force scales with the speed too. The band must never be
    # below that, for a speed reading fast (ratio < 1) or slow (ratio > 1);
    # it is exact for the first and over by 2r^2 for the second.
    check = GpsSpeedCheck("checked", ratio=float(ratio))
    residual = check.speed_scale_residual
    band = check.power_band
    assert residual is not None and band is not None
    assert residual == pytest.approx(1.0 / ratio - 1.0, rel=1e-12)
    true_error = abs(1.0 / ratio**2 - 1.0)
    assert band >= true_error - 1e-15
    if residual >= 0.0:
        assert band == pytest.approx(true_error, rel=1e-12, abs=1e-15)
    else:
        assert band - true_error == pytest.approx(2.0 * residual**2, rel=1e-9, abs=1e-15)


def test_the_power_band_at_the_speed_scale_tolerance() -> None:
    # The check passes |GPS / scaled - 1| <= 3 %. A 0.97 ratio is a speed
    # 3.09 % fast: 6.28 % of power, which the band states exactly; 1.03 is
    # 2.91 % slow: 5.74 %, bounded at 5.91 %.
    fast = GpsSpeedCheck("checked", ratio=1.0 - SPEED_SCALE_TOLERANCE)
    slow = GpsSpeedCheck("checked", ratio=1.0 + SPEED_SCALE_TOLERANCE)
    assert fast.power_band == pytest.approx(1.0 / 0.97**2 - 1.0)
    assert fast.power_band == pytest.approx(0.0628, abs=1e-4)
    assert slow.power_band == pytest.approx(0.0591, abs=1e-4)
    assert slow.power_band is not None and slow.power_band > 1.0 - 1.0 / 1.03**2


def test_the_producer_carries_its_gps_check_into_the_pull() -> None:
    rng = np.random.default_rng(42)
    pulls = [
        _through_the_producer(dyno_trajectory(h, gear=3), rng) for h in ("northbound", "southbound")
    ]
    power = _ok(dyno_power(pulls, pitch_offset=dyno_offset(frame=CHAIN_FRAME)))
    # Each pull's own check, in order; a short pull may hold too few 1 Hz GPS
    # epochs to check, and is then counted unchecked rather than read as 0.
    scale = power.speed_scale
    assert scale.residuals == tuple(p.speed_scale_residual for p in pulls)
    assert scale.n_unchecked == sum(r is None for r in scale.residuals) < len(pulls)
    assert scale.speed_scale_residual is not None
    assert abs(scale.speed_scale_residual) < 0.01


# ---------------------------------------------------------------------------
# M01.11: driven-wheel slip, stated as a band on hub power (operator 2026-12-10, (c))
# ---------------------------------------------------------------------------

XTERRA_DYNO = Path("data/nissan-xterra-2008/dyno.yaml")


def _xterra_slip() -> DrivenWheelSlip:
    profile = load_dyno_profile(XTERRA_DYNO)
    assert profile is not None and isinstance(profile.driven_wheel_slip, DrivenWheelSlip)
    return profile.driven_wheel_slip


def test_compute_power_has_no_default_slip_so_no_caller_can_forget_it() -> None:
    parameter = inspect.signature(compute_power).parameters["driven_wheel_slip"]
    assert parameter.default is inspect.Parameter.empty
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    # "None" and an empty string are not a statement: refused by name.
    for bad in (None, "", "none", 0.0):
        refused = _refused(dyno_power(PAIR, driven_wheel_slip=bad), "invalid_input")
        assert "not_measured" in refused.reason and "M01.11" in refused.reason


def test_the_xterra_band_is_the_m01_11_measurement_with_its_provenance() -> None:
    slip = _xterra_slip()
    assert slip.speed_channel == "decoded:VEHICLE_SPEED_2D1"
    assert slip.reference_channel == "decoded:WHEEL_SPEED_6F7_A"
    assert slip.measured.isoformat() == "2026-12-10"
    assert "2026-12-10-m01-11-wheel-slip.md" in slip.evidence
    assert "4.0 V" in slip.condition
    assert "0.153" in slip.by_gear_baseline
    by_gear = {g.gear: g for g in slip.by_gear}
    assert (by_gear[2].slip, by_gear[2].ci95, by_gear[2].resolution) == (
        0.019,
        (0.017, 0.022),
        "resolved",
    )
    assert (by_gear[3].slip, by_gear[3].ci95, by_gear[3].resolution) == (
        0.012,
        (0.010, 0.013),
        "resolved",
    )
    # Thinly measured gears carry no CI and say so.
    assert by_gear[1].resolution == "not_resolved" and by_gear[1].n_samples == 13
    assert by_gear[4].resolution == by_gear[5].resolution == "thin"
    assert by_gear[4].ci95 is None and by_gear[5].ci95 is None
    curve = {(f.force_kn_min, f.force_kn_max): f.slip for f in slip.by_force}
    assert curve[(-2.0, 0.0)] == -0.0030
    assert curve[(2.0, 4.0)] == 0.0050
    assert curve[(8.0, 10.0)] == 0.0182
    # The band is about the dyno's own first speed source.
    profile = load_dyno_profile(XTERRA_DYNO)
    assert profile is not None and profile.motion_sources is not None
    assert profile.motion_sources.speed[0].channel == slip.speed_channel


def test_the_band_travels_with_hub_power_and_never_changes_it() -> None:
    slip = _xterra_slip()
    on_2d1 = [replace(p, speed_source="decoded:VEHICLE_SPEED_2D1") for p in PAIR]
    unmeasured = _ok(dyno_power(on_2d1))
    measured = _ok(dyno_power(on_2d1, driven_wheel_slip=slip))
    # Stated, never applied: the curve is the same number either way (no road power).
    np.testing.assert_array_equal(measured.curve.wheel_power_kw, unmeasured.curve.wheel_power_kw)
    band = measured.driven_wheel_slip
    assert band.status == "measured" and band.applies is True
    assert band.gear == GEAR == 3
    assert band.slip == 0.012 and band.ci95 == (0.010, 0.013)
    assert band.resolution == "resolved"
    assert band.speed_sources == ("decoded:VEHICLE_SPEED_2D1",) * 2
    assert "road power ~= hub power * (1 - slip)" in band.detail
    assert "+1.2 %" in band.detail and "decoded:WHEEL_SPEED_6F7_A" in band.detail
    assert "hub power" in band.meaning and "never applied" in band.meaning
    assert len(band.by_force) == len(slip.by_force)


def test_not_measured_is_carried_as_said_not_as_zero_slip() -> None:
    band = _ok(dyno_power(PAIR, driven_wheel_slip="not_measured")).driven_wheel_slip
    assert band.status == "not_measured" and band.applies is False
    assert band.slip is None and band.ci95 is None and band.resolution is None
    assert "not measured" in band.detail


def test_a_band_about_another_speed_does_not_describe_the_curve() -> None:
    slip = _xterra_slip()
    # The dyno fell back to 0x6F7_A (or GPS) for one pull: the band is about 0x2D1.
    mixed = [
        replace(PAIR[0], speed_source="decoded:VEHICLE_SPEED_2D1"),
        replace(PAIR[1], speed_source="decoded:WHEEL_SPEED_6F7_A"),
    ]
    band = _ok(dyno_power(mixed, driven_wheel_slip=slip)).driven_wheel_slip
    assert band.applies is False
    assert "does not describe this curve" in band.detail
    assert "decoded:WHEEL_SPEED_6F7_A" in band.detail
    # A pull that never said where its speed came from is not assumed to match.
    unsaid = _ok(dyno_power(PAIR, driven_wheel_slip=slip)).driven_wheel_slip
    assert unsaid.applies is False and "None" in unsaid.detail


def test_a_gear_the_band_does_not_list_is_named_not_borrowed() -> None:
    slip = _xterra_slip().model_copy(
        update={"by_gear": [g for g in _xterra_slip().by_gear if g.gear != GEAR]}
    )
    on_2d1 = [replace(p, speed_source="decoded:VEHICLE_SPEED_2D1") for p in PAIR]
    band = _ok(dyno_power(on_2d1, driven_wheel_slip=slip)).driven_wheel_slip
    assert band.resolution == "not_listed" and band.slip is None
    assert f"no figure for gear {GEAR}" in band.detail


def test_the_slip_schema_refuses_an_unsound_band() -> None:
    raw = _xterra_slip().model_dump(mode="json")
    gear2 = next(g for g in raw["by_gear"] if g["gear"] == 2)
    for change, message in (
        ({"ci95": None}, "states its 95 % CI"),
        ({"ci95": [0.020, 0.022]}, "does not hold the median"),
    ):
        broken = json.loads(json.dumps(raw))
        next(g for g in broken["by_gear"] if g["gear"] == 2).update(change)
        with pytest.raises(ValidationError, match=message):
            DrivenWheelSlip.model_validate(broken)
    twice = {**raw, "by_gear": [gear2, gear2]}
    with pytest.raises(ValidationError, match="lists a gear twice"):
        DrivenWheelSlip.model_validate(twice)
    overlapping = {**raw, "by_force": list(reversed(raw["by_force"]))}
    with pytest.raises(ValidationError, match="ascending"):
        DrivenWheelSlip.model_validate(overlapping)
    with pytest.raises(ValidationError, match="by_force_baseline"):
        DrivenWheelSlip.model_validate({**raw, "by_force_baseline": None})
    # A band about a speed the dyno never lists describes no curve.
    with pytest.raises(ValidationError, match="motion_sources.speed does not list"):
        DynoProfile(
            motion_sources=MotionSources(speed=[], rpm=["obd:RPM"]),
            driven_wheel_slip=DrivenWheelSlip.model_validate(raw),
        )
    assert DynoProfile(driven_wheel_slip="not_measured").driven_wheel_slip == "not_measured"
    with pytest.raises(ValidationError):
        DynoProfile.model_validate({"driven_wheel_slip": "none"})
