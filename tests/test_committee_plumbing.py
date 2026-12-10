"""The RPM and throttle plumbing committees (H04.6).

Each compares a Mode 01 PID with the ECM's own broadcast of the same quantity:
``obd:RPM`` against ``decoded:ECM_RPM`` (one crank sensor, two read paths) and
``obd:THROTTLE_POS`` (the plate sensor) against ``decoded:ECM_THROTTLE_SENSOR_V``
(the ECM's target opening, whatever the binding's name says). The relations and
tolerances are profile data measured on real drives
(``data/nissan-xterra-2008/committees.yaml``); these tests pin that the profile
carries them, that the committed real slice stays silent, that the tick's
pairing skew is gated by the broadcast side only, and that a plumbing fault
fires and says it is one.
"""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from src.paths import REPO_ROOT
from src.signals.committees import (
    ECM_RPM_RATE,
    ECM_THROTTLE_TARGET_RATE,
    RATE_SPAN_SECONDS,
    RPM_PLUMBING_COMMITTEE,
    THROTTLE_PLUMBING_COMMITTEE,
    CommitteeProfile,
    append_committee_member_transforms,
    append_committee_residuals,
    evaluate_committee_frame,
    load_committee_profile,
    trailing_rate,
)
from tests.configs import EXAMPLE_YAML

XTERRA_COMMITTEES = REPO_ROOT / "data" / "nissan-xterra-2008" / "committees.yaml"
GROUND_TRUTH_SLICE = REPO_ROOT / "tests" / "fixtures" / "ground_truth" / "drive-slice"
T0 = datetime(2026, 12, 10, 12, tzinfo=UTC)
RPM = RPM_PLUMBING_COMMITTEE.name
THROTTLE = THROTTLE_PLUMBING_COMMITTEE.name
#: ``data/bindings.yaml`` raw-count scales: ECM_RPM raw / 8; the throttle
#: target byte x 0.01341 + 0.684 V.
RPM_COUNTS_PER_RPM = 8.0
TARGET_SCALE, TARGET_OFFSET = 0.01341, 0.684


@pytest.fixture(scope="module")
def profile() -> CommitteeProfile:
    return load_committee_profile(XTERRA_COMMITTEES)


def _frame(n: int, ecm_rpm: np.ndarray, obd_rpm: np.ndarray, **extra: np.ndarray) -> pd.DataFrame:
    """A 1 Hz frame in stored units: broadcast members as raw counts (the
    evaluator scales them), every channel arrived on every tick."""
    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range(T0, periods=n, freq="s"),
            "decoded:ECM_RPM": np.round(ecm_rpm * RPM_COUNTS_PER_RPM),
            "obd:RPM": obd_rpm,
            **extra,
        }
    )
    for column in [c for c in frame.columns if c != "timestamp"]:
        frame[f"{column}__arrived"] = True
    return frame


def test_the_profile_carries_the_measured_relations_and_conditions(profile) -> None:  # type: ignore[no-untyped-def]
    rpm = profile.committees[RPM]
    assert rpm.reference == "decoded:ECM_RPM"
    assert [(r.member, r.ratio, r.offset) for r in rpm.relations] == [("obd:RPM", 1.0, 0.0)]
    assert rpm.tolerance.kind == "relative"
    assert {c.channel for c in rpm.tolerance.conditions} == {"decoded:ECM_RPM", ECM_RPM_RATE}

    throttle = profile.committees[THROTTLE]
    assert throttle.reference == "decoded:ECM_THROTTLE_SENSOR_V"
    ((member, ratio, offset),) = [(r.member, r.ratio, r.offset) for r in throttle.relations]
    assert (member, ratio, offset) == ("obd:THROTTLE_POS", 24.62, -13.47)
    assert throttle.tolerance.kind == "absolute"
    assert ECM_THROTTLE_TARGET_RATE in {c.channel for c in throttle.tolerance.conditions}
    # Neither steadiness gate reads the PID: a PID fault cannot gate itself out.
    for spec in (rpm, throttle):
        assert not {c.channel for c in spec.tolerance.conditions} & {
            "obd:RPM",
            "obd:THROTTLE_POS",
        }


def test_the_flags_say_plumbing_not_sensor() -> None:
    assert "plumbing" in RPM_PLUMBING_COMMITTEE.departure_means
    assert "not a sensor fault" in RPM_PLUMBING_COMMITTEE.departure_means
    # The throttle byte is the ECM's target, not a second sensor.
    assert "target" in THROTTLE_PLUMBING_COMMITTEE.departure_means


def test_the_ground_truth_slice_is_silent_with_real_verdicts(profile) -> None:  # type: ignore[no-untyped-def]
    """The committed 08-03 slice, through the replay path: real verdicts on
    both committees and no event (its source drive is a fit drive, so this
    is a regression pin; held-out silence is recorded in the profile)."""
    from src.config import CanaryConfig
    from src.preprocessing.loader import resample_and_segment

    frame = resample_and_segment([GROUND_TRUTH_SLICE], CanaryConfig.from_yaml(EXAMPLE_YAML))
    result = evaluate_committee_frame(frame, profile)
    assert [f for f in result.flags if f.committee in (RPM, THROTTLE)] == []
    for name, minimum in ((RPM, 100), (THROTTLE, 50)):
        counts = result.counts[name]
        assert counts.get("agree", 0) >= minimum, (name, counts)
        assert counts.get("agree", 0) > 20 * counts.get("disagree", 0), (name, counts)
        # The steadiness gate is what holds a rev's skew back.
        assert counts.get("no_verdict:condition", 0) > 0


def test_a_scaled_rpm_pid_at_idle_fires_and_names_plumbing(profile) -> None:  # type: ignore[no-untyped-def]
    n = 60
    ecm = np.full(n, 700.0)
    obd = ecm.copy()
    obd[20:45] *= 1.25  # in range, in slew at idle: plausibility cannot see it
    result = evaluate_committee_frame(_frame(n, ecm, obd), profile)
    (flag,) = [f for f in result.flags if f.committee == RPM]
    assert flag.member == "obd:RPM" and flag.reference == "decoded:ECM_RPM"
    assert flag.departure == pytest.approx(0.25)
    assert 10 <= flag.detected_at - flag.started_at <= 12
    assert "means plumbing" in flag.text
    assert flag.to_dict()["departure_means"] == RPM_PLUMBING_COMMITTEE.departure_means


def test_a_stuck_rpm_pid_at_cruise_fires_once_the_engine_speed_moves(profile) -> None:  # type: ignore[no-untyped-def]
    """Stuck-at-cruise (the decision gave it to the committees): a slow climb
    of 20 rpm/s stays under the steadiness gate, the PID holds its last
    value, and the departure grows past the tolerance."""
    n = 80
    ecm = 2000.0 + 20.0 * np.clip(np.arange(n) - 10, 0, None)
    obd = ecm.copy()
    obd[10:] = obd[10]
    result = evaluate_committee_frame(_frame(n, ecm, obd), profile)
    flags = [f for f in result.flags if f.committee == RPM]
    assert len(flags) == 1
    assert flags[0].departure < -0.10


def test_tick_skew_while_revving_is_no_verdict_not_disagreement(profile) -> None:  # type: ignore[no-untyped-def]
    """A rev between ticks: the PID's last answer sits up to a second behind
    the broadcast's last frame. With the broadcast moving 200 rpm/s the
    departure is skew, and the condition withholds the verdict."""
    n = 40
    ecm = 1000.0 + 200.0 * np.arange(n)
    obd = ecm - 200.0  # one tick of lag: 10-17 % low
    result = evaluate_committee_frame(_frame(n, ecm, obd), profile)
    counts = result.counts[RPM]
    assert [f for f in result.flags if f.committee == RPM] == []
    assert counts.get("disagree", 0) == 0
    assert counts.get("no_verdict:condition", 0) >= n - 2


def test_a_pid_spike_cannot_gate_itself_out() -> None:
    n = 10
    ecm = np.full(n, 700.0)
    obd = ecm.copy()
    obd[5] = 5_187.5
    out = append_committee_member_transforms(_frame(n, ecm, obd))
    assert out[ECM_RPM_RATE].iloc[1:].abs().max() == 0.0


def _throttle_frame(n: int, target_counts: np.ndarray, pid: np.ndarray) -> pd.DataFrame:
    return _frame(
        n,
        np.full(n, 700.0),
        np.full(n, 700.0),
        **{"decoded:ECM_THROTTLE_SENSOR_V": target_counts, "obd:THROTTLE_POS": pid},
    )


def test_throttle_idle_agrees_and_a_stuck_plate_reading_fires(profile) -> None:  # type: ignore[no-untyped-def]
    """At idle the target byte is 0 and the PID reads the idle-air opening
    (a few percent), which the relation predicts within tolerance; the PID
    stuck at a cruise opening while the target sits at idle departs by ~26
    percentage points and fires."""
    n = 60
    target = np.zeros(n)
    pid = np.full(n, 4.3)
    pid[20:45] = 29.8
    result = evaluate_committee_frame(_throttle_frame(n, target, pid), profile)
    (flag,) = [f for f in result.flags if f.committee == THROTTLE]
    expected = 24.62 * TARGET_OFFSET - 13.47
    assert flag.expected == pytest.approx(expected)
    assert flag.departure == pytest.approx(29.8 - expected)
    assert "plate not following its target" in flag.text
    counts = result.counts[THROTTLE]
    assert counts.get("agree", 0) >= 30


def test_throttle_off_idle_follows_the_measured_line(profile) -> None:  # type: ignore[no-untyped-def]
    n = 30
    counts = np.full(n, 100.0)  # 2.025 V target
    volts = counts * TARGET_SCALE + TARGET_OFFSET
    pid = 24.62 * volts - 13.47 + 1.5
    result = evaluate_committee_frame(_throttle_frame(n, counts, pid), profile)
    assert [f for f in result.flags if f.committee == THROTTLE] == []
    assert result.counts[THROTTLE].get("agree", 0) >= n - 2


def test_only_the_rpm_committee_has_a_spread_residual() -> None:
    """Percent minus volts is not a quantity: the throttle committee emits no
    spread column; the RPM one does, in rpm."""
    n = 5
    frame = _throttle_frame(n, np.zeros(n), np.full(n, 4.0))
    frame["obd:RPM"] = 690.0
    out = append_committee_residuals(frame)
    assert THROTTLE_PLUMBING_COMMITTEE.output not in out.columns
    assert out[RPM_PLUMBING_COMMITTEE.output].dropna().eq(10.0).all()


def test_trailing_rate_uses_real_elapsed_time_and_refuses_holes() -> None:
    stamps = pd.Series(
        pd.to_datetime([T0 + pd.Timedelta(seconds=s) for s in (0, 1, 2, 3, 7, 8)], utc=True)
    )
    values = pd.Series([0.0, 50.0, 100.0, 150.0, 350.0, 400.0])
    rate = trailing_rate(values, stamps)
    assert RATE_SPAN_SECONDS == 1.0
    assert np.isnan(rate.iloc[0])
    assert rate.iloc[1:4].tolist() == [50.0, 50.0, 50.0]
    assert np.isnan(rate.iloc[4])  # 4 s hole: not a rate
    assert rate.iloc[5] == 50.0
