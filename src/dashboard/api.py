"""Dashboard, public observation, and authenticated control API.

The route packages separate unauthenticated status/telemetry/analysis GETs,
authenticated ``/control/*`` operations, and live WebSocket streams. Control
operations include capture and replay management, jobs, model publishing,
diagnostic requests, and volatile vehicle actions. A non-volatile ECU write
(reflash / calibration) is not a routine control operation: it goes only
through the dedicated authorization gate (``src.control.nonvolatile_write``),
which demands explicit per-operation operator permission with the vehicle
stationary and the engine off.
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from src.alerts.emitter import AnomalyEventEmitter
from src.alerts.tuning import AlertTuner
from src.analysis.gps_tracker import GpsTracker
from src.behavior.accepted_baselines import DEFAULT_ACCEPTED_BASELINES_PATH
from src.collection import tx_gate
from src.collection.capture_profiles import CaptureProfileStore
from src.collection.imu_collector import ImuHealth
from src.collection.obd_scheduler import ForcePollTrigger
from src.config import CanaryConfig
from src.control.audit import ControlAuditLogger
from src.control.capture import CaptureController
from src.control.dtc_state import DtcState
from src.control.jobs import JobController
from src.control.key_cycle_pairing import HELD, KeyCyclePairing
from src.control.monitor_state import MonitorState
from src.control.paired_devices import PairedDevices
from src.control.paired_devices import default_path as paired_devices_default_path
from src.control.profile_capture import CaptureAutostart, ProfileCaptureSession
from src.control.ram_table_keeper import RamTableKeeper
from src.control.replay_control import ReplayController
from src.control.sequence_detector import SequenceDetectorController
from src.control.updater import DEFAULT_UPDATE_PATHS, UpdatePaths
from src.daemon.behavior_live import BehaviorLiveState
from src.daemon.broadcast import Broadcaster
from src.daemon.ups import DEFAULT_UPS_KEEPALIVE_PATH, DEFAULT_UPS_STATUS_PATH
from src.dashboard.app_context import AppContext
from src.dashboard.paths import (
    DEFAULT_BINDINGS_PATH,
    DEFAULT_DIDS_PATH,
    DEFAULT_STATIC_DIR,
    DEFAULT_TEST_PROFILES_DIR,
)
from src.dashboard.readers import (
    echo_config,
    read_accepted_baselines,
    read_anomalies_since,
    read_behavior_models,
    read_bindings_for_display,
    read_can_coverage,
    read_latest_per_channel,
    read_latest_telemetry_rows,
)
from src.dashboard.routes import (
    register_control_routes,
    register_public_routes,
    register_stream_routes,
)
from src.dashboard.routes.calibration import register_calibration_routes
from src.dashboard.routes.companion_link import register_companion_link_routes
from src.dashboard.routes.ecu_flash import register_ecu_flash_routes
from src.dashboard.routes.eeprom import register_eeprom_routes
from src.dashboard.routes.pairing import register_pairing_routes
from src.dashboard.routes.ram_tables import register_ram_table_routes
from src.dashboard.routes.rom_editor import register_rom_editor_routes
from src.dashboard.routes.rom_library import register_rom_library_routes
from src.dashboard.routes.rom_maps import register_rom_routes
from src.dashboard.routes.workbench import register_workbench_routes
from src.dashboard.security import _client_is_loopback, _require_control_auth
from src.dashboard.status import (
    StatusSnapshot,
    StatusSources,
    build_status,
    compact_status,
    gather_status_sources,
)
from src.dashboard.status_errors import register_status_error_handler
from src.dashboard.version import _canary_version
from src.dashboard.websockets import _publish_on_app_loop
from src.models.feedback import FeedbackStore
from src.provisioning.gate import DEFAULT_WINDOW_PATH
from src.provisioning.reader import NetworkStatusReader
from src.storage.async_writer import AsyncParquetTelemetryWriter
from src.vehicle.vehicle_ledger import VehicleLedgerStore
from src.vehicle_state import derive_from_live_source

if TYPE_CHECKING:  # annotation only — src.daemon's package __init__ imports this module
    # Annotation only: importing it at runtime loads the whole src.daemon package (R04.8).
    from src.daemon.health import HealthMonitor
    from src.daemon.inference_metrics import InferenceTimingRecorder

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Run the key-cycle pairing tick and the RAM-table watch while the app serves.

    It watches the key even with no pairing request waiting, because a lone
    ACC -> ON -> ACC is also how the owner reopens BLE setup to change WiFi.
    """
    pairing: KeyCyclePairing | None = getattr(app.state, "pairing", None)
    if pairing is not None:
        pairing.ensure_running()
    keeper: RamTableKeeper | None = getattr(app.state, "ram_table_keeper", None)
    if keeper is not None:
        keeper.start()
    try:
        yield
    finally:
        if keeper is not None:
            await run_in_threadpool(keeper.stop)
        if pairing is not None:
            await pairing.aclose()


def create_app(
    config: CanaryConfig,
    *,
    anomalies_dir: Path,
    models_dir: Path | None = None,
    telemetry_broadcaster: Broadcaster | None = None,
    anomalies_broadcaster: Broadcaster | None = None,
    scores_broadcaster: Broadcaster | None = None,
    emitter: AnomalyEventEmitter | None = None,
    behavior_models_path: Path | None = None,
    accepted_baselines_path: Path = DEFAULT_ACCEPTED_BASELINES_PATH,
    bindings_path: Path = DEFAULT_BINDINGS_PATH,
    dids_path: Path = DEFAULT_DIDS_PATH,
    test_profiles_dir: Path = DEFAULT_TEST_PROFILES_DIR,
    static_dir: Path | None = None,
    enable_dev_cors: bool = False,
    capture_controller: CaptureController | None = None,
    job_controller: JobController | None = None,
    replay_controller: ReplayController | None = None,
    control_broadcaster: Broadcaster | None = None,
    audit_logger: ControlAuditLogger | None = None,
    control_token: str | None = None,
    feedback_store: FeedbackStore | None = None,
    vehicle_ledger_store: VehicleLedgerStore | None = None,
    alert_tuner: AlertTuner | None = None,
    health_monitor: HealthMonitor | None = None,
    behavior_live: BehaviorLiveState | None = None,
    dtc_state: DtcState | None = None,
    monitor_state: MonitorState | None = None,
    gps_tracker: GpsTracker | None = None,
    #: The IMU collector's counters for ``/status.imu`` (H02.5).
    imu_health: ImuHealth | None = None,
    sequence_detector_controller: SequenceDetectorController | None = None,
    #: Bridges `trigger_poll` into the OBD collector loop (`None` in tests
    #: that don't wire the live collector — the route reports 503).
    force_poll_trigger: ForcePollTrigger | None = None,
    #: Live writer, so arming tuning mode can quarantine the capture into a
    #: ``_tuning-*`` session (engine-tuning-support.md 1.2).
    storage_writer: AsyncParquetTelemetryWriter | None = None,
    capture_profile_store: CaptureProfileStore | None = None,
    ups_status_path: Path = DEFAULT_UPS_STATUS_PATH,
    ups_keepalive_path: Path = DEFAULT_UPS_KEEPALIVE_PATH,
    #: BLE provisioning window (``src/provisioning/gate.py``).
    provision_window_path: Path = DEFAULT_WINDOW_PATH,
    #: Cached ``nmcli``/``ip`` reads behind ``GET /control/network`` and
    #: ``/status.network`` (P2.3). ``None`` (tests, bare apps) reports them as
    #: not wired; the daemon passes one.
    network_reader: NetworkStatusReader | None = None,
    #: The root ``canary-provision`` service's WiFi socket behind
    #: ``/control/network/wifi`` (``src/provisioning/netsock.py``); ``None`` is
    #: ``$CANARY_NETWORK_SOCKET`` or ``/run/canary/network.sock``.
    network_socket_path: Path | None = None,
    #: Software-update request/status files (``src/control/updater.py``).
    update_paths: UpdatePaths = DEFAULT_UPDATE_PATHS,
    #: Phones and laptops with their own control tokens (P2.4); ``None`` uses
    #: ``paired_devices.json`` beside the control state.
    paired_devices: PairedDevices | None = None,
    #: Key-cycle pairing over ``paired_devices``; ``None`` builds one that
    #: watches ``live_source``. Tests inject one with a scripted key.
    pairing: KeyCyclePairing | None = None,
    #: C08 — live-inference scheduler timing for ``/status``
    #: ``detectors.inference`` (``None`` in tests that don't run inference).
    inference_timing: InferenceTimingRecorder | None = None,
    live_source: Any = None,
    #: R03.5 — the daemon's capture lifecycle and autostart, shared with its
    #: shutdown path. ``None`` builds them over the components above.
    profile_capture: ProfileCaptureSession | None = None,
    capture_autostart: CaptureAutostart | None = None,
) -> FastAPI:
    """Build a stateless FastAPI app over the configured paths.

    Routes delegate to pure helpers so the same logic is unit-testable
    without spinning up the web stack. The broadcasters power the
    WebSocket streams (5.4); pass ``None`` and those endpoints will
    accept connections but never emit (useful in tests or when the
    daemon isn't producing yet).

    ``behavior_models_path`` defaults to ``config.daemon.behavior_models``
    (P02.12), which the daemon has scoped to the vehicle, never the repo-level
    ``data/behavior_models.yaml``.
    """
    if behavior_models_path is None:
        behavior_models_path = config.daemon.behavior_models
    app = FastAPI(title="CANary", version=_canary_version(), lifespan=_lifespan)
    # A control-layer refusal (``StatusError``) answers with its own status and
    # body from any route, so no route re-raises one as an HTTPException by hand.
    register_status_error_handler(app)
    if enable_dev_cors:
        # `pnpm dev` serves the SPA on :5173 and proxies the backend.
        # Add CORS so a developer can also hit the backend directly from
        # the browser without going through the Vite proxy. Production
        # serves the SPA from the same origin and doesn't need CORS.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    resolved_control_token = (
        os.environ.get(config.daemon.control_token_env) if control_token is None else control_token
    )
    if capture_profile_store is None and profile_capture is not None:
        # One store for the routes and the lifecycle they drive.
        capture_profile_store = profile_capture.profile_store
    resolved_capture_profile_store = capture_profile_store or CaptureProfileStore.for_config(
        config, behavior_models_path
    )
    session = profile_capture or ProfileCaptureSession(
        storage_writer=storage_writer,
        capture_controller=capture_controller,
        profile_store=resolved_capture_profile_store,
        health_monitor=health_monitor,
    )
    autostart = capture_autostart or CaptureAutostart.standard(
        session, live_source, lambda: replay_controller
    )
    telemetry_bus = telemetry_broadcaster or Broadcaster()
    anomalies_bus = anomalies_broadcaster or Broadcaster()
    scores_bus = scores_broadcaster or Broadcaster()
    control_bus = control_broadcaster or Broadcaster()
    # Stash them on app.state so producer threads / app extensions can reach
    # the same instances after construction.
    app.state.telemetry_broadcaster = telemetry_bus
    app.state.anomalies_broadcaster = anomalies_bus
    app.state.scores_broadcaster = scores_bus
    app.state.control_broadcaster = control_bus
    app.state.control_loop = None
    # Read by the shared control-auth dependency (src/dashboard/security.py),
    # so every guarded route accepts paired-device tokens without wiring.
    app.state.paired_devices = paired_devices or PairedDevices(
        paired_devices_default_path(config.daemon.state_dir)
    )

    def publish_control_event(action: str, result: str, payload: dict[str, Any]) -> None:
        event = (
            audit_logger.record(action=action, result=result, payload=payload)
            if audit_logger is not None
            else {
                "action": action,
                "result": result,
                "payload": payload,
            }
        )
        _publish_on_app_loop(control_bus, event, getattr(app.state, "control_loop", None))

    def live_vehicle_state() -> str | None:
        if live_source is None:
            return None
        vehicle = derive_from_live_source(live_source, replay_controller=replay_controller)
        # Key-on without the engine shows only as the ECM answering OBD. While
        # passive, CANary is not asking, so no verdict is evidence of the key.
        if vehicle.passive:
            own = tx_gate.ecm_session_owner() == "ram_tables"
            return HELD if own else "passive"
        return vehicle.state

    app.state.pairing = pairing or KeyCyclePairing(
        app.state.paired_devices,
        live_vehicle_state,
        window_path=provision_window_path,
        publish=publish_control_event,
    )
    # The one record every register_* below reads (R29.6): each argument above
    # is spelled out here once, and a route takes what it needs as ``ctx.<name>``.
    ctx = AppContext(
        config=config,
        anomalies_dir=anomalies_dir,
        behavior_models_path=behavior_models_path,
        accepted_baselines_path=accepted_baselines_path,
        bindings_path=bindings_path,
        dids_path=dids_path,
        test_profiles_dir=test_profiles_dir,
        ups_status_path=ups_status_path,
        ups_keepalive_path=ups_keepalive_path,
        provision_window_path=provision_window_path,
        update_paths=update_paths,
        resolved_control_token=resolved_control_token,
        publish_control_event=publish_control_event,
        telemetry_bus=telemetry_bus,
        anomalies_bus=anomalies_bus,
        scores_bus=scores_bus,
        control_bus=control_bus,
        profile_store=resolved_capture_profile_store,
        session=session,
        autostart=autostart,
        paired_devices=app.state.paired_devices,
        pairing=app.state.pairing,
        models_dir=models_dir,
        emitter=emitter,
        capture_controller=capture_controller,
        job_controller=job_controller,
        replay_controller=replay_controller,
        audit_logger=audit_logger,
        feedback_store=feedback_store,
        alert_tuner=alert_tuner,
        vehicle_ledger_store=vehicle_ledger_store,
        sequence_detector_controller=sequence_detector_controller,
        force_poll_trigger=force_poll_trigger,
        storage_writer=storage_writer,
        health_monitor=health_monitor,
        behavior_live=behavior_live,
        dtc_state=dtc_state,
        monitor_state=monitor_state,
        gps_tracker=gps_tracker,
        imu_health=imu_health,
        live_source=live_source,
        inference_timing=inference_timing,
        network_reader=network_reader,
        network_socket_path=network_socket_path,
    )
    # `SessionDir` resolves against the app's context.
    app.state.app_context = ctx

    register_public_routes(app, ctx)
    register_control_routes(app, ctx)
    register_rom_routes(app, ctx)
    register_rom_library_routes(app, ctx)
    # The flash surface (W10). No job is built here: entering the bootloader
    # needs the GPL kernel's encryption and the ECU's SecurityAccess keyset,
    # neither of which is in this repository. The routes answer with that
    # reason rather than 404, so "cannot flash" is distinguishable from
    # "feature missing".
    register_ecu_flash_routes(app, ctx)
    # What a ROM backup does not hold (W14). Read only.
    register_eeprom_routes(app, ctx)
    # The volatile sibling (W11): the same images, sent to RAM instead.
    register_ram_table_routes(app, ctx)
    # After the library: the editor's images are its (app.state.rom_library).
    register_rom_editor_routes(app, ctx)
    if config.companion.enabled:
        # Companion mode (a laptop linked to a Pi): the library's sessions are
        # this daemon's session store (config validator), and /companion/*
        # syncs, publishes and names the linked Pi.
        register_companion_link_routes(app, ctx)
    register_calibration_routes(app, ctx)
    register_workbench_routes(app, ctx)
    register_pairing_routes(app, ctx)
    register_stream_routes(app, ctx)

    # Serve the built SPA from /. The mount is added last so the API routes
    # above always win when their paths overlap. ``html=True`` serves
    # ``index.html`` for ``/`` (and any directory); it is NOT a fallback for
    # unmatched paths: an unknown path is a 404. The dashboard relies on that:
    # a stale tab's vanished chunk hash must 404 so its dynamic import
    # rejects into the Reload notice (R28.6), and the client routes by hash
    # (#wb/...), so it needs no path fall-through.
    # tests/test_dashboard_api.py::test_a_vanished_asset_is_a_404_not_the_index
    chosen_static = static_dir if static_dir is not None else DEFAULT_STATIC_DIR
    if chosen_static.exists():
        app.mount("/", StaticFiles(directory=str(chosen_static), html=True), name="spa")
    else:
        log.info(
            "static dir not built; SPA not mounted",
            extra={"static_dir": str(chosen_static)},
        )

    return app


__all__ = [
    "DEFAULT_BINDINGS_PATH",
    "DEFAULT_DIDS_PATH",
    "DEFAULT_STATIC_DIR",
    "DEFAULT_TEST_PROFILES_DIR",
    "StatusSnapshot",
    "StatusSources",
    "build_status",
    "compact_status",
    "create_app",
    "echo_config",
    "gather_status_sources",
    "_client_is_loopback",
    "_require_control_auth",
    "read_accepted_baselines",
    "read_anomalies_since",
    "read_behavior_models",
    "read_bindings_for_display",
    "read_can_coverage",
    "read_latest_per_channel",
    "read_latest_telemetry_rows",
]
