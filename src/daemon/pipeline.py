"""The one place the daemon's record pipeline is started (R29.12).

``run_daemon`` and the validation harness both start the same thing: the drain
that fans every record out to storage, the dashboard broadcast, the GPS, DTC
and monitor sinks and the live feature source, and the inference loop that
scores what the live source holds. The harness once hand-copied the call (and
validated a drain with no GPS sink and no storage warning, R04.13); then it
composed ``drain_kwargs``, a ``dict[str, Any]`` splatted into the
22-parameter ``drain_queue_with_broadcast``, which kept the wiring in one place
and lost its types at the seam. :class:`DrainWiring` is that wiring as a frozen
dataclass, and :func:`start_pipeline` is the one call both roots make.

What differs between them is data, not code: the daemon passes the trip hooks
(a trip end schedules a digest) and a future for a live source still being
built, and starts inference once it exists; the harness passes neither hook,
the finished source, a faster poll interval and task-name prefix of its own.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from src.alerts.emitter import AnomalyEventEmitter
from src.analysis.gps_tracker import GpsTracker, TripEnd
from src.config import CanaryConfig
from src.control.dtc_state import DtcState
from src.control.monitor_state import MonitorState
from src.daemon.broadcast import Broadcaster
from src.daemon.components import DaemonComponents
from src.daemon.drain import (
    DRAIN_POLL_INTERVAL_SECONDS,
    PipelineBarrier,
    drain_queue_with_broadcast,
)
from src.daemon.health import HealthMonitor
from src.storage.async_writer import AsyncParquetTelemetryWriter
from src.storage.parquet_writer import ParquetTelemetryWriter
from src.telemetry import TelemetryRecord
from src.vehicle.vehicle_ledger import VehicleLedgerStore

if TYPE_CHECKING:
    # Annotation only: it loads the feature pipeline, which the daemon builds
    # in a thread after it is already recording (S01.3).
    from src.features.live import LiveFeatureSource

TripHook = Callable[[Path, TripEnd], None]


@dataclass(frozen=True)
class DrainWiring:
    """What :func:`drain_queue_with_broadcast` is wired to besides the queue,
    the writer, the stop event and the live source: the sinks' targets from the
    daemon's components, the storage and queue warning thresholds from its
    config, and the trip hooks.

    The trip hooks are the daemon's own business (a trip end schedules a
    digest), so a caller that must not run one leaves them ``None``. There is
    no storage decode to wire: decoded rows are never stored (P02.8,
    ``drain.storable``).
    """

    telemetry_broadcaster: Broadcaster
    gps_tracker: GpsTracker | None
    dtc_state: DtcState
    dtc_emitter: AnomalyEventEmitter
    monitor_state: MonitorState
    monitor_emitter: AnomalyEventEmitter
    vehicle_ledger: VehicleLedgerStore
    active_session_path: Callable[[], Path]
    on_trip_complete: TripHook | None
    on_trip_unobservable: TripHook | None
    storage_path: Path
    storage_warning_mb: int | None
    queue_warning_fraction: float
    health_monitor: HealthMonitor

    @classmethod
    def of(
        cls,
        config: CanaryConfig,
        components: DaemonComponents,
        *,
        active_session_path: Callable[[], Path],
        on_trip_complete: TripHook | None = None,
        on_trip_unobservable: TripHook | None = None,
    ) -> DrainWiring:
        return cls(
            telemetry_broadcaster=components.telemetry_broadcaster,
            gps_tracker=components.gps_tracker,
            dtc_state=components.dtc_state,
            dtc_emitter=components.emitter,
            monitor_state=components.monitor_state,
            monitor_emitter=components.emitter,
            vehicle_ledger=components.vehicle_ledger,
            active_session_path=active_session_path,
            on_trip_complete=on_trip_complete,
            on_trip_unobservable=on_trip_unobservable,
            storage_path=config.collection.storage_path,
            storage_warning_mb=config.collection.storage_warning_mb,
            queue_warning_fraction=config.collection.queue_warning_fraction,
            health_monitor=components.health_monitor,
        )

    def drain(
        self,
        queue: asyncio.Queue[TelemetryRecord],
        writer: ParquetTelemetryWriter | AsyncParquetTelemetryWriter,
        stop_event: asyncio.Event,
        *,
        live_source: LiveFeatureSource | None = None,
        live_source_ready: asyncio.Future[LiveFeatureSource | None] | None = None,
        barrier: PipelineBarrier | None = None,
        poll_interval: float = DRAIN_POLL_INTERVAL_SECONDS,
    ) -> Coroutine[Any, Any, None]:
        """The drain coroutine, every wired field passed by name so a change
        of either side is a type error and not a ``TypeError`` at start."""
        return drain_queue_with_broadcast(
            queue,
            writer,
            stop_event,
            telemetry_broadcaster=self.telemetry_broadcaster,
            live_source=live_source,
            live_source_ready=live_source_ready,
            gps_tracker=self.gps_tracker,
            dtc_state=self.dtc_state,
            dtc_emitter=self.dtc_emitter,
            monitor_state=self.monitor_state,
            monitor_emitter=self.monitor_emitter,
            vehicle_ledger=self.vehicle_ledger,
            active_session_path=self.active_session_path,
            on_trip_complete=self.on_trip_complete,
            on_trip_unobservable=self.on_trip_unobservable,
            poll_interval=poll_interval,
            storage_path=self.storage_path,
            storage_warning_mb=self.storage_warning_mb,
            queue_warning_fraction=self.queue_warning_fraction,
            health_monitor=self.health_monitor,
            barrier=barrier,
        )


class InferenceRunner(Protocol):
    """``run_live_inference``'s shape: the loop that scores the live source."""

    def __call__(
        self,
        live_source: LiveFeatureSource,
        components: DaemonComponents,
        stop_event: asyncio.Event,
        /,
        *,
        tick_seconds: float | None = None,
    ) -> Coroutine[Any, Any, None]: ...


@dataclass
class Pipeline:
    """The started drain, and the way to start inference on a live source.

    The daemon starts the drain first and inference once the live source is
    built, so the two are separate calls on one handle. Both tasks are plain
    asyncio tasks: the caller owns their teardown (the daemon adopts them into
    its :class:`~src.daemon.tasks.TaskRegistry`; the harness stops them with its
    own events).
    """

    components: DaemonComponents
    drain_task: asyncio.Task[None]
    name_prefix: str = ""
    run_inference: InferenceRunner | None = None

    def start_inference(
        self,
        live_source: LiveFeatureSource,
        stop_event: asyncio.Event,
        *,
        tick_seconds: float | None = None,
    ) -> asyncio.Task[None]:
        run: InferenceRunner
        if self.run_inference is not None:
            run = self.run_inference
        else:
            from src.daemon.inference import run_live_inference

            run = run_live_inference
        return asyncio.create_task(
            run(live_source, self.components, stop_event, tick_seconds=tick_seconds),
            name=f"{self.name_prefix}inference",
        )


def start_pipeline(
    components: DaemonComponents,
    config: CanaryConfig,
    *,
    queue: asyncio.Queue[TelemetryRecord],
    writer: ParquetTelemetryWriter | AsyncParquetTelemetryWriter,
    stop_event: asyncio.Event,
    active_session_path: Callable[[], Path],
    on_trip_complete: TripHook | None = None,
    on_trip_unobservable: TripHook | None = None,
    live_source: LiveFeatureSource | None = None,
    live_source_ready: asyncio.Future[LiveFeatureSource | None] | None = None,
    barrier: PipelineBarrier | None = None,
    poll_interval: float = DRAIN_POLL_INTERVAL_SECONDS,
    name_prefix: str = "",
    run_inference: InferenceRunner | None = None,
) -> Pipeline:
    """Start the drain with the daemon's wiring (:class:`DrainWiring`) and
    return the handle that starts inference. ``live_source`` and
    ``live_source_ready`` are the drain's own pair: give the source if it
    exists, the future if it is still being built."""
    wiring = DrainWiring.of(
        config,
        components,
        active_session_path=active_session_path,
        on_trip_complete=on_trip_complete,
        on_trip_unobservable=on_trip_unobservable,
    )
    drain_task = asyncio.create_task(
        wiring.drain(
            queue,
            writer,
            stop_event,
            live_source=live_source,
            live_source_ready=live_source_ready,
            barrier=barrier,
            poll_interval=poll_interval,
        ),
        name=f"{name_prefix}drain",
    )
    return Pipeline(
        components=components,
        drain_task=drain_task,
        name_prefix=name_prefix,
        run_inference=run_inference,
    )


__all__ = [
    "DrainWiring",
    "InferenceRunner",
    "Pipeline",
    "TripHook",
    "start_pipeline",
]
