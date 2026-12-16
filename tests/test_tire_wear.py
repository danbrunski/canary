"""Tire wear from GPS: the per-drive rolling circumference and its trend."""

from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.analysis.rolling_circumference import (
    METHOD_VERSION,
    MIN_PAIRS,
    measure_rolling_circumference,
)
from src.config import CanaryConfig
from src.control.tires import tire_status
from src.storage.parquet_writer import write_records_to_parquet
from src.telemetry import TelemetryRecord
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


def _measure(session: Path, **kwargs: float) -> dict:  # type: ignore[type-arg]
    return measure_rolling_circumference(
        session,
        rpm_channels=["decoded:ECM_RPM", "obd:RPM"],
        gearbox_ratios=GEARS,
        final_drive=FD,
        **kwargs,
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


# -- D03.35 b: drives weighted by 1/SE^2, never equally ----------------------------------


def _se_m(c: float, se_pct: float) -> float:
    return c * se_pct / 100.0


def test_drives_are_weighted_by_inverse_variance(tmp_path: Path) -> None:
    """Two drives, SE 1 : 2, weigh 4 : 1: the mean sits 1/5 of the way to the noisy one."""
    storage = tmp_path / "sessions"
    _measured(storage, "2026-10-01T120000", 2.550, se_pct=0.05)
    _measured(storage, "2026-10-02T120000", 2.560, se_pct=0.10)
    status = tire_status(storage, _ledger(tmp_path))
    assert status["current"]["circumference_m"] == pytest.approx(2.550 + 0.010 / 5, abs=1e-5)
    assert status["current"]["weighting"] == "inverse_variance"
    # Weights are 4 : 1 (SE is proportional to the circumference, so near enough).
    assert status["current"]["effective_drives"] == pytest.approx(25 / 17, rel=1e-3)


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
    noisy drive (SE 1.5 %, +1.6 %) dragged it by 20 mm. Weighted by 1/SE^2 it
    barely moves it."""
    storage = tmp_path / "sessions"
    _measured(storage, "2026-10-01T120000", 2.559, se_pct=0.03)
    _measured(storage, "2026-10-02T120000", 2.600, se_pct=1.5)
    current = tire_status(storage, _ledger(tmp_path))["current"]
    equal_weight_median = (2.559 + 2.600) / 2
    assert abs(current["circumference_m"] - 2.559) < 2e-4
    assert abs(equal_weight_median - 2.559) > 0.02
    assert current["effective_drives"] == pytest.approx(1.0, abs=0.001)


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
    drive after the reading cannot fake or hide wear."""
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
    assert estimate["worn_since_baseline_mm"] == pytest.approx(1.5, abs=0.05)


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

    def _measure_session(session_dir: Path, _config: object) -> dict:  # type: ignore[type-arg]
        measured.append(session_dir.name)
        return {"available": True, "method_version": METHOD_VERSION, "median_m": 2.559}

    class _Config:
        class collection:  # noqa: N801
            storage_path = storage

    monkeypatch.setattr(CanaryConfig, "from_yaml", staticmethod(lambda _p: _Config))
    monkeypatch.setattr(backfill, "scoped_config_for_tooling", lambda base, _slug: base)
    monkeypatch.setattr(backfill, "measure_session", _measure_session)

    assert backfill.main(["--config", "unused.yaml"]) == 0
    assert measured == [bare.name]
    assert read_rolling_circumference(bare)["median_m"] == 2.559  # type: ignore[index]
    assert read_rolling_circumference(held) == old
    assert read_rolling_circumference(storage / "_replay-2026-10-01T120000") is None
    # A second run finds both current and measures nothing.
    assert backfill.main(["--config", "unused.yaml"]) == 0
    assert measured == [bare.name]
