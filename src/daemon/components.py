from __future__ import annotations

import asyncio
import functools
import logging
import os
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.alerts.emitter import AnomalyEventEmitter
from src.alerts.event_logger import AnomalyEventLogger
from src.alerts.events import AnomalyEvent
from src.alerts.notifier import Notifier
from src.alerts.tuning import AlertTuner, load_tuning_config
from src.analysis.gps_tracker import GpsTracker
from src.collection.imu_collector import ImuHealth
from src.collection.obd_scheduler import ForcePollTrigger, FreezeFrameTrigger
from src.config import CanaryConfig, DetectorRole
from src.control.audit import ControlAuditLogger
from src.control.capture import CaptureController
from src.control.dtc_state import DEFAULT_STALE_AFTER_SECONDS as DEFAULT_DTC_STALE_AFTER_SECONDS
from src.control.dtc_state import DtcState
from src.control.jobs import JobController
from src.control.monitor_state import (
    DEFAULT_STALE_AFTER_SECONDS as DEFAULT_MONITOR_STALE_AFTER_SECONDS,
)
from src.control.monitor_state import MonitorState
from src.control.replay_control import ReplayController
from src.control.sequence_detector import SequenceDetectorController
from src.daemon.behavior_live import BehaviorLiveState
from src.daemon.broadcast import Broadcaster
from src.daemon.health import HealthMonitor
from src.daemon.idle_shutdown import IdleShutdownMonitor
from src.daemon.inference_metrics import InferenceTimingRecorder
from src.models.fusion import PersistenceGate
from src.models.manager import ModelManager, manager_for_artifact
from src.models.role_gate import DetectorRoleGate
from src.models.sequence_registry import resolve_sequence_backend
from src.storage.async_writer import AsyncParquetTelemetryWriter
from src.vehicle.vehicle_ledger import VehicleLedgerStore

if TYPE_CHECKING:
    from src.control.profile_capture import CaptureAutostart, ProfileCaptureSession
    from src.features.live import LiveFeatureSource

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Assembled state
# ---------------------------------------------------------------------------


@dataclass
class DaemonComponents:
    """Long-lived objects the daemon stitches together.

    Held in one record so a test can construct + inspect them without
    starting any background tasks. The real `run_daemon` builds one of
    these, then starts the asyncio tasks that drive them.
    """

    config: CanaryConfig
    telemetry_broadcaster: Broadcaster
    anomalies_broadcaster: Broadcaster
    scores_broadcaster: Broadcaster
    control_broadcaster: Broadcaster
    event_logger: AnomalyEventLogger
    audit_logger: ControlAuditLogger
    emitter: AnomalyEventEmitter
    #: ntfy pusher (Task 5.2) — ships disabled by default (see
    #: ``NotificationsConfig``); the emitter uses this for critical alerts
    #: (5.3) and the trip-end hook uses it for the digest push (5.5).
    notifier: Notifier
    model_managers: dict[str, ModelManager[Any]]
    alert_tuner: AlertTuner
    health_monitor: HealthMonitor
    #: Shared across every tick of ``run_live_inference`` (IF/LSTM/behavior
    #: keys all latch on this one instance) — held here, not as a local
    #: inside the inference loop, so ``ReplayController`` can reach it and
    #: reset it on the replay boundary (Phase 7.1).
    persistence_gate: PersistenceGate
    #: A06.5 — effective detector roles: ``models.roles`` demoted to
    #: ``evidence`` for any ``alert``-configured detector whose served
    #: artifact has no accepted alert-budget verdict beside it. The emitter
    #: reads it per event, the live detectors stamp their fusion sources from
    #: it, and ``/status`` ``health.detector_roles`` shows configured vs
    #: effective with the reason. Built by :func:`build_components` and bound
    #: to the record there, so it exists wherever the record does (R29.12).
    role_gate: DetectorRoleGate
    #: Subprocess jobs (retrain, refit, online training); the control routes and
    #: the online-training scheduler share this one instance. Always built.
    job_controller: JobController
    #: GPS live-state + trip odometer. Built whether or not GPS is enabled
    #: (D03.29): trips end from vehicle speed first, so a GPS-less install
    #: still digests. Always built.
    gps_tracker: GpsTracker
    #: ``model_type`` of the active sequence-detector slot (e.g.
    #: ``"lstm_autoencoder"``), or ``None`` when no sequence detector is
    #: enabled. The serve loop looks up its manager by this key, so switching
    #: backbones is a config change, not a code change.
    sequence_model_type: str | None = None
    behavior_live: BehaviorLiveState = field(default_factory=BehaviorLiveState)
    #: Cached latest DTC report + per-session diff/sidecar state (Task 1.4).
    dtc_state: DtcState = field(default_factory=DtcState)
    #: Cached latest Mode 06 monitor sweep + per-session misfire diff (Task 3.1).
    monitor_state: MonitorState = field(default_factory=MonitorState)
    #: Shared flag bridging ``dtc_state`` (asyncio DTC sink) and the OBD
    #: collector loop (its own thread) — a new stored DTC requests a one-shot
    #: Mode 02 freeze-frame read (Task 3.3). Same instance is threaded into
    #: both ``dtc_state`` (constructed below) and the collector's
    #: ``CanObdSpec`` (``_default_collectors``, via ``run_daemon``).
    freeze_frame_trigger: FreezeFrameTrigger = field(default_factory=FreezeFrameTrigger)
    #: Bridges the ``trigger_poll`` control route (asyncio) and the OBD
    #: collector loop (its own thread) — forces specific channels due on the
    #: collector's next tick instead of waiting out their tier cadence.
    #: Threaded into the collector's ``CanObdSpec`` the same way
    #: ``freeze_frame_trigger`` is (``_default_collectors``, via
    #: ``run_daemon``); inert (never consumed) when the OBD source isn't
    #: ``canable``.
    force_poll_trigger: ForcePollTrigger = field(default_factory=ForcePollTrigger)
    #: Vehicle maintenance/intervention ledger (Task 3.1) — a new stored DTC
    #: (Task 3.4) and operator/MCP writes both append here.
    vehicle_ledger: VehicleLedgerStore = field(default_factory=VehicleLedgerStore)
    #: C08 — per-tick stage timing, loop lateness and overload counters for
    #: the live-inference scheduler; written by ``run_live_inference`` (loop
    #: only), read by ``/status`` ``detectors.inference``.
    inference_timing: InferenceTimingRecorder = field(default_factory=InferenceTimingRecorder)
    #: The IMU collector's counters for ``/status.imu`` (H02.5). Optional because
    #: the feature is: ``None`` when ``hardware.imu.enabled`` is false.
    imu_health: ImuHealth | None = None
    #: Escalates a sustained parked-with-power state to a poweroff (spec
    #: §3.7.6). Optional because the feature is: ``None`` when
    #: ``IdleShutdownConfig.enabled`` is false, which is the shipped default --
    #: the inference tick then skips it entirely.
    idle_shutdown: IdleShutdownMonitor | None = None
    #: Set once this process may load its own copy of the models: the scoring
    #: child has loaded its copy, or there is no child. Importing PyTorch from a
    #: cold SD card holds the interpreter lock for as long as the libraries take
    #: to read: 18 s on the truck's Pi (2026-12-29), with every thread stopped,
    #: the CAN reader included. After the child has read them it is 0.25 s
    #: (H10.5). ``run_live_inference`` sets it; ``poll_model_managers`` waits.
    own_models_may_load: asyncio.Event = field(default_factory=asyncio.Event)
    #: The next three are what a root wires in, not what the record is built
    #: from (R29.12). Each stays ``None`` in a root that has none of it (the
    #: validation harness, a unit test), and a consumer's ``None`` branch is that
    #: root's behaviour, not a window to be careful about. ``run_daemon`` wires
    #: the writer before any task starts, and the live source and the replay
    #: controller before inference and the HTTP app do (pinned by
    #: ``tests/test_daemon_components.py``).
    #:
    #: The daemon's one durable Parquet writer, built by ``run_daemon`` (or
    #: handed to it) and by the validation harness, because opening one creates
    #: the session directory, which a bare record must not. ``None`` in tests
    #: that never wire storage. Task 1.1 follow-up: lets ``run_live_inference``
    #: persist derived performance channels through the *same* writer
    #: ``run_storage_sink`` uses, instead of a second Parquet-writing path.
    storage_writer: AsyncParquetTelemetryWriter | None = None
    #: Shared live telemetry state used by inference and the dashboard's
    #: no-I/O vehicle-state classification. Built in a thread after collection
    #: is already running (~14 s on a cold boot), and ``None`` for good when
    #: ``enable_live_inference`` is off or the build fails: the daemon then
    #: records without live inference. So ``None`` means "no live inference",
    #: never "not wired yet" -- inference only starts once this exists.
    live_source: LiveFeatureSource | None = None
    #: Runtime replay of a stored session. Needs the live source it resets at
    #: each replay boundary, so ``run_daemon`` builds it right after that, still
    #: before inference and the HTTP app. ``None`` in the validation harness and
    #: in bare records: a root with no runtime replay. The retention sweeper
    #: starts before it exists and reads this each pass; a replay cannot be
    #: running then.
    replay_controller: ReplayController | None = None
    #: The capture window controller. Its session path is the writer's, read
    #: when a capture starts, so it needs no writer to be built: a record with
    #: none answers "no current session" instead of being ``None``.
    capture_controller: CaptureController = field(init=False)
    #: Live read/swap of the active sequence-detector backbone; it holds this
    #: record (it swaps ``model_managers`` and ``sequence_model_type``), so it is
    #: built in ``__post_init__``.
    sequence_detector_controller: SequenceDetectorController = field(init=False)

    def __post_init__(self) -> None:
        self.sequence_detector_controller = SequenceDetectorController(self)
        self.capture_controller = CaptureController(self._recording_root)

    def _recording_root(self) -> Path | None:
        """The directory the writer is filling now, or ``None`` with no writer."""
        writer = self.storage_writer
        return None if writer is None else writer.paths.root


@dataclass(frozen=True)
class CaptureLifecycle:
    """The profile-capture lifecycle the daemon's HTTP app and its shutdown share.

    Only ``run_daemon`` can build it: the session needs the writer, and the
    autostart needs the live source, which is built after collection starts
    (R03.5). It is not a field of :class:`DaemonComponents` because it exists
    only from that point: ``serve_in_background`` requires one, so an app that
    would build a private pair, with a capture's start epoch held where shutdown
    never looks (``loss_epoch_start: None``), cannot be started.
    """

    session: ProfileCaptureSession
    autostart: CaptureAutostart


def build_components(config: CanaryConfig, *, load_models: bool = True) -> DaemonComponents:
    """Construct all long-lived components from config.

    ``load_models=False`` builds the model managers empty: the daemon's
    ``poll_model_managers`` loads them off the event loop once collection is
    running, instead of making every record wait for a model read.
    """
    telemetry_bus = Broadcaster(queue_size=config.daemon.broadcaster_queue_size)
    anomalies_bus = Broadcaster(queue_size=config.daemon.broadcaster_queue_size)
    scores_bus = Broadcaster(queue_size=config.daemon.broadcaster_queue_size)
    control_bus = Broadcaster(queue_size=config.daemon.broadcaster_queue_size)

    event_logger = AnomalyEventLogger(config.daemon.anomalies_dir)
    audit_logger = ControlAuditLogger(config.daemon.audit_log)
    tuner = AlertTuner(load_tuning_config(config.daemon.tuning_config))
    notifier = Notifier(config.notifications)
    role_gate = DetectorRoleGate(
        config.models.roles.by_source(),
        forward_every_n_ticks=config.models.sequence_forward_every_n_ticks,
    )
    emitter = _make_broadcasting_emitter(
        event_logger,
        anomalies_bus,
        tuner=tuner,
        min_seconds_between_events=config.alerts.min_seconds_between_events,
        notifier=notifier,
        notify_min_severity=config.notifications.min_severity,
        notify_max_pushes_per_session=config.notifications.max_pushes_per_session,
        # Learned detectors through the artifact role gate; deterministic
        # sources (committees) at their configured role.
        roles=_LayeredRoles(role_gate, config.models.roles.deterministic_by_source()),
    )
    model_managers = _load_model_managers(config, load=load_models)
    alerts_cfg = config.alerts
    persistence_gate = PersistenceGate(
        alerts_cfg.min_consecutive_ticks,
        window=alerts_cfg.persistence_window_ticks,
        window_seconds=alerts_cfg.persistence_window_seconds,
    )
    freeze_frame_trigger = FreezeFrameTrigger()

    components = DaemonComponents(
        config=config,
        telemetry_broadcaster=telemetry_bus,
        anomalies_broadcaster=anomalies_bus,
        scores_broadcaster=scores_bus,
        control_broadcaster=control_bus,
        event_logger=event_logger,
        audit_logger=audit_logger,
        emitter=emitter,
        notifier=notifier,
        model_managers=model_managers,
        sequence_model_type=_sequence_model_type(config),
        alert_tuner=tuner,
        health_monitor=HealthMonitor(),
        persistence_gate=persistence_gate,
        role_gate=role_gate,
        job_controller=_make_job_controller(config),
        # D03.29: built whether or not GPS is enabled -- trip ends come from
        # vehicle speed first, so a GPS-less install still digests.
        gps_tracker=GpsTracker(state_path=config.daemon.trip_state),
        behavior_live=BehaviorLiveState(),
        dtc_state=DtcState(
            stale_after_seconds=max(
                config.collection.obd_dtc_poll_interval_seconds * 3,
                DEFAULT_DTC_STALE_AFTER_SECONDS,
            ),
            catalog_db=config.daemon.catalog_db,
            freeze_frame_trigger=freeze_frame_trigger,
        ),
        monitor_state=MonitorState(
            stale_after_seconds=max(
                config.collection.obd_monitor_poll_interval_seconds * 3,
                DEFAULT_MONITOR_STALE_AFTER_SECONDS,
            ),
        ),
        freeze_frame_trigger=freeze_frame_trigger,
        vehicle_ledger=VehicleLedgerStore(config.daemon.vehicle_ledger),
        imu_health=ImuHealth() if config.hardware.imu.enabled else None,
        idle_shutdown=(
            IdleShutdownMonitor.from_config(config.collection.idle_shutdown)
            if config.collection.idle_shutdown.enabled
            else None
        ),
    )
    # The gate resolves a source's served model through the assembled record
    # (``model_managers`` + the live ``sequence_model_type``), so it binds after.
    role_gate.bind(
        functools.partial(_loaded_for_source, components),
        on_change=functools.partial(components.health_monitor.set_detector_block, "detector_roles"),
    )
    return components


class _LayeredRoles(Mapping[str, DetectorRole]):
    """The artifact role gate's effective roles, then deterministic sources'
    configured roles (``DetectorRolesConfig.deterministic_by_source``)."""

    def __init__(
        self, gate: Mapping[str, DetectorRole], deterministic: Mapping[str, DetectorRole]
    ) -> None:
        self._gate = gate
        self._deterministic = dict(deterministic)

    @property
    def gate(self) -> Mapping[str, DetectorRole]:
        return self._gate

    def __getitem__(self, source: str) -> DetectorRole:
        if source in self._deterministic:
            return self._deterministic[source]
        return self._gate[source]

    def __iter__(self) -> Iterator[str]:
        yield from self._gate
        yield from (s for s in self._deterministic if s not in self._gate)

    def __len__(self) -> int:
        return len(set(self._gate) | set(self._deterministic))


def _loaded_for_source(components: DaemonComponents, source: str) -> Any:
    """The ``LoadedModel`` serving event source ``source`` right now. Both
    sequence backbones publish as ``lstm_autoencoder``; their manager is keyed
    by the active ``sequence_model_type``, which a live backbone swap changes."""
    key = components.sequence_model_type if source == "lstm_autoencoder" else source
    manager = components.model_managers.get(key) if key is not None else None
    return None if manager is None else manager.current


def canary_config_path() -> Path:
    """The config file this daemon was started from: ``$CANARY_CONFIG``, else
    ``canary.yaml`` in the working directory. The job controller's children and
    the config hot-reloader (:func:`src.daemon.polling.poll_config`) both read
    it, so the default is written once (R29.12)."""
    return Path(os.environ.get("CANARY_CONFIG", "canary.yaml"))


def _make_job_controller(config: CanaryConfig) -> JobController:
    repo_root = Path.cwd()
    config_path = canary_config_path()
    python = repo_root / ".venv" / "bin" / "python"
    if not python.exists():
        python = Path(sys.executable)
    return JobController(
        config=config,
        repo_root=repo_root,
        config_path=config_path,
        jobs_dir=config.daemon.jobs_dir,
        python=python,
    )


def _make_broadcasting_emitter(
    logger: AnomalyEventLogger,
    anomalies_bus: Broadcaster,
    *,
    tuner: AlertTuner | None = None,
    min_seconds_between_events: float = 1.0,
    notifier: Notifier | None = None,
    notify_min_severity: float = 0.8,
    notify_max_pushes_per_session: int = 3,
    roles: Mapping[str, DetectorRole] | None = None,
) -> AnomalyEventEmitter:
    """Wrap ``AnomalyEventLogger`` so every persisted event is also published
    on the broadcaster — keeps the logger-as-source-of-truth + the live-push
    paths in lockstep through one call site."""

    class _BroadcastingLogger:
        """Stand-in that mirrors AnomalyEventLogger's surface but also publishes."""

        def __init__(self, inner: AnomalyEventLogger, bus: Broadcaster) -> None:
            self._inner = inner
            self._bus = bus

        def log(self, event: AnomalyEvent) -> Path:
            path = self._inner.log(event)
            self._bus.publish(event.to_dict())
            return path

        def close(self) -> None:
            self._inner.close()

    # AnomalyEventEmitter just needs `.log(event)`; duck-type satisfies it.
    return AnomalyEventEmitter(
        _BroadcastingLogger(logger, anomalies_bus),  # type: ignore[arg-type]
        tuner=tuner,
        min_seconds_between_events=min_seconds_between_events,
        notifier=notifier,
        notify_min_severity=notify_min_severity,
        notify_max_pushes_per_session=notify_max_pushes_per_session,
        roles=roles,
    )


def _load_model_managers(
    config: CanaryConfig, *, load: bool = True
) -> dict[str, ModelManager[Any]]:
    """Build one ``ModelManager`` per active detector, loading the initial
    artifact if present. Missing artifacts are fine — the manager keeps polling,
    and ``current`` is ``None`` until something lands.

    Two detector roles: the always-on row-wise Isolation Forest, and one
    *selectable* sequence detector resolved from the
    :mod:`~src.models.sequence_registry` (GRU-D LSTM today; a TCN later). The
    sequence manager is keyed by its ``model_type`` so the published anomaly
    source and dashboard vocab stay stable across backbones.
    """
    managers: dict[str, ModelManager[Any]] = {}

    if config.models.isolation_forest.enabled:
        if_path = config.daemon.models_dir / config.daemon.isolation_forest_artifact
        managers["isolation_forest"] = manager_for_artifact(
            if_path,
            functools.partial(_load_isolation_forest, config=config),
            model_type="isolation_forest",
            load=load,
        )

    backend = resolve_sequence_backend(config)
    if backend is not None:
        missing = backend.missing_requirements()
        if missing:
            log.warning(
                "sequence detector %s enabled but %s unavailable; skipping ModelManager",
                backend.model_type,
                ", ".join(missing),
            )
        else:
            managers[backend.model_type] = manager_for_artifact(
                backend.artifact_path(config),
                backend.load_model,
                model_type=backend.model_type,
                load=load,
            )
    return managers


def _load_isolation_forest(artifact_path: Path, *, config: CanaryConfig | None = None) -> Any:
    """:func:`src.models.isolation_forest.load_isolation_forest_model`, imported
    when an artifact is first loaded.

    The module pulls in the feature pipeline and normalization (the FSM limits
    no longer bring pdfplumber, R26.6). ``build_components`` runs on the main
    thread before any collector (S01.3); with ``load=False`` the first load is
    the model poller's, in a thread, and so is this import.

    A04.6: with ``config`` (already profile-scoped by ``main``), the trained
    features are checked against the same feature policy training applies —
    the bindings catalog and the serving capture profile's DIDs — and the
    violations are named on ``/status``.
    """
    from src.models.isolation_forest import load_isolation_forest_model

    policy = None
    if config is not None:
        try:
            from src.collection.capture_profiles import (
                CaptureProfileSources,
                serving_mode01_channels,
                serving_mode22_dids,
            )
            from src.decode.dids import load_repo_did_map
            from src.decode.engineering import repo_bindings
            from src.features.feature_policy import FeaturePolicy

            policy = FeaturePolicy(
                bindings=repo_bindings(),
                serving_dids=serving_mode22_dids(
                    CaptureProfileSources.of(config.daemon), config.collection
                ),
                serving_mode01=serving_mode01_channels(
                    CaptureProfileSources.of(config.daemon), config.collection
                ),
                # The catalog the live source decodes DIDs with
                # (inference.build_live_feature_source: the repo dids.yaml).
                did_map=load_repo_did_map(),
            )
        except Exception:  # noqa: BLE001 — the audit is advisory; the model still loads
            log.exception("isolation_forest feature-policy audit unavailable")
    return load_isolation_forest_model(artifact_path, feature_policy=policy)


def _sequence_model_type(config: CanaryConfig) -> str | None:
    """``model_type`` of the configured sequence detector, or ``None`` if off."""
    backend = resolve_sequence_backend(config)
    return backend.model_type if backend is not None else None


# ---------------------------------------------------------------------------
# Queue draining with broadcaster fan-out

__all__ = [
    "CaptureLifecycle",
    "DaemonComponents",
    "build_components",
]
