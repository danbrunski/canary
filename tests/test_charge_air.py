"""M02: the charge-air (TMAP) scale, its override, the analysis and its routes.

The known answers are the profile's own file
(``data/nissan-xterra-2008/charge_air_sensor.yaml``); the session is synthetic,
so each gate has exactly one reason to fire.
"""

from __future__ import annotations

import ast
import json
import math
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.analysis.charge_air import charge_air
from src.collection import tuning_profile
from src.config import CanaryConfig
from src.control import child_pool, workbench_jobs
from src.dashboard.routes import workbench as workbench_routes
from src.dashboard.routes.control import charge_air as scale_routes
from src.mcp_server.audit import MCPAuditLogger
from src.mcp_server.client import DaemonClient, DaemonError
from src.mcp_server.tools import charge_air as charge_air_tool
from src.mcp_server.write_tools import charge_air as charge_air_write_tool
from src.paths import DATA_DIR, REPO_ROOT
from src.storage.parquet_writer import write_records_to_parquet
from src.telemetry import TelemetryRecord
from src.vehicle.charge_air import (
    ChargeAirScaleError,
    ChargeAirSensor,
    MeasuredPoint,
    absolute_kpa,
    absolute_kpa_from_ratio,
    build_override,
    charge_temp_c,
    fit_line,
    load_charge_air_sensor,
    scale_payload,
)
from src.vehicle.profiles import VehicleProfile, scope_config
from src.yaml_load import load_yaml
from tests.app import TOKEN, auth_headers
from tests.app_context import bare_context
from tests.builders import scoped_config
from tests.configs import isolated_config

SENSOR_FILE = DATA_DIR / "nissan-xterra-2008" / "charge_air_sensor.yaml"
BINDINGS = DATA_DIR / "bindings.yaml"
DIDS = DATA_DIR / "dids.yaml"

#: After the file's ``valid_from`` (2026-12-26T01:28:10Z).
START = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC).timestamp()
NAME = "2026-12-27T120000"
BEFORE = datetime(2026, 11, 12, 3, 0, 0, tzinfo=UTC).timestamp()
BEFORE_NAME = "2026-11-12T030000"

SLOPE, OFFSET = 68.235, -17.294
IDLE_RATIO, BOOST_RATIO = 0.12, 0.39
BARO = 81.0


@pytest.fixture
def sensor() -> ChargeAirSensor:
    return ChargeAirSensor.model_validate(load_yaml(SENSOR_FILE.read_text()))


def _line(ratio: float) -> float:
    return SLOPE * 5 * ratio + OFFSET


def _sensor_record(t: float, channel: str, value: float, unit: str = "") -> TelemetryRecord:
    return TelemetryRecord.from_epoch(t, source="sensor", channel=channel, value=value, unit=unit)


def _obd(t: float, channel: str, value: float) -> TelemetryRecord:
    # The stored stamp is deliberately 400 ms away from when the answer
    # arrived: the join must use ``acquired_at``.
    return TelemetryRecord.obd(
        t + 0.4, channel, value, "", metadata={"acquired_at": t, "round_id": 1}
    )


def _records(
    start: float = START,
    *,
    seconds: float = 30.0,
    port: bool = True,
    baro: bool = True,
    throttle: bool = True,
    ratio: float | None = None,
) -> list[TelemetryRecord]:
    """30 s: closed throttle, one pull from 10.0 to 15.0 s, closed again."""
    out: list[TelemetryRecord] = []

    def pulling(t: float) -> bool:
        return 10.0 <= t <= 15.0

    for i in range(int(seconds * 100) if port else 0):
        t = i / 100
        value = ratio if ratio is not None else (BOOST_RATIO if pulling(t) else IDLE_RATIO)
        out.append(_sensor_record(start + t, "PORT_V1_RATIO", value))
        out.append(_sensor_record(start + t, "PORT_V1_VOLTAGE", 5 * value, "V"))
    for i in range(int(seconds * 10) if port else 0):
        out.append(_sensor_record(start + i / 10, "PORT_R1_RESISTANCE", 2500.0, "ohm"))
    for i in range(int(seconds * 4)):
        t = i / 4
        out.append(_obd(start + t, "RPM", 4500.0 if pulling(t) else 800.0))
        out.append(_obd(start + t, "MAF", 160.0 if pulling(t) else 4.0))
        out.append(_obd(start + t, "TIMING_ADVANCE", 13.0))
        if throttle:
            out.append(_obd(start + t, "THROTTLE_POS", 70.0 if pulling(t) else 10.0))
    for i in range(int(seconds)):
        if baro:
            out.append(_obd(start + i, "BAROMETRIC_PRESSURE", BARO))
        out.append(_obd(start + i, "INTAKE_TEMP", 5.0))
    return out


def _write(root: Path, name: str, records: list[TelemetryRecord]) -> Path:
    session = root / name
    write_records_to_parquet(records, session, max_rows=100_000)
    return session


def _run(
    session: Path, sensor: ChargeAirSensor, *, min_throttle: float = 60.0, **line: float
) -> dict[str, Any]:
    scale = {**scale_payload(sensor, None)["scale"], **line}
    body = charge_air(
        [session], sensor=sensor, scale=scale, registry=None, min_throttle=min_throttle
    )
    json.dumps(body, allow_nan=False)
    result: dict[str, Any] = body["sessions"][0]
    return result


# --------------------------------------------------------------------- M02.1


def test_known_answers_of_the_profile_scale(sensor: ChargeAirSensor) -> None:

    def kpa(ratio: float) -> float | None:
        return absolute_kpa_from_ratio(ratio, slope_kpa_per_v=SLOPE, offset_kpa=OFFSET)

    assert sensor.pressure.slope_kpa_per_v == SLOPE
    assert sensor.pressure.offset_kpa == OFFSET
    assert kpa(0.2835) == pytest.approx(79.43, abs=0.005)
    assert kpa(0.2893) == pytest.approx(81.41, abs=0.005)
    table = sensor.temperature.table_ohm_degc
    assert charge_temp_c(3143, table) == pytest.approx(14.5, abs=0.05)
    assert charge_temp_c(2500, table) == pytest.approx(20.0)


@pytest.mark.parametrize("volts", [0.0, 0.249, 4.801, 5.0, math.nan])
def test_a_voltage_outside_the_diagnostic_window_is_no_pressure(volts: float) -> None:
    assert absolute_kpa(volts, slope_kpa_per_v=SLOPE, offset_kpa=OFFSET) is None


def test_the_window_edges_are_readings() -> None:
    for volts in (0.25, 4.8):
        assert absolute_kpa(volts, slope_kpa_per_v=SLOPE, offset_kpa=OFFSET) is not None


@pytest.mark.parametrize("ohms", [322.0, 9398.0, 0.0, -1.0, math.inf, math.nan])
def test_a_resistance_outside_the_table_is_no_temperature(
    ohms: float, sensor: ChargeAirSensor
) -> None:
    assert charge_temp_c(ohms, sensor.temperature.table_ohm_degc) is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["pressure"].update(slope=1.0),
        lambda d: d["pressure"].update(slope_kpa_per_v=400.0),
        lambda d: d["pressure"].update(offset_kpa=math.inf),
        lambda d: d["pressure"].update(status="probably"),
        lambda d: d["temperature"]["table_ohm_degc"].reverse(),
        lambda d: d.update(valid_from="2026-12-26T01:28:10"),  # no zone
    ],
)
def test_the_schema_is_strict(mutate: Any) -> None:
    data = load_yaml(SENSOR_FILE.read_text())
    mutate(data)
    with pytest.raises(ValidationError):
        ChargeAirSensor.model_validate(data)


def test_the_loader_finds_the_profile_file_and_says_when_there_is_none(tmp_path: Path) -> None:
    assert load_charge_air_sensor(scoped_config(tmp_path)).pressure.status == "manufacturer"
    bare = scope_config(
        isolated_config(tmp_path / "bare"), VehicleProfile(slug="other", vin="", name="Other")
    )
    with pytest.raises(FileNotFoundError, match="charge_air_sensor.yaml"):
        load_charge_air_sensor(bare)


def test_only_the_charge_air_feature_reads_the_scale() -> None:
    """A provisional scale must not reach a fuel or engine-model verdict."""
    allowed = {
        "src/collection/measurement_feed.py",  # off, and says how good the scale is
        "src/analysis/charge_air.py",
        "src/control/workbench_jobs.py",
        "src/dashboard/routes/control/charge_air.py",
    }
    readers = set()
    for path in (REPO_ROOT / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            if "src.vehicle.charge_air" in names:
                readers.add(path.relative_to(REPO_ROOT).as_posix())
    assert readers == allowed


# --------------------------------------------------------------------- M02.3


def test_points_are_scaled_joined_thinned_and_pulled(
    tmp_path: Path, sensor: ChargeAirSensor
) -> None:
    result = _run(_write(tmp_path, NAME, _records()), sensor)

    assert result["available"] and result["unavailable_reason"] is None
    assert result["session"] == NAME
    assert result["baro_kpa"] == BARO
    [pull] = result["pulls"]
    assert pull["start_s"] == pytest.approx(10.0, abs=0.05)
    assert pull["duration_s"] == pytest.approx(5.0, abs=0.05)
    assert pull["peak_rpm"] == 4500.0
    assert pull["peak_boost_kpa"] == pytest.approx(_line(BOOST_RATIO) - BARO, abs=0.01)

    times = [p["t_s"] for p in result["points"]]
    # 2 s of lead-in and lift are kept, nothing further out.
    assert min(times) == pytest.approx(8.0, abs=0.3)
    assert max(times) == pytest.approx(17.0, abs=0.3)
    assert len(times) <= round(10 * (max(times) - min(times))) + 1
    mid = next(p for p in result["points"] if 12.4 < p["t_s"] < 12.6)
    assert mid["ratio"] == BOOST_RATIO
    assert mid["volts"] == pytest.approx(5 * BOOST_RATIO)
    assert mid["map_kpa"] == pytest.approx(_line(BOOST_RATIO), abs=0.01)
    assert mid["boost_kpa"] == pytest.approx(_line(BOOST_RATIO) - BARO, abs=0.01)
    assert mid["pressure_ratio"] == pytest.approx(_line(BOOST_RATIO) / BARO, abs=0.001)
    assert mid["charge_temp_c"] == 20.0
    assert mid["ohms"] == 2500.0
    assert mid["inlet_temp_c"] == 5.0
    assert (mid["rpm"], mid["maf_g_s"], mid["throttle_pct"], mid["timing_deg"]) == (
        4500.0,
        160.0,
        70.0,
        13.0,
    )
    assert mid["steady"] is True
    step = next(p for p in result["points"] if 10.0 <= p["t_s"] < 10.2)
    assert step["steady"] is False

    counts = result["counts"]
    assert counts["rows"] == 300  # 30 s at one point per 100 ms
    assert counts["kept"] == len(result["points"])
    assert counts["rows"] == counts["kept"] + counts["below_throttle"] + counts["no_throttle"]
    assert counts["engine_off"] == 0
    assert counts["no_baro"] == 0


def test_a_floored_pedal_with_the_engine_off_is_neither_a_pull_nor_a_point(
    tmp_path: Path, sensor: ChargeAirSensor
) -> None:
    records = [r for r in _records() if r.channel != "RPM"]
    records += [_obd(START + i / 4, "RPM", 0.0) for i in range(120)]
    result = _run(_write(tmp_path, NAME, records), sensor)
    counts = result["counts"]
    assert (result["pulls"], result["points"], counts["kept"]) == ([], [], 0)
    assert counts["engine_off"] >= 50
    assert counts["rows"] == counts["below_throttle"] + counts["engine_off"]
    # Asked for everything, an engine-off reading is a reading.
    everything = _run(tmp_path / NAME, sensor, min_throttle=0.0)
    assert everything["counts"]["kept"] == everything["counts"]["rows"]


def test_steady_lets_engine_speed_climb_but_not_pressure(
    tmp_path: Path, sensor: ChargeAirSensor
) -> None:
    """A pull climbs through the rpm range by design; the manifold filling does not count."""

    def climbing(ratio_per_s: float, rpm_per_s: float) -> list[TelemetryRecord]:
        out = [r for r in _records() if r.channel not in ("RPM", "PORT_V1_RATIO")]
        for i in range(3000):
            t = i / 100
            pull = 10.0 <= t <= 15.0
            ratio = BOOST_RATIO + ratio_per_s * (t - 12.5) if pull else IDLE_RATIO
            out.append(_sensor_record(START + t, "PORT_V1_RATIO", ratio))
            if i % 25 == 0:
                rpm = 3000.0 + rpm_per_s * (t - 10.0) if pull else 800.0
                out.append(_obd(START + t, "RPM", rpm))
        return out

    def steady_at_middle(records: list[TelemetryRecord], name: str) -> bool:
        points = _run(_write(tmp_path, name, records), sensor)["points"]
        return bool(next(p for p in points if 12.4 < p["t_s"] < 12.6)["steady"])

    # 400 rpm/s near 4,000 rpm is 5 % in 0.5 s: a third-gear pull.
    assert steady_at_middle(climbing(0.0, 400.0), "2026-12-27T100001") is True
    assert steady_at_middle(climbing(0.0, 1200.0), "2026-12-27T100002") is False
    # The same 5 % on the pressure signal is a manifold still filling.
    assert steady_at_middle(climbing(0.1 * BOOST_RATIO, 0.0), "2026-12-27T100003") is False


def test_min_throttle_zero_keeps_every_point(tmp_path: Path, sensor: ChargeAirSensor) -> None:
    result = _run(_write(tmp_path, NAME, _records()), sensor, min_throttle=0.0)
    assert len(result["points"]) == 300
    assert result["counts"]["below_throttle"] == 0


def test_a_short_blip_is_kept_but_is_not_a_pull(tmp_path: Path, sensor: ChargeAirSensor) -> None:
    records = [r for r in _records() if r.channel != "THROTTLE_POS"]
    for i in range(120):
        t = i / 4
        records.append(_obd(START + t, "THROTTLE_POS", 70.0 if 10.0 <= t <= 11.0 else 10.0))
    result = _run(_write(tmp_path, NAME, records), sensor)
    assert result["pulls"] == []
    assert result["points"]
    assert all(9.8 < p["t_s"] < 11.3 for p in result["points"])


def test_a_missed_join_is_null_never_a_held_value(tmp_path: Path, sensor: ChargeAirSensor) -> None:
    records = [
        r
        for r in _records()
        if not (
            r.channel in ("MAF", "BAROMETRIC_PRESSURE") and r.timestamp.timestamp() - START > 5.0
        )
    ]
    result = _run(_write(tmp_path, NAME, records), sensor, min_throttle=0.0)
    late = next(p for p in result["points"] if p["t_s"] > 27.0)
    assert late["maf_g_s"] is None
    assert late["boost_kpa"] is None and late["pressure_ratio"] is None
    assert late["map_kpa"] is not None
    assert result["counts"]["no_baro"] > 0


def test_an_ordinary_drives_15_s_barometer_still_gives_boost(
    tmp_path: Path, sensor: ChargeAirSensor
) -> None:
    records = [r for r in _records() if r.channel != "BAROMETRIC_PRESSURE"]
    records += [_obd(START + t, "BAROMETRIC_PRESSURE", BARO) for t in (0.0, 15.0, 30.0)]
    result = _run(_write(tmp_path, NAME, records), sensor, min_throttle=0.0)
    assert result["counts"]["no_baro"] == 0


def test_an_override_line_rescales_the_same_recording(
    tmp_path: Path, sensor: ChargeAirSensor
) -> None:
    session = _write(tmp_path, NAME, _records())
    base = _run(session, sensor)["pulls"][0]["peak_boost_kpa"]
    moved = _run(session, sensor, offset_kpa=OFFSET + 10.0)["pulls"][0]["peak_boost_kpa"]
    assert moved == pytest.approx(base + 10.0, abs=0.01)


def test_a_session_before_valid_from_is_refused(tmp_path: Path, sensor: ChargeAirSensor) -> None:
    result = _run(_write(tmp_path, BEFORE_NAME, _records(BEFORE)), sensor)
    assert not result["available"]
    assert "recorded before 2026-12-26T01:28:10Z" in result["unavailable_reason"]
    assert result["points"] == [] and result["pulls"] == []


def test_only_the_samples_after_valid_from_are_converted(
    tmp_path: Path, sensor: ChargeAirSensor
) -> None:
    straddling = sensor.valid_from.timestamp() - 12.0
    result = _run(
        _write(tmp_path, "2026-12-26T012758", _records(straddling)), sensor, min_throttle=0.0
    )
    assert result["available"]
    assert min(p["t_s"] for p in result["points"]) == pytest.approx(12.0, abs=0.1)


@pytest.mark.parametrize(
    ("build", "reason"),
    [
        ({"port": False}, "no reading of sensor:PORT_V1_RATIO"),
        ({"baro": False}, "did not record obd:BAROMETRIC_PRESSURE"),
        ({"throttle": False}, "did not record obd:THROTTLE_POS"),
        ({"ratio": 0.01}, "outside the sensor's 0.25-4.8 V window"),
    ],
)
def test_each_kind_of_empty_says_which(
    build: dict[str, Any], reason: str, tmp_path: Path, sensor: ChargeAirSensor
) -> None:
    result = _run(_write(tmp_path, NAME, _records(**build)), sensor)
    assert not result["available"]
    assert reason in result["unavailable_reason"]


def test_without_throttle_min_zero_still_answers(tmp_path: Path, sensor: ChargeAirSensor) -> None:
    session = _write(tmp_path, NAME, _records(throttle=False))
    result = _run(session, sensor, min_throttle=0.0)
    assert result["available"] and len(result["points"]) == 300


def test_a_directory_without_telemetry_is_not_an_error(
    tmp_path: Path, sensor: ChargeAirSensor
) -> None:
    (tmp_path / NAME).mkdir()
    result = _run(tmp_path / NAME, sensor)
    assert result["unavailable_reason"] == "this session directory holds no telemetry"


def test_the_gates_removing_everything_is_an_answer(
    tmp_path: Path, sensor: ChargeAirSensor
) -> None:
    result = _run(_write(tmp_path, NAME, _records()), sensor, min_throttle=90.0)
    assert result["available"] and result["points"] == [] and result["pulls"] == []
    assert result["counts"]["below_throttle"] == result["counts"]["rows"] == 300


# --------------------------------------------------------------------- M02.2


@pytest.mark.parametrize(
    "request_fields",
    [
        {"slope_kpa_per_v": 19.9, "offset_kpa": 0.0},
        {"slope_kpa_per_v": 150.1, "offset_kpa": 0.0},
        {"slope_kpa_per_v": math.nan, "offset_kpa": 0.0},
        {"slope_kpa_per_v": 66.0, "offset_kpa": math.inf},
        {"slope_kpa_per_v": 66.0},
        {},
        {"slope_kpa_per_v": 66.0, "offset_kpa": 0.0, "points": []},
        {"points": [MeasuredPoint(volts=1.4, kpa=80.0)]},
        {"points": [MeasuredPoint(volts=1.4, kpa=80.0), MeasuredPoint(volts=1.4, kpa=90.0)]},
        {"points": [MeasuredPoint(volts=1.4, kpa=80.0), MeasuredPoint(volts=2.0, kpa=math.nan)]},
        {"points": [MeasuredPoint(volts=0.1, kpa=80.0), MeasuredPoint(volts=2.0, kpa=120.0)]},
        # A slope in psi per volt, fitted.
        {"points": [MeasuredPoint(volts=1.4, kpa=12.0), MeasuredPoint(volts=2.0, kpa=18.0)]},
    ],
)
def test_the_override_refuses(request_fields: dict[str, Any], sensor: ChargeAirSensor) -> None:
    with pytest.raises(ChargeAirScaleError):
        build_override(sensor, status="provisional", updated_at=datetime.now(UTC), **request_fields)


def test_the_maker_curve_status_is_accepted(sensor: ChargeAirSensor) -> None:
    override = build_override(
        sensor,
        status="manufacturer",
        updated_at=datetime.now(UTC),
        slope_kpa_per_v=68.235,
        offset_kpa=-17.294,
    )
    assert scale_payload(sensor, override)["scale"]["status"] == "manufacturer"


def test_points_fit_a_least_squares_line() -> None:
    points = [MeasuredPoint(volts=v, kpa=60.0 * v - 5.0) for v in (1.4, 1.4, 2.0, 2.4)]
    assert fit_line(points) == pytest.approx((60.0, -5.0))


@pytest.mark.parametrize(
    ("status", "slope", "kept"),
    [
        ("provisional", 66.0, True),
        ("provisional", 71.0, False),
        ("manufacturer", 66.0, False),
        ("calibrated", 66.0, False),
    ],
)
def test_a_stated_slope_range_follows_only_a_provisional_override_inside_it(
    status: Any, slope: float, kept: bool
) -> None:
    data = load_yaml(SENSOR_FILE.read_text())
    data["pressure"].update(
        slope_kpa_per_v=65.0, status="provisional", slope_range_kpa_per_v=[56.0, 70.5]
    )
    ranged = ChargeAirSensor.model_validate(data)
    assert scale_payload(ranged, None)["scale"]["slope_range_kpa_per_v"] == [56.0, 70.5]
    override = build_override(
        ranged,
        status=status,
        updated_at=datetime.now(UTC),
        slope_kpa_per_v=slope,
        offset_kpa=-13.0,
    )
    scale = scale_payload(ranged, override)["scale"]
    assert scale["slope_range_kpa_per_v"] == ([56.0, 70.5] if kept else None)


def _config(tmp_path: Path) -> CanaryConfig:
    return scoped_config(tmp_path)


def _app(config: CanaryConfig) -> FastAPI:
    app = FastAPI()
    ctx = bare_context(config, bindings_path=BINDINGS, dids_path=DIDS)
    app.include_router(scale_routes.build_router(ctx))
    workbench_routes.register_workbench_routes(app, ctx)
    return app


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    config = _config(tmp_path)
    # A thread pool stands in for the spawn child so the test stays fast.
    monkeypatch.setattr(child_pool, "spawn_pool", lambda: ThreadPoolExecutor(max_workers=1))
    monkeypatch.setattr(workbench_jobs, "limit_address_space", lambda nbytes: (nbytes, nbytes))
    monkeypatch.setattr(tuning_profile, "is_active", lambda: False)
    _write(config.collection.storage_path, NAME, _records())
    _write(config.collection.storage_path, BEFORE_NAME, _records(BEFORE))
    with TestClient(_app(config), headers=auth_headers()) as test_client:
        test_client.config = config  # type: ignore[attr-defined]
        yield test_client


SCALE_URL = "/control/charge-air/scale"


def _analysis(client: TestClient, *names: str, **params: Any) -> dict[str, Any]:
    response = client.get("/control/analysis/charge-air", params={"session": list(names), **params})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_the_routes_put_rescale_persist_and_delete(client: TestClient) -> None:
    config: CanaryConfig = client.config  # type: ignore[attr-defined]
    before = client.get(SCALE_URL).json()
    assert before["scale"]["source"] == "profile"
    assert before["scale"]["slope_range_kpa_per_v"] is None
    assert before["scale"]["status"] == "manufacturer"
    assert before["scale"]["temperature_status"] == "provisional"
    assert before["scale"]["updated_at"] is None and before["scale"]["note"] is None
    assert len(before["scale"]["calibration_points"]) == 7
    assert before["profile_scale"] == {
        "slope_kpa_per_v": SLOPE,
        "offset_kpa": OFFSET,
        "status": "manufacturer",
    }
    base = _analysis(client, NAME)["sessions"][0]["pulls"][0]["peak_boost_kpa"]

    saved = client.put(
        SCALE_URL,
        json={
            "slope_kpa_per_v": SLOPE,
            "offset_kpa": OFFSET + 10,
            "status": "provisional",
            "note": "gauge",
        },
    )
    assert saved.status_code == 200, saved.text
    scale = saved.json()["scale"]
    assert (scale["source"], scale["note"], scale["calibration_points"]) == (
        "override",
        "gauge",
        [],
    )
    assert scale["updated_at"]
    assert scale["slope_range_kpa_per_v"] is None
    assert (scale["status"], scale["temperature_status"]) == ("provisional", "provisional")
    assert saved.json()["profile_scale"] == before["profile_scale"]
    assert config.daemon.charge_air_override.is_file()
    assert config.daemon.charge_air_override.parent.name == "nissan-xterra-2008"

    after = _analysis(client, NAME)
    assert after["scale"] == scale
    assert after["sessions"][0]["pulls"][0]["peak_boost_kpa"] == pytest.approx(base + 10, abs=0.01)

    # A restart keeps it: a new app over the same config.
    with TestClient(_app(config), headers=auth_headers()) as restarted:
        assert restarted.get(SCALE_URL).json()["scale"] == scale

    removed = client.delete(SCALE_URL)
    assert removed.status_code == 200
    assert removed.json() == before
    assert _analysis(client, NAME)["sessions"][0]["pulls"][0]["peak_boost_kpa"] == base


def test_a_points_override_is_shown_with_its_points(client: TestClient) -> None:
    points = [{"volts": 1.4, "kpa": 80.0}, {"volts": 2.0, "kpa": 116.0}]
    scale = client.put(SCALE_URL, json={"points": points, "status": "calibrated"}).json()["scale"]
    assert scale["slope_kpa_per_v"] == pytest.approx(60.0)
    assert scale["offset_kpa"] == pytest.approx(-4.0)
    assert scale["status"] == "calibrated"
    assert scale["temperature_status"] == "provisional"
    assert scale["slope_range_kpa_per_v"] is None
    assert [p["kpa"] for p in scale["calibration_points"]] == [80.0, 116.0]
    assert scale["calibration_points"][0]["ratio"] == pytest.approx(0.28)


@pytest.mark.parametrize(
    "body",
    [
        '{"slope_kpa_per_v": 200, "offset_kpa": 0, "status": "provisional"}',
        '{"slope_kpa_per_v": NaN, "offset_kpa": 0, "status": "provisional"}',
        '{"slope_kpa_per_v": 66, "offset_kpa": Infinity, "status": "provisional"}',
        '{"points": [{"volts": 1.4, "kpa": 80}, {"volts": 1.4, "kpa": 90}], '
        '"status": "provisional"}',
        '{"slope_kpa_per_v": 66, "offset_kpa": 0}',
    ],
)
def test_the_put_route_refuses_and_stores_nothing(client: TestClient, body: str) -> None:
    response = client.put(SCALE_URL, content=body, headers={"content-type": "application/json"})
    assert response.status_code == 422, response.text
    assert client.get(SCALE_URL).json()["scale"]["source"] == "profile"


def test_an_unreadable_override_is_refused_and_delete_removes_it(client: TestClient) -> None:
    path = client.config.daemon.charge_air_override  # type: ignore[attr-defined]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("slope_kpa_per_v: nonsense\n")
    refused = client.get(SCALE_URL)
    assert refused.status_code == 409
    assert refused.json()["detail"]["error"] == "override_unreadable"
    assert client.delete(SCALE_URL).json()["scale"]["source"] == "profile"


def test_the_analysis_route_orders_by_time_and_names_the_refused(client: TestClient) -> None:
    body = _analysis(client, NAME, BEFORE_NAME)
    assert [s["session"] for s in body["sessions"]] == [BEFORE_NAME, NAME]
    assert [s["available"] for s in body["sessions"]] == [False, True]
    assert _analysis(client, NAME, min_throttle=0)["sessions"][0]["counts"]["kept"] == 300


def test_the_analysis_route_reports_an_over_budget_session(client: TestClient) -> None:
    client.config.daemon.digest_row_budget = 100  # type: ignore[attr-defined]
    [session] = _analysis(client, NAME)["sessions"]
    assert not session["available"]
    assert "row analysis budget" in session["unavailable_reason"]


def test_the_analysis_route_defers_and_refuses(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "/control/analysis/charge-air"
    assert client.get(url, params={"session": "2027-01-01T000000"}).status_code == 404
    assert client.get(url).status_code == 400
    assert client.get(url, params={"session": NAME, "min_throttle": 101}).status_code == 422
    monkeypatch.setattr(tuning_profile, "is_active", lambda: True)
    deferred = client.get(url, params={"session": NAME})
    assert deferred.status_code == 409
    assert deferred.json()["detail"]["error"] == "analysis_deferred"


def test_a_vehicle_without_the_sensor_answers_404(tmp_path: Path) -> None:
    config = scope_config(
        isolated_config(tmp_path), VehicleProfile(slug="other", vin="", name="Other")
    )
    with TestClient(_app(config), headers=auth_headers()) as client:
        for response in (
            client.get(SCALE_URL),
            client.delete(SCALE_URL),
            client.put(
                SCALE_URL,
                json={"slope_kpa_per_v": 66, "offset_kpa": 0, "status": "provisional"},
            ),
            client.get("/control/analysis/charge-air", params={"session": NAME}),
        ):
            assert response.status_code == 404, response.text
            assert response.json()["detail"]["error"] == "no_charge_air_sensor"
            assert "charge_air_sensor.yaml" in response.json()["detail"]["reason"]


# --------------------------------------------------------------------- M02.4


async def test_the_mcp_tools_read_write_and_audit(client: TestClient, tmp_path: Path) -> None:
    import httpx

    daemon = DaemonClient("http://daemon", TOKEN, transport=httpx.ASGITransport(app=client.app))
    audit = MCPAuditLogger(tmp_path / "mcp.jsonl")
    async with daemon:
        summary = await charge_air_tool.get_charge_air(daemon, session_ids=[NAME])
        [session] = summary["sessions"]
        assert "points" not in session and session["n_points"] > 0
        full = await charge_air_tool.get_charge_air(daemon, session_ids=[NAME], include_points=True)
        assert len(full["sessions"][0]["points"]) == session["n_points"]

        saved = await charge_air_write_tool.set_charge_air_scale(
            daemon, audit, status="provisional", slope_kpa_per_v=60.0, offset_kpa=-5.0
        )
        assert saved["scale"]["source"] == "override"
        read = await charge_air_tool.get_charge_air_scale(daemon)
        assert read["scale"]["slope_kpa_per_v"] == 60.0
        reverted = await charge_air_write_tool.revert_charge_air_scale(daemon, audit)
        assert reverted["scale"]["source"] == "profile"
        with pytest.raises(DaemonError, match="outside 20-150"):
            await charge_air_write_tool.set_charge_air_scale(
                daemon, audit, status="provisional", slope_kpa_per_v=1.0, offset_kpa=0.0
            )
    entries = [json.loads(line) for line in (tmp_path / "mcp.jsonl").read_text().splitlines()]
    assert [(e["action"], e["result"]) for e in entries] == [
        ("mcp.set_charge_air_scale", "ok"),
        ("mcp.revert_charge_air_scale", "ok"),
        ("mcp.set_charge_air_scale", "error"),
    ]
