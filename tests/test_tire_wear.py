"""Tire wear from GPS: the per-drive rolling circumference and its trend."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.analysis.rolling_circumference import (
    GPS_DELAY_RANGE_S,
    METHOD_VERSION,
    MIN_PAIRS,
    is_current,
    measure_rolling_circumference,
)
from src.config import CanaryConfig
from src.control.tires import tire_status
from src.storage.parquet_writer import write_records_to_parquet
from src.telemetry import TelemetryRecord
from src.vehicle.gnss_receivers import GNSS_RECEIVERS_FILENAME, GnssReceiver
from src.vehicle.vehicle_ledger import TireRecord, VehicleLedgerStore
from tests.app import auth_headers

GEARS = (4.368, 2.518, 1.743, 1.283, 1.0, 0.769)
FD = 4.08
T0 = 1_790_000_000.0


def _rpm(kph: float, gear: int, circumference: float) -> float:
    return kph * 1000.0 / 60.0 / circumference * GEARS[gear - 1] * FD


def _drive(tmp_path: Path, name: str, *, circumference: float, seconds: int = 240) -> Path:
    """A drive: steady 5th-gear cruise, a clutch-in coast and a shift to 4th."""
    records: list[TelemetryRecord] = []
    for i in range(seconds):
        t = T0 + i
        if i < seconds // 2:  # steady cruise at 90 km/h in 5th
            kph, rpm = 90.0, _rpm(90.0, 5, circumference)
        elif i < seconds // 2 + 30:  # coasting, clutch in: rpm falls to idle
            kph, rpm = 90.0 - 0.5 * (i - seconds // 2), 800.0
        else:  # steady 4th at 70 km/h
            kph, rpm = 70.0, _rpm(70.0, 4, circumference)
        records.append(TelemetryRecord.obd(t, "RPM", rpm, "rpm"))
        records.append(TelemetryRecord.gps(t, "speed", kph, "km/h"))
    session = tmp_path / name
    write_records_to_parquet(records, session, max_rows=100_000)
    return session


def _measure(session: Path, **kwargs: float | GnssReceiver | None) -> dict:  # type: ignore[type-arg]
    return measure_rolling_circumference(
        session,
        rpm_channels=["decoded:ECM_RPM", "obd:RPM"],
        gearbox_ratios=GEARS,
        final_drive=FD,
        **kwargs,  # type: ignore[arg-type]
    ).to_dict()


def test_a_drive_gives_its_tires_rolling_circumference(tmp_path: Path) -> None:
    result = _measure(_drive(tmp_path, "2026-10-01T120000", circumference=2.559), prior_m=2.6)
    assert result["available"] is True
    assert result["median_m"] == pytest.approx(2.559, rel=1e-4)
    # The first listed rpm source is absent here; the next one is used.
    assert result["rpm_channel"] == "obd:RPM"
    # Cruise in 5th and 4th both count; the clutch-in coast never does.
    assert set(result["gears"]) == {"4", "5"}
    assert result["n_pairs"] >= MIN_PAIRS
    assert result["speed_kph"][0] >= 40.0


def test_too_little_steady_cruise_is_refused_by_name(tmp_path: Path) -> None:
    result = _measure(_drive(tmp_path, "2026-10-01T120000", circumference=2.559, seconds=40))
    assert result["available"] is False
    assert result["reason"] == "too_few_steady_pairs"


def test_a_tire_far_from_the_prior_matches_no_gear(tmp_path: Path) -> None:
    """A different tire size is refused, never fitted to the wrong gear."""
    result = _measure(_drive(tmp_path, "2026-10-01T120000", circumference=2.2), prior_m=2.559)
    assert result["available"] is False
    assert "within 5% of a gear at 2.559 m" in result["detail"]


def _receiver(delay_s: float) -> GnssReceiver:
    return GnssReceiver.model_validate(
        {
            "id": "test_receiver",
            "description": "a receiver",
            "fitted_from": datetime(2026, 9, 1, tzinfo=UTC),
            "speed_delay": {
                "seconds": delay_s,
                "drive_fits_s": {"a": delay_s, "b": delay_s, "c": delay_s},
                "evidence": "stated by the test",
            },
        }
    )


def _ramping_drive(
    tmp_path: Path,
    name: str,
    *,
    gps_late_s: float,
    then_late_s: float | None = None,
    rpm_every_s: float = 0.05,
) -> Path:
    """5th gear on tires of 2.559 m, 80-100 km/h: 10 s climbs, 30 s easing back.

    The easing is slow enough to pass as steady, so a fix paired with the rpm
    at its *receipt* reads the tires small by the speed lost since. With
    ``then_late_s`` the GPS becomes that late half way through."""

    def kph(t: float) -> float:
        phase = t % 40.0
        return 80.0 + 2.0 * phase if phase < 10.0 else 100.0 - (phase - 10.0) * 2.0 / 3.0

    records = [
        TelemetryRecord.obd(
            T0 + i * rpm_every_s, "RPM", _rpm(kph(i * rpm_every_s), 5, 2.559), "rpm"
        )
        for i in range(round(240 / rpm_every_s))
    ]
    fixes = 4 * 230
    late = [gps_late_s] * (fixes // 2)
    late += [gps_late_s if then_late_s is None else then_late_s] * (fixes // 2)
    records += [
        TelemetryRecord.gps(T0 + 5 + 0.25 * i, "speed", kph(5 + 0.25 * i - late[i]), "km/h")
        for i in range(fixes)
    ]
    session = tmp_path / name
    write_records_to_parquet(records, session, max_rows=100_000)
    return session


@pytest.mark.parametrize("late_s", [0.0, 0.45, 1.6])
def test_a_late_gps_speed_does_not_change_the_tires(tmp_path: Path, late_s: float) -> None:
    """M01.11: the drive's own GPS delay is found and taken off. Paired at its
    receipt, 1.6 s late reads these 2.559 m tires 1.2 % large (that is 5 mm of
    tread)."""
    session = _ramping_drive(tmp_path, "2026-10-01T120000", gps_late_s=late_s)
    result = _measure(session, prior_m=2.6)
    assert result["gps_delay_s"] == pytest.approx(late_s, abs=1e-6)
    assert (result["gps_delay_basis"], result["gps_receiver"]) == ("drive_fit", None)
    assert result["median_m"] == pytest.approx(2.559, rel=1e-4)
    assert result["tractive_force_controlled"] is False


def test_a_gps_delay_past_the_search_is_refused_by_name(tmp_path: Path) -> None:
    session = _ramping_drive(tmp_path, "2026-10-01T120000", gps_late_s=GPS_DELAY_RANGE_S[1] + 1.0)
    result = _measure(session, prior_m=2.6)
    assert (result["available"], result["reason"]) == (False, "gps_delay_unresolved")


def test_a_delay_that_steps_mid_drive_is_refused_without_a_receiver(tmp_path: Path) -> None:
    """One fit over the drive finds a delay well inside the search; only the
    halves show there is no one delay to take off."""
    session = _ramping_drive(tmp_path, "2026-10-01T120000", gps_late_s=0.45, then_late_s=2.45)
    result = _measure(session, prior_m=2.6)
    assert (result["available"], result["reason"]) == (False, "gps_delay_unresolved")
    assert result["gps_delay_fit"]["halves_s"] == pytest.approx([0.45, 2.45], abs=0.051)
    assert result["gps_delay_fit"]["halves_agree"] is False


def test_a_declared_receivers_delay_stands_when_the_drive_is_ambiguous(tmp_path: Path) -> None:
    """`_capture-tuning-2026-11-12T034249`: halves of 0.45 and 2.25 s on a 0.5 s
    receiver. The declared delay is used, and the drive's own fit is reported
    beside it, never acted on."""
    session = _ramping_drive(tmp_path, "2026-10-01T120000", gps_late_s=0.45, then_late_s=2.25)
    result = _measure(session, prior_m=2.6, receiver=_receiver(0.5))
    assert result["available"] is True
    assert (result["gps_delay_s"], result["gps_delay_basis"]) == (0.5, "receiver")
    assert result["gps_receiver"] == "test_receiver"
    own = result["gps_delay_fit"]
    assert own["halves_s"] == pytest.approx([0.45, 2.25], abs=0.051)
    assert own["halves_agree"] is False
    assert own["minus_declared_s"] == pytest.approx(own["delay_s"] - 0.5)


def test_a_declared_delay_is_what_gets_taken_off(tmp_path: Path) -> None:
    """Not the drive's own 1.6 s: declared 1.6 s reads the tires right, and a
    wrong declaration reads them wrong and shows as a disagreement."""
    session = _ramping_drive(tmp_path, "2026-10-01T120000", gps_late_s=1.6)
    right = _measure(session, prior_m=2.6, receiver=_receiver(1.6))
    wrong = _measure(session, prior_m=2.6, receiver=_receiver(0.0))
    assert right["median_m"] == pytest.approx(2.559, rel=1e-4)
    assert right["gps_delay_fit"]["minus_declared_s"] == pytest.approx(0.0)
    assert abs(wrong["median_m"] / 2.559 - 1.0) > 0.005
    assert wrong["gps_delay_fit"]["minus_declared_s"] == pytest.approx(1.6)


def _cruise(tmp_path: Path, seed: int, *, wander_kph: float) -> Path:
    """Fifteen minutes of cruise control: speed wanders ``wander_kph`` (σ) about 95, the
    GPS is 0.15 km/h noisy and 1.6 s late, and rpm is stored in 12.5 rpm steps."""
    rng = np.random.default_rng(seed)
    t = np.arange(0.0, 900.0, 0.1)
    wander = np.convolve(rng.normal(0.0, 1.0, len(t)), np.ones(300) / 300, "same")
    kph = 95.0 + wander_kph * wander / wander.std()
    turned = _rpm(1.0, 5, 2.559) * kph + rng.normal(0.0, 0.3, len(t))
    records = [
        TelemetryRecord.obd(T0 + s, "RPM", float(round(r / 12.5) * 12.5), "rpm")
        for s, r in zip(t, turned, strict=True)
    ]
    records += [
        TelemetryRecord.gps(
            T0 + s + 1.6, "speed", float(np.interp(s, t, kph) + rng.normal(0.0, 0.15)), "km/h"
        )
        for s in np.arange(5.0, 890.0)
    ]
    session = tmp_path / f"2026-10-0{seed + 1}T120000"
    write_records_to_parquet(records, session, max_rows=100_000)
    return session


def test_a_noisy_near_constant_cruise_is_not_passed_off_as_a_fit(tmp_path: Path) -> None:
    """Such a drive cannot tell its delay (the best fit is noise, often over
    1 s off), so it is never passed off as a fit: the result says the delay was
    immaterial, each half's giving the same tires."""
    results = [_measure(_cruise(tmp_path, seed, wander_kph=0.1), prior_m=2.6) for seed in range(4)]
    far_off = [r for r in results if r["available"] and abs(r["gps_delay_s"] - 1.6) > 1.0]
    assert far_off
    assert {r["gps_delay_basis"] for r in far_off} == {"immaterial"}
    for r in results:
        if r["available"]:
            assert r["median_m"] == pytest.approx(2.559, rel=5e-4)
        else:
            assert r["reason"] == "gps_delay_unresolved"


def test_an_unmoving_rpm_is_not_a_fitted_delay_of_zero(tmp_path: Path) -> None:
    """Both halves give 0 because every delay scores alike, not because they agree."""
    result = _measure(_cruise(tmp_path, 0, wander_kph=0.05), prior_m=2.6)
    assert result["gps_delay_fit"]["halves_s"] == [0.0, 0.0]
    assert result["gps_delay_fit"]["tells_delays_apart"] is False
    assert result["gps_delay_basis"] == "immaterial"


def test_a_drive_with_no_usable_fix_has_its_own_reason(tmp_path: Path) -> None:
    """rpm every 3 s is never unbroken around a fix. That is not a delay the
    drive disagrees on; and a declared receiver does not need the fit."""
    session = _ramping_drive(tmp_path, "2026-10-01T120000", gps_late_s=0.45, rpm_every_s=3.0)
    result = _measure(session, prior_m=2.6)
    assert (result["available"], result["reason"]) == (False, "gps_delay_too_few_fixes")
    assert result["gps_delay_fit"]["usable_fixes"] == 0
    declared = _measure(session, prior_m=2.6, receiver=_receiver(0.45))
    assert declared["reason"] != "gps_delay_too_few_fixes"


def test_a_drive_is_measured_at_the_delay_of_the_receiver_fitted_that_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``measure_session`` finds the receiver by the session's own start time."""
    from src.analysis.rolling_circumference import declared_receiver, measure_session
    from tests.configs import isolated_config

    config = isolated_config(tmp_path)
    config.vehicle.parameters = config.vehicle.parameters.model_copy(
        update={
            "gearbox_ratios": list(GEARS),
            "final_drive": FD,
            "tire_loaded_circumference_m": 2.559,
        }
    )
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setattr("src.vehicle.profiles.profile_dir", lambda _config: profile)
    (profile / GNSS_RECEIVERS_FILENAME).write_text(
        json.dumps({"schema_version": 1, "receivers": [_receiver(1.6).model_dump(mode="json")]})
    )
    for name, expected in (
        ("_capture-tuning-2026-10-01T120000", (1.6, "receiver", "test_receiver")),
        ("2026-08-01T120000", (0.45, "drive_fit", None)),
    ):
        late_s = expected[0]
        session = _ramping_drive(tmp_path, name, gps_late_s=late_s)
        result = measure_session(session, config)
        assert (
            result["gps_delay_s"],
            result["gps_delay_basis"],
            result["gps_receiver"],
        ) == expected
        assert result["median_m"] == pytest.approx(2.559, rel=1e-4)
    assert declared_receiver(tmp_path / "not-a-session", config) is None


def test_a_changed_declaration_makes_a_sidecar_stale() -> None:
    block = {"method_version": METHOD_VERSION, "gps_receiver": None, "gps_delay_s": 0.4}
    assert is_current(block, None)
    assert not is_current(block, _receiver(0.5))
    declared = {**block, "gps_receiver": "test_receiver", "gps_delay_s": 0.5}
    assert is_current(declared, _receiver(0.5))
    assert not is_current(declared, _receiver(0.45))
    assert not is_current(declared, None)
    assert not is_current({**declared, "method_version": METHOD_VERSION - 1}, _receiver(0.5))
    assert not is_current(None, None)


@pytest.mark.parametrize(
    ("late_s", "contradicts"), [(0.5, False), (2.5, True), (5.0, True)], ids=["as", "off", "end"]
)
def test_a_wrong_declared_delay_is_named(tmp_path: Path, late_s: float, contradicts: bool) -> None:
    """The declared delay is used whatever the drive says, so a wrong one has to
    show: at 5 s late the fit stops at the end of its search and read as null."""
    storage = tmp_path / "sessions"
    session = _ramping_drive(storage, "2026-10-01T120000", gps_late_s=late_s)
    result = _measure(session, prior_m=2.6, receiver=_receiver(0.5))
    assert result["available"]
    fit = result["gps_delay_fit"]
    assert fit["contradicts_declared"] is contradicts
    assert (fit["minus_declared_s"] > 1.0) is contradicts
    (session / "rolling_circumference.json").write_text(json.dumps(result))
    caveats = tire_status(storage, _ledger(tmp_path))["caveats"]
    assert any("far from the one declared" in c for c in caveats) is contradicts


def test_drives_of_an_older_method_are_named_not_trended(tmp_path: Path) -> None:
    storage = tmp_path / "sessions"
    _measured(storage, "2026-10-02T120000", 2.559)
    _measured(storage, "2026-10-01T120000", 2.54)
    old = storage / "2026-10-01T120000" / "rolling_circumference.json"
    old.write_text(json.dumps({**json.loads(old.read_text()), "method_version": 1}))
    status = tire_status(storage, _ledger(tmp_path))
    assert [d["session"] for d in status["drives"]] == ["2026-10-02T120000"]
    assert status["current"]["circumference_m"] == pytest.approx(2.559)
    assert any("1 drive(s) measured by an older method" in c for c in status["caveats"])


def test_drives_measured_before_their_receivers_delay_changed_are_named(tmp_path: Path) -> None:
    storage = tmp_path / "sessions"
    for day, delay_s in ((1, 0.45), (2, 0.5), (3, 0.5)):
        _measured(storage, f"2026-10-0{day}T120000", 2.559)
        path = storage / f"2026-10-0{day}T120000" / "rolling_circumference.json"
        block = {**json.loads(path.read_text()), "gps_receiver": "hat", "gps_delay_s": delay_s}
        path.write_text(json.dumps(block))
    caveats = tire_status(storage, _ledger(tmp_path))["caveats"]
    assert any("receiver hat were measured at different delays (0.45, 0.5 s)" in c for c in caveats)
    # One delay per receiver is not a mix, and neither are drives that fitted their own.
    path = storage / "2026-10-01T120000" / "rolling_circumference.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "gps_receiver": None}))
    caveats = tire_status(storage, _ledger(tmp_path))["caveats"]
    assert not any("different delays" in c for c in caveats)


def test_a_gauge_reading_needs_a_depth() -> None:
    with pytest.raises(ValidationError, match="tread_depth_mm"):
        TireRecord(action="tread_measured")
    assert TireRecord(action="rotated").tread_depth_mm is None


NO_SE = object()


def _measured(storage: Path, session: str, circumference: float, *, se_pct: object = 0.03) -> None:
    """A drive's sidecar; ``se_pct=NO_SE`` leaves the field out altogether."""
    session_dir = storage / session
    session_dir.mkdir(parents=True)
    block: dict[str, object] = {
        "available": True,
        "method_version": METHOD_VERSION,
        "rpm_channel": "obd:RPM",
        "median_m": circumference,
        "n_pairs": 500,
    }
    if se_pct is not NO_SE:
        block["se_pct"] = se_pct
    (session_dir / "rolling_circumference.json").write_text(json.dumps(block))


def _ledger(tmp_path: Path) -> VehicleLedgerStore:
    return VehicleLedgerStore(tmp_path / "ledger.jsonl")


MM = 2 * math.pi / 1000.0  # metres of circumference per mm of tread


def test_without_a_gauge_reading_there_is_a_circumference_and_no_depth(tmp_path: Path) -> None:
    storage = tmp_path / "sessions"
    for day in range(1, 6):
        _measured(storage, f"2026-10-0{day}T120000", 2.559)
    status = tire_status(storage, _ledger(tmp_path))
    assert status["current"]["circumference_m"] == pytest.approx(2.559)
    assert status["estimate"] is None
    assert "no gauge reading" in status["caveats"][0]


def test_a_gauge_reading_turns_circumference_into_tread_depth(tmp_path: Path) -> None:
    storage = tmp_path / "sessions"
    # Five drives around the 10 mm gauge reading, then the tire loses 1.5 mm.
    for day in range(1, 6):
        _measured(storage, f"2026-10-0{day}T120000", 2.559)
    for day in range(10, 20):
        _measured(storage, f"2026-10-{day}T120000", 2.559 - 1.5 * MM)
    ledger = _ledger(tmp_path)
    ledger.record(
        occurred_at=date(2026, 10, 3),
        kind="maintenance",
        title="tread gauge",
        tires=TireRecord(action="tread_measured", tread_depth_mm=10.0),
    )
    status = tire_status(storage, ledger)
    assert status["baseline"]["status"] == "fixed"
    assert status["estimate"]["worn_since_baseline_mm"] == pytest.approx(1.5, abs=0.01)
    assert status["estimate"]["tread_depth_mm"] == pytest.approx(8.5, abs=0.01)
    assert status["estimate"]["uncertainty_mm"] > 0


def test_before_any_drive_since_the_reading_the_estimate_is_the_reading(
    tmp_path: Path,
) -> None:
    """The latest drives are the ones that fixed the baseline: their spread is
    not wear (2026-10-04, a reading 13 days after the last drive read 0.23 mm
    "worn")."""
    storage = tmp_path / "sessions"
    spread = (2.556, 2.561, 2.558, 2.563, 2.555, 2.560, 2.557, 2.559, 2.562)
    for day, c in enumerate(spread, start=1):
        _measured(storage, f"2026-09-0{day}T120000", c)
    ledger = _ledger(tmp_path)
    ledger.record(
        occurred_at=date(2026, 9, 20),
        kind="maintenance",
        title="gauge",
        tires=TireRecord(action="tread_measured", tread_depth_mm=12.0),
    )
    status = tire_status(storage, ledger)
    assert status["baseline"]["status"] == "fixed"
    assert status["estimate"]["tread_depth_mm"] == 12.0
    assert status["estimate"]["worn_since_baseline_mm"] == 0.0
    assert status["estimate"]["drives_since_reading"] == 0
    assert any("no measured drive since the gauge reading" in c for c in status["caveats"])


def test_a_rotation_restarts_the_series_and_retires_the_old_reading(tmp_path: Path) -> None:
    storage = tmp_path / "sessions"
    _measured(storage, "2026-10-01T120000", 2.540)
    _measured(storage, "2026-10-12T120000", 2.559)
    ledger = _ledger(tmp_path)
    ledger.record(
        occurred_at=date(2026, 10, 1),
        kind="maintenance",
        title="gauge",
        tires=TireRecord(action="tread_measured", tread_depth_mm=10.0),
    )
    ledger.record(
        occurred_at=date(2026, 10, 10),
        kind="maintenance",
        title="rotation",
        tires=TireRecord(action="rotated"),
    )
    status = tire_status(storage, ledger)
    assert status["series_start"] == "2026-10-10"
    assert [d["session"] for d in status["drives"]] == ["2026-10-12T120000"]
    assert status["estimate"] is None


def test_a_pressure_change_since_the_baseline_is_named(tmp_path: Path) -> None:
    storage = tmp_path / "sessions"
    for day in range(1, 8):
        _measured(storage, f"2026-10-0{day}T120000", 2.559)
    ledger = _ledger(tmp_path)
    ledger.record(
        occurred_at=date(2026, 10, 2),
        kind="maintenance",
        title="gauge",
        tires=TireRecord(action="tread_measured", tread_depth_mm=10.0),
    )
    ledger.record(
        occurred_at=date(2026, 10, 5),
        kind="maintenance",
        title="aired up",
        tires=TireRecord(action="pressure_changed", pressure_psi=40.0),
    )
    status = tire_status(storage, ledger)
    assert status["estimate"] is not None
    assert any("pressure changed" in c for c in status["caveats"])


# -- D03.35 b: drives weighted by 1/(SE^2 + tau^2), never equally ----------------------------------


def _se_m(c: float, se_pct: float) -> float:
    return c * se_pct / 100.0


def test_drives_are_weighted_by_inverse_variance(tmp_path: Path) -> None:
    """Two drives are too few to say how far drives differ, so the stated 0.15 %
    is added to each SE: variances 0.05^2 + 0.15^2 and 0.10^2 + 0.15^2 weigh 13 : 10."""
    storage = tmp_path / "sessions"
    _measured(storage, "2026-10-01T120000", 2.550, se_pct=0.05)
    _measured(storage, "2026-10-02T120000", 2.560, se_pct=0.10)
    status = tire_status(storage, _ledger(tmp_path))
    assert status["current"]["circumference_m"] == pytest.approx(2.550 + 0.010 * 10 / 23, abs=2e-5)
    assert status["current"]["weighting"] == "inverse_variance"
    # (Both terms are proportional to the circumference, so near enough.)
    assert status["current"]["effective_drives"] == pytest.approx(23**2 / 269, abs=0.01)
    assert status["current"]["between_drives_pct"] == 0.15


def _ten_drives_one_at_10_hz(storage: Path, *, off_m: float, se_pct: float) -> dict:  # type: ignore[type-arg]
    """Nine ordinary drives about 2.559 m, and one ``off_m`` away whose thousands
    of 0.1 s fixes claim an SE of 0.007 % (`2026-11-08T201601`)."""
    for day, d in enumerate((-4, 3, -2, 5, 0, -5, 2, 4, -3), start=1):
        _measured(storage, f"2026-10-0{day}T120000", 2.559 + d / 1000.0, se_pct=se_pct)
    _measured(storage, "2026-10-10T120000", 2.559 + off_m, se_pct=0.007)
    current: dict = tire_status(storage, _ledger(storage.parent))["current"]  # type: ignore[type-arg]
    return current


@pytest.mark.parametrize("se_pct", [0.05, 0.3], ids=["precise-others", "noisy-others"])
def test_one_10_hz_drive_cannot_outweigh_the_rest(tmp_path: Path, se_pct: float) -> None:
    """D03.35: weighted by 1/SE^2 alone the odd drive was the trend (within 1 mm
    of itself). It may count as one drive of ten, however small its SE."""
    current = _ten_drives_one_at_10_hz(tmp_path / "sessions", off_m=-0.027, se_pct=se_pct)
    moved_m = 2.559 - current["circumference_m"]
    assert 0.0 < moved_m < 2 * 0.027 / 10
    assert current["effective_drives"] > 7


def test_equal_standard_errors_weigh_drives_equally(tmp_path: Path) -> None:
    storage = tmp_path / "sessions"
    values = (2.556, 2.561, 2.558, 2.563, 2.555, 2.560)
    for day, c in enumerate(values, start=1):
        _measured(storage, f"2026-10-0{day}T120000", c)
    current = tire_status(storage, _ledger(tmp_path))["current"]
    # 2.5588 would be the mean of the six; equal SE (as a fraction of C) differ by <0.3 %.
    assert current["circumference_m"] == pytest.approx(sum(values) / 6, abs=2e-5)
    assert current["effective_drives"] == pytest.approx(6.0, abs=0.01)


def test_one_noisy_drive_no_longer_drags_the_trend(tmp_path: Path) -> None:
    """Two measured drives: the equal-weight median was their midpoint, so a
    noisy drive (SE 1.5 %, +1.6 %) dragged it by 20 mm. Weighted, it moves it
    under 0.5 mm."""
    storage = tmp_path / "sessions"
    _measured(storage, "2026-10-01T120000", 2.559, se_pct=0.03)
    _measured(storage, "2026-10-02T120000", 2.600, se_pct=1.5)
    current = tire_status(storage, _ledger(tmp_path))["current"]
    equal_weight_median = (2.559 + 2.600) / 2
    assert abs(current["circumference_m"] - 2.559) < 5e-4
    assert abs(equal_weight_median - 2.559) > 0.02
    assert current["effective_drives"] == pytest.approx(1.0, abs=0.03)


def test_noisy_drives_cannot_pull_a_median_of_ten(tmp_path: Path) -> None:
    """Five precise drives at 2.559 and five noisy ones at 2.570: the
    equal-weight median of the ten is 2.5645, the weighted trend stays on the
    drives that are known."""
    storage = tmp_path / "sessions"
    for day in range(1, 6):
        _measured(storage, f"2026-10-0{day}T120000", 2.559, se_pct=0.03)
    for day in range(6, 10):
        _measured(storage, f"2026-10-0{day}T120000", 2.570, se_pct=1.0)
    _measured(storage, "2026-10-10T120000", 2.570, se_pct=1.0)
    current = tire_status(storage, _ledger(tmp_path))["current"]
    assert current["drives"] == 10
    assert current["circumference_m"] == pytest.approx(2.559, abs=2e-4)


def test_the_uncertainty_keeps_the_drive_to_drive_scatter(tmp_path: Path) -> None:
    """A weighted trend whose drives each claim a tiny SE is still no better
    than the drives agree: the uncertainty never drops below the scatter term."""
    storage = tmp_path / "sessions"
    spread = (2.540, 2.575, 2.552, 2.568, 2.545, 2.571, 2.549, 2.566)
    for day, c in enumerate(spread, start=1):
        _measured(storage, f"2026-10-0{day}T120000", c, se_pct=0.01)
    current = tire_status(storage, _ledger(tmp_path))["current"]
    within = _se_m(2.558, 0.01) / math.sqrt(len(spread))  # the weights' own error
    assert current["uncertainty_m"] > 10 * within


@pytest.mark.parametrize(
    "se_pct",
    [NO_SE, None, 0, 0.0, -0.05, float("nan"), float("inf"), "0.03", True],
    ids=["missing", "null", "zero", "zero-float", "negative", "nan", "inf", "string", "bool"],
)
def test_a_drive_with_no_usable_se_is_refused_by_name_never_weighted_equally(
    tmp_path: Path, se_pct: object
) -> None:
    storage = tmp_path / "sessions"
    for day in range(1, 4):
        _measured(storage, f"2026-10-0{day}T120000", 2.559, se_pct=0.03)
    # A wildly off drive: given an equal weight it would move the trend by 10 mm.
    _measured(storage, "2026-10-04T120000", 2.659, se_pct=se_pct)
    status = tire_status(storage, _ledger(tmp_path))
    assert status["refused_drives"] == [
        {
            "session": "2026-10-04T120000",
            "started_at": status["refused_drives"][0]["started_at"],
            "circumference_m": 2.659,
            "reason": "no_usable_se",
            "se_pct": status["refused_drives"][0]["se_pct"],
        }
    ]
    assert [d["session"] for d in status["drives"]] == [
        "2026-10-01T120000",
        "2026-10-02T120000",
        "2026-10-03T120000",
    ]
    assert status["current"]["drives"] == 3
    assert status["current"]["circumference_m"] == pytest.approx(2.559)
    assert any("no_usable_se" in c and "2026-10-04T120000" in c for c in status["caveats"])


def test_when_every_drive_lacks_an_se_there_is_no_trend_and_the_refusal_says_why(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "sessions"
    for day in range(1, 4):
        _measured(storage, f"2026-10-0{day}T120000", 2.559, se_pct=NO_SE)
    status = tire_status(storage, _ledger(tmp_path))
    assert status["current"] is None
    assert len(status["refused_drives"]) == 3
    assert any("no_usable_se" in c for c in status["caveats"])
    assert any("no drive since the series start" in c for c in status["caveats"])


def test_the_drives_since_the_gauge_reading_are_weighted_too(tmp_path: Path) -> None:
    """The wear is the baseline minus the drives since, both weighted: a noisy
    drive after the reading cannot fake or hide wear (as an equal, the +10 mm one
    would hide all of it)."""
    storage = tmp_path / "sessions"
    for day in range(1, 6):
        _measured(storage, f"2026-10-0{day}T120000", 2.559)
    _measured(storage, "2026-10-12T120000", 2.559 - 1.5 * MM, se_pct=0.03)
    _measured(storage, "2026-10-13T120000", 2.559 + 10 * MM, se_pct=2.0)  # noisy, +10 mm
    ledger = _ledger(tmp_path)
    ledger.record(
        occurred_at=date(2026, 10, 5),
        kind="maintenance",
        title="tread gauge",
        tires=TireRecord(action="tread_measured", tread_depth_mm=10.0),
    )
    estimate = tire_status(storage, ledger)["estimate"]
    assert estimate["drives_since_reading"] == 2
    assert estimate["worn_since_baseline_mm"] == pytest.approx(1.5, abs=0.15)


def test_the_tires_route_serves_the_trend(tmp_path: Path) -> None:
    from src.dashboard.api import create_app
    from tests.configs import isolated_config

    config = isolated_config(tmp_path)
    for day in range(1, 4):
        _measured(config.collection.storage_path, f"2026-10-0{day}T120000", 2.559)
    app = create_app(
        config,
        anomalies_dir=tmp_path / "anomalies",
        control_token="secret",
        vehicle_ledger_store=_ledger(tmp_path),
    )
    response = TestClient(app).get("/control/tires", headers=auth_headers())
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["drives"]) == 3
    assert body["current"]["circumference_m"] == pytest.approx(2.559)


def test_the_backfill_measures_sessions_without_a_digest_and_copies_old_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drives the digest refused are the long ones: the backfill measures
    every session, and a 2026-10-03 digest field is copied, not re-measured."""
    from scripts import backfill_rolling_circumference as backfill
    from src.storage.session_products import read_rolling_circumference

    storage = tmp_path / "sessions"
    bare = _drive(storage, "2026-10-01T120000", circumference=2.559)
    held = storage / "2026-10-02T120000"
    held.mkdir()
    old = {"available": True, "method_version": METHOD_VERSION, "median_m": 2.56}
    (held / "digest.json").write_text(json.dumps({"rolling_circumference": old}))
    (storage / "_replay-2026-10-01T120000").mkdir()
    measured: list[str] = []
    declared: list[GnssReceiver | None] = [None]

    def _measure_session(session_dir: Path, _config: object) -> dict:  # type: ignore[type-arg]
        measured.append(session_dir.name)
        return {"available": True, "method_version": METHOD_VERSION, "median_m": 2.559}

    class _Config:
        class collection:  # noqa: N801
            storage_path = storage

    monkeypatch.setattr(CanaryConfig, "from_yaml", staticmethod(lambda _p: _Config))
    monkeypatch.setattr(backfill, "scoped_config_for_tooling", lambda base, _slug: base)
    monkeypatch.setattr(backfill, "measure_session", _measure_session)
    monkeypatch.setattr(backfill, "declared_receiver", lambda *_: declared[-1])

    assert backfill.main(["--config", "unused.yaml"]) == 0
    assert measured == [bare.name]
    assert read_rolling_circumference(bare)["median_m"] == 2.559  # type: ignore[index]
    assert read_rolling_circumference(held) == old
    assert read_rolling_circumference(storage / "_replay-2026-10-01T120000") is None
    # A second run finds both current and measures nothing.
    assert backfill.main(["--config", "unused.yaml"]) == 0
    assert measured == [bare.name]
    # A receiver declared since then makes both stale, whatever their version.
    declared.append(_receiver(0.5))
    assert backfill.main(["--config", "unused.yaml"]) == 0
    assert measured == [bare.name, bare.name, held.name]
