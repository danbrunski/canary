"""W07: non-volatile ECU-write permission and live interlocks."""

from __future__ import annotations

import inspect
import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from src.config import CanaryConfig, NonvolatileWriteConfig
from src.control.audit import ControlAuditLogger
from src.control.nonvolatile_write import (
    SUPPLY_VOLTAGE_SOURCES,
    Authorization,
    AuthorizationRefusedError,
    KernelWindow,
    NonvolatileWriteGuard,
    NonvolatileWriteRequest,
    NonvolatileWriteSignals,
    SupplyVoltageReading,
    SupplyVoltageSources,
    execute_authorized_blocks,
    sha256_image,
    supply_voltage_from_latest_rows,
)
from src.dashboard.status import VehicleState, VehicleStateName
from src.operating import ENGINE_RUNNING_MIN_RPM
from src.vehicle_state import FRESHNESS_THRESHOLD_SECONDS, derive_from_inputs
from tests.fakes import FakeClock

IMAGE = sha256_image(b"candidate calibration")
OTHER_IMAGE = sha256_image(b"different calibration")
ECU = "ECM-7E0"
ALL_STATES: tuple[VehicleStateName, ...] = (
    "engine_running",
    "ignition_only",
    "engine_off",
    "parked",
    "bench",
    "no_data",
    "replay",
    "passive",
    "unknown",
)


def signals(
    state: VehicleStateName = "ignition_only",
    *,
    fresh: bool = True,
    rpm: float | None = 0.0,
    speed: float | None = 0.0,
    speed_fresh: bool = True,
    battery_voltage: float | None = 12.6,
    ups_soc: float | None = 80.0,
) -> NonvolatileWriteSignals:
    return NonvolatileWriteSignals(
        vehicle_state=VehicleState(
            state=state,
            rpm=rpm,
            obd_freshness_seconds=0.2 if fresh else 20.0,
            can_freshness_seconds=0.1,
            replay_id="r1" if state == "replay" else None,
        ),
        vehicle_speed_kph=speed,
        vehicle_speed_freshness_seconds=0.2 if speed_fresh else 20.0,
        battery_voltage=(
            SupplyVoltageReading(battery_voltage, "sensor:SUPPLY_VOLTAGE", 0.1)
            if battery_voltage is not None
            else SupplyVoltageReading.unknown("test: no voltage")
        ),
        ups_soc_percent=ups_soc,
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(monotonic=100.0)


@pytest.fixture
def audit(tmp_path: Path) -> ControlAuditLogger:
    return ControlAuditLogger(tmp_path / "audit.jsonl")


def request(
    reader: Callable[[], NonvolatileWriteSignals] = lambda: signals(),
) -> NonvolatileWriteRequest:
    return NonvolatileWriteRequest(
        image_sha256=IMAGE,
        ecu=ECU,
        operator_confirmed_image_sha256=IMAGE,
        operator_confirmed_ecu=ECU,
        read_signals=reader,
    )


def guard(audit: ControlAuditLogger, clock: FakeClock) -> NonvolatileWriteGuard:
    return NonvolatileWriteGuard(policy=NonvolatileWriteConfig(), audit=audit, monotonic=clock)


@pytest.mark.parametrize("state", ALL_STATES)
@pytest.mark.parametrize("fresh", [True, False])
def test_state_and_freshness_table_is_exhaustive(
    state: VehicleStateName,
    fresh: bool,
    audit: ControlAuditLogger,
    clock: FakeClock,
) -> None:
    write_guard = guard(audit, clock)
    should_pass = state == "ignition_only" and fresh
    if should_pass:
        authorization = write_guard.authorize(request(lambda: signals(state, fresh=fresh)))
        assert isinstance(authorization, Authorization)
    else:
        with pytest.raises(AuthorizationRefusedError):
            write_guard.authorize(request(lambda: signals(state, fresh=fresh)))


def test_every_vehicle_state_literal_has_a_table_row() -> None:
    from typing import get_args

    assert set(get_args(VehicleStateName)) == set(ALL_STATES)


@pytest.mark.parametrize(
    ("reader", "code"),
    [
        (lambda: signals(speed=None), "speed_unknown"),
        (lambda: signals(speed_fresh=False), "speed_unknown"),
        (lambda: signals(speed=1.0), "vehicle_moving"),
        (lambda: signals(battery_voltage=11.4), "battery_low"),
        (lambda: signals(battery_voltage=None), "battery_unknown"),
    ],
)
def test_motion_and_supply_refusals_name_their_cause(
    reader: Callable[[], NonvolatileWriteSignals],
    code: str,
    audit: ControlAuditLogger,
    clock: FakeClock,
) -> None:
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).authorize(request(reader))
    assert caught.value.code == code


def test_running_and_unknown_are_distinct_refusals(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    write_guard = guard(audit, clock)
    with pytest.raises(AuthorizationRefusedError) as running:
        write_guard.authorize(request(lambda: signals("engine_running", rpm=800.0)))
    with pytest.raises(AuthorizationRefusedError) as unknown:
        write_guard.authorize(request(lambda: signals("unknown")))
    assert running.value.code == "engine_running"
    assert unknown.value.code == "engine_state_not_ignition_only"
    assert "cannot tell" not in running.value.detail


def _derived_signals(
    *, obd_rpm: float, obd_age: float, broadcast_rpm: float | None, can_age: float
) -> NonvolatileWriteSignals:
    """Signals whose vehicle state comes from the real derivation, not a hand-built one."""
    state = derive_from_inputs(
        {
            "rpm": obd_rpm,
            "broadcast_rpm": broadcast_rpm,
            "coolant_temp": 60.0,
            "run_time": 0.0,
            "obd_freshness_seconds": obd_age,
            "can_freshness_seconds": can_age,
            "supply_voltage": None,
            "supply_freshness_seconds": None,
        },
        None,
        datetime(2026, 11, 12, 12, 0, tzinfo=UTC),
        passive=False,
    )
    return replace(signals(), vehicle_state=state)


def test_a_fresh_broadcast_rpm_refuses_while_the_last_obd_zero_is_still_fresh(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """R29.14: the engine starts, the broadcast reads 800, and the last OBD
    ``0`` is still inside both the classifier's 10 s window and the guard's
    5 s one. The verdict stays ``ignition_only`` with rpm 0 (the classifier
    prefers fresh OBD), so a guard reading only the verdict would grant."""
    policy = NonvolatileWriteConfig()
    reading = _derived_signals(
        obd_rpm=0.0,
        obd_age=1.0,
        broadcast_rpm=800.0,
        can_age=0.1,
    )
    assert reading.vehicle_state.obd_freshness_seconds is not None
    assert reading.vehicle_state.obd_freshness_seconds < policy.max_signal_age_seconds
    assert reading.vehicle_state.obd_freshness_seconds < FRESHNESS_THRESHOLD_SECONDS
    # The premise: the classifier's verdict alone says key-on, engine-off.
    assert reading.vehicle_state.state == "ignition_only"
    assert reading.vehicle_state.rpm == 0.0
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).authorize(request(lambda: reading))
    assert caught.value.code == "broadcast_engine_running"
    assert "800" in caught.value.detail
    entries = [json.loads(line) for line in audit.path.read_text().splitlines()]
    assert entries[-1]["payload"]["reason_code"] == "broadcast_engine_running"
    assert entries[-1]["payload"]["signals"]["vehicle_state"]["broadcast_rpm"] == 800.0


def test_a_broadcast_start_between_blocks_aborts_before_the_next_write(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    readings: Iterator[NonvolatileWriteSignals] = iter(
        [
            signals(),
            signals(),
            _derived_signals(obd_rpm=0.0, obd_age=2.0, broadcast_rpm=760.0, can_age=0.1),
        ]
    )
    authorization = guard(audit, clock).authorize(request(lambda: next(readings)))
    written: list[int] = []
    with pytest.raises(AuthorizationRefusedError) as caught:
        execute_authorized_blocks(
            authorization,
            image_sha256=IMAGE,
            ecu=ECU,
            blocks=[b"one", b"two"],
            write_block=lambda _authorization, index, _block: written.append(index),
        )
    assert caught.value.code == "broadcast_engine_running"
    assert written == [0]


@pytest.mark.parametrize(
    ("broadcast_rpm", "can_age"),
    [
        (None, 0.1),  # no broadcast engine speed at all
        (0.0, 0.1),  # fresh, engine stopped
        (800.0, FRESHNESS_THRESHOLD_SECONDS + 1.0),  # stale CAN: no evidence either way
    ],
)
def test_a_broadcast_rpm_authorizes_only_at_exactly_zero_or_without_fresh_evidence(
    broadcast_rpm: float | None,
    can_age: float,
    audit: ControlAuditLogger,
    clock: FakeClock,
) -> None:
    reading = _derived_signals(
        obd_rpm=0.0, obd_age=1.0, broadcast_rpm=broadcast_rpm, can_age=can_age
    )
    assert reading.vehicle_state.state == "ignition_only"
    assert isinstance(guard(audit, clock).authorize(request(lambda: reading)), Authorization)


@pytest.mark.parametrize("broadcast_rpm", [1.0, 56.25, ENGINE_RUNNING_MIN_RPM - 1.0])
def test_a_cranking_broadcast_rpm_below_the_running_threshold_refuses(
    broadcast_rpm: float, audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """The guard is stricter than ``engine_running_evidence``: a fresh broadcast
    between 0 and the running threshold is a crank, not key-on/engine-off."""
    reading = _derived_signals(obd_rpm=0.0, obd_age=1.0, broadcast_rpm=broadcast_rpm, can_age=0.1)
    assert reading.vehicle_state.state == "ignition_only"
    assert reading.vehicle_state.rpm == 0.0
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).authorize(request(lambda: reading))
    assert caught.value.code == "broadcast_rpm_nonzero"


@pytest.mark.parametrize(
    ("confirmed_image", "confirmed_ecu", "code"),
    [
        (OTHER_IMAGE, ECU, "permission_image_mismatch"),
        (IMAGE, "TCM-7E1", "permission_ecu_mismatch"),
    ],
)
def test_permission_must_name_exact_image_and_ecu(
    confirmed_image: str,
    confirmed_ecu: str,
    code: str,
    audit: ControlAuditLogger,
    clock: FakeClock,
) -> None:
    candidate = request()
    candidate = replace(
        candidate,
        operator_confirmed_image_sha256=confirmed_image,
        operator_confirmed_ecu=confirmed_ecu,
    )
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).authorize(candidate)
    assert caught.value.code == code


def test_permission_is_single_use_and_bound_to_image_and_ecu(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    write_guard = guard(audit, clock)

    different_image = write_guard.authorize(request())
    with pytest.raises(AuthorizationRefusedError, match="different image"):
        execute_authorized_blocks(
            different_image,
            image_sha256=OTHER_IMAGE,
            ecu=ECU,
            blocks=[],
            write_block=lambda *_: None,
        )

    different_ecu = write_guard.authorize(request())
    with pytest.raises(AuthorizationRefusedError, match="another ECU"):
        execute_authorized_blocks(
            different_ecu,
            image_sha256=IMAGE,
            ecu="TCM-7E1",
            blocks=[],
            write_block=lambda *_: None,
        )

    used = write_guard.authorize(request())
    assert (
        execute_authorized_blocks(
            used,
            image_sha256=IMAGE,
            ecu=ECU,
            blocks=[b"one"],
            write_block=lambda *_: None,
        )
        == 1
    )
    with pytest.raises(AuthorizationRefusedError, match="single-use"):
        execute_authorized_blocks(
            used,
            image_sha256=IMAGE,
            ecu=ECU,
            blocks=[],
            write_block=lambda *_: None,
        )


def test_expired_permission_refuses(audit: ControlAuditLogger, clock: FakeClock) -> None:
    authorization = guard(audit, clock).authorize(request())
    clock.now += 121.0
    with pytest.raises(AuthorizationRefusedError, match="expired"):
        execute_authorized_blocks(
            authorization,
            image_sha256=IMAGE,
            ecu=ECU,
            blocks=[],
            write_block=lambda *_: None,
        )


def test_rpm_rising_between_blocks_aborts_before_next_write_and_audits(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    readings: Iterator[NonvolatileWriteSignals] = iter(
        [signals(), signals(), signals("engine_running", rpm=750.0)]
    )
    authorization = guard(audit, clock).authorize(request(lambda: next(readings)))
    written: list[int] = []
    with pytest.raises(AuthorizationRefusedError) as caught:
        execute_authorized_blocks(
            authorization,
            image_sha256=IMAGE,
            ecu=ECU,
            blocks=[b"one", b"two"],
            write_block=lambda _authorization, index, _block: written.append(index),
        )
    assert caught.value.code == "engine_running"
    assert written == [0]
    entries = [json.loads(line) for line in audit.path.read_text().splitlines()]
    assert entries[-1]["action"] == "nonvolatile_write.abort"
    assert entries[-1]["payload"]["stage"] == "before_block_1"
    assert entries[-1]["payload"]["signals"]["vehicle_state"]["rpm"] == 750.0


def test_every_authorization_request_is_audited(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    write_guard = guard(audit, clock)
    write_guard.authorize(request())
    with pytest.raises(AuthorizationRefusedError):
        write_guard.authorize(request(lambda: signals(battery_voltage=11.0)))
    entries = [json.loads(line) for line in audit.path.read_text().splitlines()]
    assert [entry["result"] for entry in entries] == ["granted", "refused"]
    assert all(entry["payload"]["image_sha256"] == IMAGE for entry in entries)
    assert entries[-1]["payload"]["reason_code"] == "battery_low"


def test_only_the_named_flash_route_mutates_and_the_mcp_path_is_the_declared_one(
    tmp_path: Path,
) -> None:
    """What is pinned after W10 D, when the operator asked for an MCP tool.

    The MCP surface *can* now start a flash (operator decision, 2026-12-28),
    which this test previously forbade. What it pins instead:

    * the only routes that can start a non-volatile write are the ones
      :mod:`src.dashboard.routes.ecu_flash` declares;
    * both operator confirmations are required fields with no defaults, on both
      surfaces -- the MCP tool has no way to omit or default them, so the worst
      it can do is transcribe, never skip;
    * the MCP tool reaches the ECU only through that route, so every interlock,
      the read-back and the erase budget apply identically. It does not import
      the job, the guard or the authorizer, and so cannot mint an authorization
      or bypass the gate;
    * nothing else under ``src/mcp_server`` touches the authorizer.

    The weakening is real and bounded: called from MCP, the confirmation is the
    agent transcribing rather than a person checking the hardware, so the
    failure it stops being able to catch is "wrote the wrong image". Everything
    that makes a flash physically unsafe -- engine running, moving, low
    voltage, no read-back -- is read from live telemetry and unchanged.
    """
    from src.dashboard.api import create_app
    from src.mcp_server import server as mcp_server

    config = CanaryConfig.model_validate(
        {
            "vehicle": {"make": "Test", "model": "Rig", "year": 2026},
            "hardware": {
                "elm327_port": "/dev/null",
                "can": {"interface": "virtual", "channel": "test", "bitrate": 500000},
            },
            "collection": {
                "obd_poll_rate_hz": 1,
                "storage_path": tmp_path / "sessions",
                "session_retention_days": 1,
                "storage_warning_mb": 1,
            },
            "preprocessing": {
                "resample_hz": 1,
                "rolling_window_seconds": 30,
                "operating_modes": {"all": {}},
            },
            "models": {
                "isolation_forest": {
                    "enabled": False,
                    "n_estimators": 10,
                    "contamination": 0.01,
                },
                "lstm_autoencoder": {
                    "enabled": False,
                    "sequence_length": 10,
                    "latent_dim": 4,
                    "threshold_k": 3.0,
                },
            },
            "dashboard": {"host": "127.0.0.1", "port": 8000},
        }
    )
    app = create_app(config, anomalies_dir=tmp_path / "anomalies")
    mutation_routes = {
        cast(Any, route).path
        for route in app.routes
        if getattr(route, "methods", set()) & {"POST", "PUT", "PATCH"}
    }
    from src.dashboard.routes.ecu_flash import FLASH_MUTATION_ROUTES, EcuFlashRequest

    assert not any("nonvolatile" in path for path in mutation_routes)
    assert {p for p in mutation_routes if "flash" in p} == set(FLASH_MUTATION_ROUTES)

    # Both confirmations are required of the caller: no default, and not
    # derivable from the rest of the body.
    fields = EcuFlashRequest.model_fields
    for name in ("confirm_image_sha256", "confirm_ecu"):
        assert fields[name].is_required(), name
    with pytest.raises(ValidationError):
        EcuFlashRequest(image_sha256="a" * 64)  # type: ignore[call-arg]

    # The MCP flash tool exists, and reaches the ECU only through that route.
    from src.mcp_server import server as mcp_srv
    from src.mcp_server.write_tools import flash as mcp_flash

    tools = {d.delegate.__name__ for d in mcp_srv.READ_DELEGATIONS + mcp_srv.WRITE_DELEGATIONS}
    assert "start_ecu_flash" in tools
    assert "read_ecu_format" in tools

    # Its confirmations are required of its caller too: no defaults, so an
    # agent can transcribe them wrongly but cannot leave them out.
    params = inspect.signature(mcp_flash.start_ecu_flash).parameters
    for name in ("image_sha256", "confirm_image_sha256", "confirm_ecu"):
        assert params[name].default is inspect.Parameter.empty, name

    # The MCP tool cannot ask for a whole-image flash (W10.E): it takes no
    # ``operation`` parameter, so the route's default -- the operation that
    # cannot change which program the ECM runs -- is the only one it can get.
    # A wrong image on a calibration flash leaves a running ECM with wrong
    # tables; a wrong image on a whole-image flash can leave one that does not
    # start, which is a bigger step than the operator took when they asked for
    # this tool.
    assert "operation" not in params
    assert "confirm_operation" not in params
    assert "whole_image" not in inspect.getsource(mcp_flash.start_ecu_flash)
    assert EcuFlashRequest.model_fields["operation"].default == "active_calibration"
    # Nor a repair, which is a program write with attested evidence behind it:
    # the one operation whose stationary check is the operator's word rather
    # than a measurement, so it is never something an agent reaches for.
    assert "repair" not in inspect.getsource(mcp_flash.start_ecu_flash)
    assert "stationary_attested_by" not in params
    assert "stationary_attested_by" not in inspect.getsource(mcp_flash.start_ecu_flash)
    # And a request that does name either must confirm it, so the route cannot
    # be talked into one by a body that merely mentions it.
    for operation in ("whole_image", "repair"):
        with pytest.raises(ValidationError):
            EcuFlashRequest(
                image_sha256="a" * 64,
                confirm_image_sha256="a" * 64,
                confirm_ecu="rig",
                operation=operation,
            )
    # A repair also needs the attestation, and nothing else may carry one.
    with pytest.raises(ValidationError, match="stationary_attested_by"):
        EcuFlashRequest(
            image_sha256="a" * 64,
            confirm_image_sha256="a" * 64,
            confirm_ecu="rig",
            operation="repair",
            confirm_operation="repair",
        )
    with pytest.raises(ValidationError, match="only accepted by a repair"):
        EcuFlashRequest(
            image_sha256="a" * 64,
            confirm_image_sha256="a" * 64,
            confirm_ecu="rig",
            stationary_attested_by="parked, key on",
        )

    # Nothing under src/mcp_server mints an authorization or drives the job or
    # the transport directly: the route is the only way in, so the interlocks,
    # the read-back and the erase budget cannot be sidestepped.
    mcp_dir = Path(mcp_server.__file__).parent
    for module in sorted(mcp_dir.rglob("*.py")):
        if "__pycache__" in module.parts:
            continue
        text = module.read_text()
        assert "authorize_nonvolatile_write" not in text, module
        assert "NonvolatileWriteGuard" not in text, module
        assert "EcuFlashJob" not in text, module
        assert "FlashWriter" not in text, module
    flash_paths = {
        line.split('path="')[1].split('"')[0]
        for line in Path(mcp_flash.__file__).read_text().splitlines()
        if 'path="' in line
    }
    assert flash_paths == {"/control/ecu/flash"}


# --- H03.2: the production supply-voltage reader ---------------------------

NOW = datetime(2026, 9, 26, 12, 0, 0, tzinfo=UTC)
MAX_AGE = NonvolatileWriteConfig().max_signal_age_seconds
SENSOR = ("sensor", "SUPPLY_VOLTAGE")
OBD = ("obd", "CONTROL_MODULE_VOLTAGE")


def _row(key: tuple[str, str], value: Any, age_seconds: float) -> dict[str, Any]:
    source, channel = key
    stamp = (NOW - timedelta(seconds=age_seconds)).isoformat()
    return {"source": source, "channel": channel, "value": value, "timestamp": stamp}


def _read(*rows: dict[str, Any]) -> SupplyVoltageReading:
    return supply_voltage_from_latest_rows(
        rows, now=NOW, max_age_seconds=MAX_AGE, sources=SupplyVoltageSources(SUPPLY_VOLTAGE_SOURCES)
    )


@pytest.mark.parametrize(
    ("sensor_age", "obd_age", "expected"),
    [
        # (sensor age or None=absent, obd age or None=absent) -> source used
        (0.5, 0.5, "sensor:SUPPLY_VOLTAGE"),  # both fresh: the 12 V sense wins
        (0.5, None, "sensor:SUPPLY_VOLTAGE"),  # sensor fresh, OBD absent
        (0.5, 60.0, "sensor:SUPPLY_VOLTAGE"),  # sensor fresh, OBD stale
        (60.0, 0.5, "obd:CONTROL_MODULE_VOLTAGE"),  # sensor stale: fall back
        (None, 0.5, "obd:CONTROL_MODULE_VOLTAGE"),  # no HAT sense: fall back
        (None, None, None),  # neither
        (60.0, 60.0, None),  # both stale
        (None, 60.0, None),  # sensor absent, OBD stale
        (60.0, None, None),  # sensor stale, OBD absent
    ],
)
def test_supply_voltage_prefers_the_fresh_sensor_then_the_fresh_ecm_reading(
    sensor_age: float | None, obd_age: float | None, expected: str | None
) -> None:
    rows = []
    if sensor_age is not None:
        rows.append(_row(SENSOR, 12.6, sensor_age))
    if obd_age is not None:
        rows.append(_row(OBD, 12.4, obd_age))
    reading = _read(*rows)
    assert reading.source == expected
    if expected is None:
        assert reading.volts is None
        assert reading.reason is not None
        # Each source's failure is named, the way it failed.
        for key, age in ((SENSOR, sensor_age), (OBD, obd_age)):
            name = f"{key[0]}:{key[1]}"
            assert name in reading.reason
            assert ("stale" if age is not None else "no reading") in reading.reason.split(name)[1]
    else:
        assert reading.volts == (12.6 if expected.startswith("sensor") else 12.4)
        assert reading.age_seconds == pytest.approx(0.5)


def test_supply_voltage_takes_each_sources_newest_row_and_ignores_other_channels() -> None:
    reading = _read(
        _row(SENSOR, 11.0, 30.0),
        _row(SENSOR, 12.7, 1.0),
        _row(("obd", "RPM"), 0.0, 0.1),
        _row(("sensor", "OTHER_VOLTAGE"), 14.0, 0.1),
    )
    assert (reading.volts, reading.source) == (12.7, "sensor:SUPPLY_VOLTAGE")


@pytest.mark.parametrize(
    ("value", "age", "named"),
    [
        (float("nan"), 0.5, "nan"),
        ("12.6", 0.5, "no numeric value"),
        (None, 0.5, "no numeric value"),
        (True, 0.5, "no numeric value"),
        (12.6, -30.0, "in the future"),
    ],
)
def test_an_unusable_fresh_looking_value_is_unknown_not_a_pass(
    value: Any, age: float, named: str
) -> None:
    reading = _read(_row(SENSOR, value, age))
    assert reading.volts is None
    assert reading.reason is not None and named in reading.reason


def test_an_undated_row_is_unknown() -> None:
    row = _row(SENSOR, 12.6, 0.5)
    row["timestamp"] = "not a time"
    assert _read(row).volts is None
    assert "no readable timestamp" in (_read(row).reason or "")


def _signals_with(reading: SupplyVoltageReading) -> NonvolatileWriteSignals:
    return replace(signals(), battery_voltage=reading)


@pytest.mark.parametrize(
    ("rows", "code"),
    [
        ((), "battery_unknown"),
        ((_row(SENSOR, 12.6, 60.0), _row(OBD, 12.4, 60.0)), "battery_unknown"),
        ((_row(OBD, 11.2, 0.5),), "battery_low"),
    ],
)
def test_the_guard_refuses_an_unknown_or_low_supply_with_the_readers_reason(
    rows: tuple[dict[str, Any], ...], code: str, audit: ControlAuditLogger, clock: FakeClock
) -> None:
    reading = _read(*rows)
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).authorize(request(partial(_signals_with, reading)))
    assert caught.value.code == code
    if code == "battery_unknown":
        assert "no fresh supply voltage" in caught.value.detail
    entries = [json.loads(line) for line in audit.path.read_text().splitlines()]
    assert entries[-1]["payload"]["signals"]["battery_voltage"] == reading.to_audit_dict()


def test_the_guard_passes_a_fresh_sensor_or_ecm_voltage(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    write_guard = guard(audit, clock)
    for rows in ((_row(SENSOR, 12.6, 0.5),), (_row(SENSOR, 12.6, 60.0), _row(OBD, 12.4, 0.5))):
        reading = _read(*rows)
        assert isinstance(
            write_guard.authorize(request(partial(_signals_with, reading))), Authorization
        )


def _forged(volts: Any, source: Any, age: Any, reason: Any = None) -> SupplyVoltageReading:
    """A reading that skips ``__post_init__``: what a future bug could hand
    the guard, to prove its own re-check still refuses."""
    reading = object.__new__(SupplyVoltageReading)
    for name, value in (
        ("volts", volts),
        ("source", source),
        ("age_seconds", age),
        ("reason", reason),
    ):
        object.__setattr__(reading, name, value)
    return reading


@pytest.mark.parametrize("age", [None, 20.0, -1.0, float("nan"), float("inf"), float("-inf")])
def test_the_guard_rechecks_age_rather_than_trusting_the_reader(
    age: float | None, audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """A reading with a value but no fresh age still refuses — NaN included,
    which passes any pair of ``<``/``>`` tests (2026-09-26 verification)."""
    stale = _forged(12.6, "sensor:SUPPLY_VOLTAGE", age)
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).authorize(request(lambda: _signals_with(stale)))
    assert caught.value.code == "battery_stale"


@pytest.mark.parametrize("volts", [float("nan"), float("inf")])
def test_the_guard_rechecks_a_non_finite_voltage(
    volts: float, audit: ControlAuditLogger, clock: FakeClock
) -> None:
    forged = _forged(volts, "sensor:SUPPLY_VOLTAGE", 0.1)
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).authorize(request(lambda: _signals_with(forged)))
    assert caught.value.code == "battery_unknown"


@pytest.mark.parametrize(
    ("volts", "source", "age", "reason", "named"),
    [
        (None, None, None, None, "reason"),
        (None, None, None, "", "reason"),
        (float("nan"), "sensor:SUPPLY_VOLTAGE", 0.1, None, "finite number"),
        (float("inf"), "sensor:SUPPLY_VOLTAGE", 0.1, None, "finite number"),
        (12.6, None, 0.1, None, "source"),
        (12.6, "", 0.1, None, "source"),
        (12.6, "sensor:SUPPLY_VOLTAGE", None, None, "age"),
        (12.6, "sensor:SUPPLY_VOLTAGE", float("nan"), None, "age"),
        (12.6, "sensor:SUPPLY_VOLTAGE", float("inf"), None, "age"),
        (12.6, "sensor:SUPPLY_VOLTAGE", -0.1, None, "age"),
    ],
)
def test_a_half_formed_reading_cannot_be_built(
    volts: Any, source: Any, age: Any, reason: Any, named: str
) -> None:
    with pytest.raises(ValueError, match=named):
        SupplyVoltageReading(volts, source, age, reason)


def test_well_formed_readings_build() -> None:
    assert SupplyVoltageReading(12.6, "sensor:SUPPLY_VOLTAGE", 0.0).volts == 12.6
    assert SupplyVoltageReading.unknown("no fresh supply voltage: test").volts is None


def test_numpy_values_and_pandas_timestamps_read_like_plain_ones() -> None:
    """``read_latest_per_channel`` rows can carry numpy scalars and Timestamps."""
    import numpy as np
    import pandas as pd

    row = {
        "source": "obd",
        "channel": "CONTROL_MODULE_VOLTAGE",
        "value": np.float64(12.4),
        "timestamp": pd.Timestamp(NOW - timedelta(seconds=1.0)),
    }
    reading = _read(row)
    assert (reading.volts, reading.source) == (12.4, "obd:CONTROL_MODULE_VOLTAGE")
    assert _read({**row, "value": np.int64(12)}).volts == 12.0


# --- a flash: the ECM stops answering before the first erase ------------------


def _after_entry(
    *, broadcast_rpm: float | None = None, speed: float | None = 0.0, speed_age: float = 90.0
) -> NonvolatileWriteSignals:
    """Classified by the production derivation, OBD 90 s old and the session held."""
    state = derive_from_inputs(
        {
            "rpm": 0.0,
            "broadcast_rpm": broadcast_rpm,
            "obd_freshness_seconds": 90.0,
            "can_freshness_seconds": 0.1 if broadcast_rpm is not None else 90.0,
            "supply_voltage": 12.6,
        },
        None,
        NOW,
        passive=True,
    )
    return replace(
        signals(),
        vehicle_state=state,
        vehicle_speed_kph=speed,
        vehicle_speed_freshness_seconds=speed_age,
    )


def _windowed(
    write_guard: NonvolatileWriteGuard,
    clock: FakeClock,
    reader: Callable[[], NonvolatileWriteSignals],
    *,
    waited: float = 60.0,
    answers: Callable[[], bool] = lambda: True,
) -> NonvolatileWriteRequest:
    evidence = write_guard.check_before_entry(lambda: signals())
    clock.advance(waited)
    return replace(request(reader), kernel_window=KernelWindow(evidence, answers))


def test_a_flash_is_authorized_after_the_ecm_stops_answering(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """The bug this exists for: with only the full rule set, every real flash
    was refused, because the kernel had replaced the program that answers."""
    write_guard = guard(audit, clock)
    with pytest.raises(AuthorizationRefusedError) as caught:
        write_guard.authorize(request(_after_entry))
    assert caught.value.code == "engine_state_unknown"

    authorization = write_guard.authorize(_windowed(write_guard, clock, _after_entry))
    written: list[int] = []
    # Long enough between blocks that the evidence outlives its limit: that is
    # judged before the first erase, never in the middle of a write.

    def write(authorization: Authorization, position: int, block: str) -> None:
        written.append(position)
        clock.advance(400.0)

    execute_authorized_blocks(
        authorization,
        image_sha256=IMAGE,
        ecu=ECU,
        blocks=["a", "b", "c"],
        write_block=write,
    )
    assert written == [0, 1, 2]
    granted = [
        entry["payload"]
        for entry in map(json.loads, audit.path.read_text().splitlines())
        if entry["result"] == "granted"
    ][-1]
    assert granted["pre_entry"]["age_seconds"] == 60.0
    assert granted["pre_entry"]["speed_rechecked"] is False


@pytest.mark.parametrize(
    ("after", "code"),
    [
        (_after_entry(broadcast_rpm=800.0), "engine_running"),
        (_after_entry(broadcast_rpm=150.0), "broadcast_rpm_nonzero"),
        (_after_entry(speed=3.0, speed_age=0.2), "vehicle_moving"),
        # Recorded on change: heard once since entry, and not since.
        (_after_entry(speed=3.0, speed_age=40.0), "vehicle_moving"),
        (_after_entry(speed=float("nan"), speed_age=0.2), "vehicle_moving"),
        (
            replace(_after_entry(), battery_voltage=SupplyVoltageReading.unknown("gone")),
            "battery_unknown",
        ),
    ],
)
def test_what_is_still_measured_after_entry_still_refuses(
    after: NonvolatileWriteSignals, code: str, audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """At authorization, and again between blocks."""
    write_guard = guard(audit, clock)
    with pytest.raises(AuthorizationRefusedError) as caught:
        write_guard.authorize(_windowed(write_guard, clock, lambda: after))
    assert caught.value.code == code

    now = [_after_entry()]
    authorization = write_guard.authorize(_windowed(write_guard, clock, lambda: now[0]))
    written: list[int] = []

    def write(authorization: Authorization, position: int, block: str) -> None:
        written.append(position)
        now[0] = after

    with pytest.raises(AuthorizationRefusedError) as caught:
        execute_authorized_blocks(
            authorization, image_sha256=IMAGE, ecu=ECU, blocks=["a", "b"], write_block=write
        )
    assert caught.value.code == code
    assert written == [0]


@pytest.mark.parametrize("raises", [True, False])
def test_a_silent_kernel_refuses(raises: bool, audit: ControlAuditLogger, clock: FakeClock) -> None:
    def answers() -> bool:
        if raises:
            raise OSError("bus down")
        return False

    write_guard = guard(audit, clock)
    with pytest.raises(AuthorizationRefusedError) as caught:
        write_guard.authorize(_windowed(write_guard, clock, _after_entry, answers=answers))
    assert caught.value.code == "kernel_silent"


def test_evidence_that_is_too_old_or_not_this_guards_refuses(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    write_guard = guard(audit, clock)
    limit = NonvolatileWriteConfig().max_pre_entry_age_seconds
    with pytest.raises(AuthorizationRefusedError) as caught:
        write_guard.authorize(_windowed(write_guard, clock, _after_entry, waited=limit + 1))
    assert caught.value.code == "pre_entry_stale"
    borrowed = _windowed(guard(audit, clock), clock, _after_entry)
    with pytest.raises(AuthorizationRefusedError) as caught:
        write_guard.authorize(borrowed)
    assert caught.value.code == "pre_entry_foreign"


@pytest.mark.parametrize("state", [s for s in ALL_STATES if s != "ignition_only"])
def test_the_check_before_entry_keeps_every_rule(
    state: VehicleStateName, audit: ControlAuditLogger, clock: FakeClock
) -> None:
    write_guard = guard(audit, clock)
    with pytest.raises(AuthorizationRefusedError):
        write_guard.check_before_entry(lambda: signals(state))
    assert write_guard.pre_entry_problem(lambda: signals(state))
    for bad in (signals(fresh=False), signals(speed=5.0), signals(speed_fresh=False)):
        assert write_guard.pre_entry_problem(partial(replace, bad))


def test_the_ecms_own_voltage_cannot_open_a_flash(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """PID 0x42 stops with the ECM's program, so it could not be rechecked."""
    own = _signals_with(SupplyVoltageReading(12.6, "obd:CONTROL_MODULE_VOLTAGE", 0.1))
    problem = guard(audit, clock).pre_entry_problem(lambda: own)
    assert problem is not None and "12 V sense" in problem
    assert not audit.path.exists()  # asking is not an attempt


def test_a_normal_key_on_battery_passes(audit: ControlAuditLogger, clock: FakeClock) -> None:
    """The truck reads 11.8-12.4 V with the key on and the engine off."""
    guard(audit, clock).authorize(request(lambda: signals(battery_voltage=11.8)))


@pytest.mark.parametrize("charge", [None, 3.0])
def test_the_ups_is_recorded_and_never_refuses(
    charge: float | None, audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """The truck's power board reports no charge at all."""
    write_guard = guard(audit, clock)
    assert write_guard.pre_entry_problem(lambda: signals(ups_soc=charge)) is None
    write_guard.authorize(request(lambda: signals(ups_soc=charge)))
    entry = json.loads(audit.path.read_text().splitlines()[-1])
    assert entry["result"] == "granted"
    assert entry["payload"]["signals"]["ups_soc_percent"] == charge


def test_a_config_that_still_sets_the_retired_ups_rules_loads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The example config shipped the keys and the model forbids unknown ones, so
    dropping them outright would have stopped an updated Pi's daemon from starting."""
    policy = NonvolatileWriteConfig.model_validate(
        {
            "ups_runtime_margin_seconds": 120.0,
            "min_ups_soc_percent": 40.0,
            "min_battery_voltage": 12.2,
        }
    )
    assert policy.min_battery_voltage == 12.2
    for key in ("ups_runtime_margin_seconds", "min_ups_soc_percent"):
        assert f"{key} is retired" in caplog.text


# --- attested evidence, for repairing a module that cannot answer ------------
#
# A write that stopped part-way leaves the ECM in the RAM kernel or with an
# erased calibration, reporting no rpm and no speed -- so ``check_before_entry``
# refuses every repair, and refusing is not the safe default: it leaves the
# module half-written for good. Operator decision 2026-12-29: *stationary* is
# attested, everything else stays measured.


def _silent() -> NonvolatileWriteSignals:
    """What the reader returns while the module is in the kernel: no OBD at all."""
    return signals(state="passive", fresh=False, speed=0.0, speed_fresh=False)


def test_an_attested_window_is_refused_for_an_ordinary_write(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """The reason attested evidence is its own kind: otherwise the engine-off
    check becomes a sentence anyone can type."""
    g = guard(audit, clock)
    evidence = g.attest_before_entry(_silent, stationary_attested_by="parked, key on")
    assert evidence.attested_by == "parked, key on"

    with pytest.raises(AuthorizationRefusedError) as caught:
        g.authorize(
            NonvolatileWriteRequest(
                image_sha256=IMAGE,
                ecu=ECU,
                operator_confirmed_image_sha256=IMAGE,
                operator_confirmed_ecu=ECU,
                read_signals=_silent,
                kernel_window=KernelWindow(evidence=evidence, kernel_answers=lambda: True),
                # repair deliberately left unset
            )
        )
    assert caught.value.code == "attested_evidence_for_a_normal_write"


def test_the_same_window_authorizes_a_repair(audit: ControlAuditLogger, clock: FakeClock) -> None:
    g = guard(audit, clock)
    evidence = g.attest_before_entry(_silent, stationary_attested_by="parked, key on")
    authorization = g.authorize(
        NonvolatileWriteRequest(
            image_sha256=IMAGE,
            ecu=ECU,
            operator_confirmed_image_sha256=IMAGE,
            operator_confirmed_ecu=ECU,
            read_signals=_silent,
            kernel_window=KernelWindow(evidence=evidence, kernel_answers=lambda: True),
            repair=True,
        )
    )
    assert authorization.image_sha256 == IMAGE


def test_attestation_is_ignored_while_the_module_still_answers(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """An unverified write can sit on an ECM that still runs its engine -- one
    that wrote every block and only failed to read them back. While OBD is
    fresh the full rule set applies and the operator's words count for nothing.
    """
    g = guard(audit, clock)
    with pytest.raises(AuthorizationRefusedError) as caught:
        g.attest_before_entry(
            lambda: signals(state="engine_running", rpm=800.0),
            stationary_attested_by="parked, honestly",
        )
    assert caught.value.code in ("engine_running", "engine_state_not_ignition_only")


def test_a_measured_check_yields_evidence_good_for_any_write(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """Fresh OBD and every rule passing: the attestation was not needed, so the
    evidence carries no ``attested_by`` and is not confined to a repair."""
    g = guard(audit, clock)
    evidence = g.attest_before_entry(signals, stationary_attested_by="parked, key on")
    assert evidence.attested_by is None


def test_a_repair_needs_words_not_an_empty_string(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).attest_before_entry(_silent, stationary_attested_by="   ")
    assert caught.value.code == "stationary_not_attested"


def test_any_speed_ever_heard_refuses_however_old(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """No age limit on purpose: a real failed flash started from a stationary
    vehicle, so a nonzero reading of any age says something else is going on."""
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).attest_before_entry(
            lambda: signals(state="passive", fresh=False, speed=30.0, speed_fresh=False),
            stationary_attested_by="parked, key on",
        )
    assert caught.value.code == "vehicle_moving"


def test_no_speed_at_all_does_not_block_a_repair(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """After a daemon restart there is no reading, which must not be fatal."""
    evidence = guard(audit, clock).attest_before_entry(
        lambda: signals(state="passive", fresh=False, speed=None, speed_fresh=False),
        stationary_attested_by="parked, key on",
    )
    assert evidence.attested_by == "parked, key on"


def test_the_ecms_own_voltage_cannot_satisfy_a_repair(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """The module in the kernel is the one that would be answering."""
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).attest_before_entry(
            lambda: _signals_with(SupplyVoltageReading(12.6, "obd:CONTROL_MODULE_VOLTAGE", 0.1)),
            stationary_attested_by="parked, key on",
        )
    assert caught.value.code == "battery_unreadable_during_write"


def test_a_flat_battery_still_refuses_a_repair(audit: ControlAuditLogger, clock: FakeClock) -> None:
    with pytest.raises(AuthorizationRefusedError) as caught:
        guard(audit, clock).attest_before_entry(
            lambda: signals(state="passive", fresh=False, battery_voltage=10.2),
            stationary_attested_by="parked, key on",
        )
    assert caught.value.code == "battery_low"


def test_the_audit_says_stationary_was_attested_not_measured(
    audit: ControlAuditLogger, clock: FakeClock
) -> None:
    """So a later reader cannot mistake an attested window for a full check."""
    g = guard(audit, clock)
    evidence = g.attest_before_entry(_silent, stationary_attested_by="parked in the driveway")
    g.authorize(
        NonvolatileWriteRequest(
            image_sha256=IMAGE,
            ecu=ECU,
            operator_confirmed_image_sha256=IMAGE,
            operator_confirmed_ecu=ECU,
            read_signals=_silent,
            kernel_window=KernelWindow(evidence=evidence, kernel_answers=lambda: True),
            repair=True,
        )
    )
    records = [json.loads(line) for line in audit.path.read_text().splitlines()]
    pre_entry = next(r for r in records if r["action"] == "nonvolatile_write.pre_entry_attested")
    assert pre_entry["payload"]["stationary_attested_by"] == "parked in the driveway"
    assert pre_entry["payload"]["stationary_measured"] is False
    granted = next(r for r in records if r["action"] == "nonvolatile_write.authorize")
    assert granted["payload"]["pre_entry"]["stationary_measured"] is False
    assert granted["payload"]["pre_entry"]["stationary_attested_by"] == "parked in the driveway"
