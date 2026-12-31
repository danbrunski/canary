from __future__ import annotations

import asyncio
import functools
import importlib
import logging
from collections.abc import Callable, Sequence
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.collection import tuning_profile, tx_gate
from src.collection.capture_profiles import CaptureProfileStore
from src.collection.measurement_feed import MEASUREMENT_FEED
from src.collection.record_arming import RecordArmingGate
from src.config import CanaryConfig
from src.control.capture_autostart import autostart_state_path
from src.control.capture_finalize import finalize_interrupted_capture
from src.control.profile_capture import (
    CaptureAutostart,
    ProfileCaptureSession,
)
from src.control.queued_update import QueuedUpdateRunner, queued_update_path
from src.control.replay_control import ReplayController
from src.control.unverified_write import hold_for_repair
from src.decode.bindings import load_bindings
from src.paths import BINDINGS_YAML as DEFAULT_BINDINGS_PATH
from src.storage.async_writer import AsyncParquetTelemetryWriter, ensure_async_writer
from src.storage.capture_manifest import recover_interrupted_capture
from src.storage.parquet_writer import ParquetTelemetryWriter
from src.storage.sessions import last_heard, latest_session
from src.telemetry import TelemetryRecord
from src.vehicle_state import derive_from_live_source

from .components import CaptureLifecycle, DaemonComponents, build_components, canary_config_path
from .drain import PipelineBarrier
from .gc_pauses import watch_gc_pauses
from .ingress import LiveIngress
from .online_training import run_online_training_scheduler
from .pipeline import DrainWiring, start_pipeline
from .polling import (
    poll_behavior_models,
    poll_bus_budget_ttl,
    poll_config,
    poll_model_managers,
    poll_passive_ttl,
)
from .retention import _active_replay_dir, run_retention_sweeper
from .server import serve_in_background
from .tasks import Group, TaskRegistry

if TYPE_CHECKING:
    from src.analysis.gps_tracker import TripEnd
    from src.collection.can_collector import CanReceiveStats
    from src.collection.queueing import CollectorHandoffStats
    from src.daemon.health import HealthMonitor
    from src.features.live import LiveFeatureSource
    from src.startup import StartupTimeline

log = logging.getLogger(__name__)

DRAIN_SHUTDOWN_SECONDS = 5.0


def _vehicle_state_name(components: DaemonComponents) -> str | None:
    """The live verdict, or ``None`` while no live source exists to give one."""
    if components.live_source is None:
        return None
    return derive_from_live_source(
        components.live_source, replay_controller=components.replay_controller
    ).state


def build_live_feature_source(components: DaemonComponents) -> LiveFeatureSource:
    """:func:`src.daemon.inference.build_live_feature_source`, imported on first call.

    ``src.daemon.inference`` pulls in the pandas feature pipeline, the decode
    layer and the scoring worker. Imported at this module's top it loaded on
    the main thread before any collector ran; called from
    :func:`_build_live_source_off_loop` it loads in that thread (S01.3).
    """
    from .inference import build_live_feature_source as _build

    source = _build(components)
    # A restart forgets when the bus last spoke; the newest session knows
    # (``can_freshness_seconds`` then says "silent for 3 h", not null).
    latest = latest_session(components.config.collection.storage_path)
    heard = None if latest is None else last_heard(latest, ("can",))
    if heard is not None:
        source.seed_bus_last_heard(heard)
    return source


async def run_live_inference(
    live_source: LiveFeatureSource,
    components: DaemonComponents,
    stop_event: asyncio.Event,
    *,
    tick_seconds: float | None = None,
) -> None:
    """:func:`src.daemon.inference.run_live_inference`, imported on first call.

    Only called once the live source exists, whose build (in a thread) has
    already imported ``src.daemon.inference``; this import is then a lookup.
    """
    from .inference import run_live_inference as _run

    await _run(live_source, components, stop_event, tick_seconds=tick_seconds)


async def handle_trip_end_off_loop(
    session_dir: Path, config: CanaryConfig, **kwargs: Any
) -> dict[str, Any] | None:
    """:func:`src.control.trip_end.handle_trip_end_off_loop`, imported in a thread.

    ``trip_end`` imports the digest, and with it the fingerprint, surface and
    session-classifier analysis modules: none of it is needed until a trip
    ends, and at this module's top it loaded on the main thread before any
    collector ran (S01.3). The first import is done off the loop so a trip
    that ends early does not stall every sink on a cold read; after that the
    thread hop returns the cached module.
    """
    trip_end = await asyncio.to_thread(importlib.import_module, "src.control.trip_end")
    result: dict[str, Any] | None = await trip_end.handle_trip_end_off_loop(
        session_dir, config, **kwargs
    )
    return result


#: ``TimeoutStopSec`` in ``systemd/canary.service``: after this, systemd
#: SIGKILLs the daemon mid-teardown. ``tests/test_daemon_shutdown_deadline.py``
#: reads the unit file, so the two cannot drift apart.
UNIT_STOP_TIMEOUT_SECONDS = 30.0

#: What the teardown after the trip-end step needs, kept out of the trip-end
#: budget: the inference join (2 s per task), the dashboard's forced exit
#: (``server.DASHBOARD_SHUTDOWN_SECONDS``, 5 s) and margin.
SHUTDOWN_TEARDOWN_RESERVE_SECONDS = 10.0

#: One shutdown deadline for the trip-end work, measured from the moment
#: shutdown begins (D03.6): the drain, the capture stop, settling the GPS-edge
#: digests and the fallback digest all spend it, in that order. Before, the
#: settle waited up to 30 s on its own and the fallback then started a child
#: with the normal 900 s digest timeout for a *different* session — both
#: inside a 30 s ``TimeoutStopSec``. The digest is on-demand, so a session
#: whose digest this deadline cuts short is computed by the next read, and the
#: cut is recorded in its ``digest_skipped.json`` (``interrupted_at_shutdown``
#: or ``child_timed_out``).
TRIP_END_SHUTDOWN_SECONDS = UNIT_STOP_TIMEOUT_SECONDS - SHUTDOWN_TEARDOWN_RESERVE_SECONDS

#: Below this much of the deadline left, the fallback digest is not started
#: at all: a spawned child needs longer than that just to import pandas.
MIN_FALLBACK_DIGEST_SECONDS = 1.0

#: Strong references to in-flight trip-end digests. ``create_task`` alone
#: only weakly references its task, so without this the GC may collect a
#: digest mid-computation.
_TRIP_END_TASKS: set[asyncio.Task[Any]] = set()


def _run_trip_end_hook(
    session_dir: Path,
    config: CanaryConfig,
    components: DaemonComponents,
    trip: TripEnd | None = None,
) -> None:
    """``on_trip_complete`` callback around :func:`handle_trip_end_off_loop`.

    ``session_dir`` is the session the trip *ended* in (the tracker names it;
    D03.29), and ``trip`` becomes the digest's ``trip`` block.

    Returns as soon as the digest is *scheduled*, not when it finishes. This
    callback runs inside the GPS sink, and a digest is a full-session load —
    measured at 5,483 MB peak for a 2,622,370-row session, minutes of CPU.
    Computed inline it wedged the daemon twice (OOM-killed 2026-09-11,
    unresponsive for 38 minutes 2026-09-17), so it goes to a tracked
    background task which awaits a capped child process; the GPS sink is not
    made to wait on it either. ``handle_trip_end_off_loop`` never raises and
    records its own refusals, so nothing here has a result to inspect.
    """
    task = asyncio.create_task(_trip_end_then_brain(session_dir, config, components, trip))
    _TRIP_END_TASKS.add(task)
    task.add_done_callback(_TRIP_END_TASKS.discard)


async def _trip_end_then_brain(
    session_dir: Path,
    config: CanaryConfig,
    components: DaemonComponents,
    trip: TripEnd | None,
) -> None:
    """The digest, then (E04.4) queue the twin's evaluation of the session if
    its capture recorded the twin's command word. The queueing reads the
    manifest and profile off the loop; it never runs the evaluation."""
    await handle_trip_end_off_loop(
        session_dir,
        config,
        trip=trip,
        emitter=components.emitter,
        notifier=components.notifier,
        catalog_db=config.daemon.catalog_db,
    )
    if config.scoped_profile is None:
        return
    try:
        await asyncio.to_thread(_enqueue_twin_evaluation, config, session_dir)
    except Exception:  # noqa: BLE001 - the drive's digest already stands
        log.exception("queueing the twin evaluation of %s failed", session_dir.name)


def _enqueue_twin_evaluation(config: CanaryConfig, session_dir: Path) -> None:
    """In a thread: import and call :func:`src.control.brain_jobs.enqueue_after_digest`."""
    from src.control.brain_jobs import enqueue_after_digest

    enqueue_after_digest(config, session_dir)


def shutdown_trip_target(
    components: DaemonComponents, active_session: Path
) -> tuple[Path | None, TripEnd | None]:
    """Where the shutdown fallback digests, and for which trip (D03.29).

    * a trip still open: the session it is in (its stop's session, or where
      it was last seen moving) with its spanned sessions — not the session
      that happens to be active, which after a capture stops is a parked one;
    * no open trip, the active session showed no motion, and the tracker has
      read speed at some point since start: nothing — a digest there describes
      no drive (2026-09-23: the edge digested a 257 s parked session and the
      drive got none). That includes a parked session with no usable reading
      at all (key-off, GPS without a fix, or silence); the caller records a
      ``no_speed_source`` refusal instead if that session was blind for the
      trip-end window;
    * otherwise the active session, as before: an install that has never read
      speed, or a session that did show motion, still gets its report card.
    """
    tracker = components.gps_tracker
    pending = tracker.pending_trip()
    if pending is not None:
        return (pending.session or active_session), pending
    if tracker.session_never_moved():
        return None, None
    return active_session, None


async def record_trip_end_unobservable(
    session_dir: Path, config: CanaryConfig, detail: str, trip: TripEnd | None = None
) -> None:
    """:func:`src.control.trip_end.record_trip_end_unobservable` in a thread.

    Imported the same lazy way as :func:`handle_trip_end_off_loop`; the write
    is small but it is file I/O plus Parquet footer reads, so it stays off the
    loop. Never raises: a refusal record is a report, not a gate.
    """
    try:
        trip_end = await asyncio.to_thread(importlib.import_module, "src.control.trip_end")
        await asyncio.to_thread(
            functools.partial(
                trip_end.record_trip_end_unobservable,
                session_dir,
                config,
                detail,
                trip=trip,
                catalog_db=config.daemon.catalog_db,
            )
        )
    except Exception:  # noqa: BLE001 — best-effort, like the digest itself
        log.exception("recording the unobservable trip end for %s failed", session_dir.name)


def _run_trip_unobservable_hook(
    session_dir: Path, detail: str, config: CanaryConfig, trip: TripEnd | None = None
) -> None:
    """``on_trip_unobservable`` callback (D03.29): schedule the
    ``no_speed_source`` refusal for ``session_dir`` as a tracked task, like
    :func:`_run_trip_end_hook`, so the trip sink never waits on the write.
    ``trip`` files it under that trip, so a second unobservable trip in one
    session is recorded beside the first's answer (D03.63)."""
    task = asyncio.create_task(record_trip_end_unobservable(session_dir, config, detail, trip))
    _TRIP_END_TASKS.add(task)
    task.add_done_callback(_TRIP_END_TASKS.discard)


async def _settle_trip_end_tasks(timeout: float = TRIP_END_SHUTDOWN_SECONDS) -> None:
    """Let in-flight trip-end digests finish, bounded; cancel the rest.

    Cancelling propagates into ``compute_digest_off_loop``'s single-use pool,
    which terminates the child — otherwise a several-GB worker would outlive
    the daemon that spawned it.
    """
    pending = set(_TRIP_END_TASKS)
    if not pending:
        return
    done, still_running = await asyncio.wait(pending, timeout=timeout)
    del done
    for task in still_running:
        task.cancel()
    if still_running:
        log.warning("cancelled %d in-flight trip-end digest(s) at shutdown", len(still_running))
        await asyncio.gather(*still_running, return_exceptions=True)


async def shutdown_trip_end(
    config: CanaryConfig,
    components: DaemonComponents,
    active_session: Path,
    *,
    deadline: float,
) -> None:
    """Task 5.4's fallback trip-end trigger, inside one shutdown deadline (D03.6).

    ``deadline`` is a ``loop.time()`` instant. Whatever the GPS edge already
    started is settled first, bounded by what is left of it; the fallback
    digest then gets only the remainder as its child timeout — never the
    normal :data:`~src.control.trip_end.DIGEST_TIMEOUT_SECONDS` — and is not
    started at all with less than :data:`MIN_FALLBACK_DIGEST_SECONDS` left.
    The fallback is idempotent against a written ``digest.json``,
    ``_IN_FLIGHT`` and ``_INTERRUPTED``, so it is a no-op when the edge
    already handled (or was cancelled on) the same session. Off-loop like the
    edge path: a capped child, never a multi-gigabyte load in this sequence.
    Never raises.
    """
    loop = asyncio.get_running_loop()

    def remaining() -> float:
        return max(0.0, deadline - loop.time())

    try:
        await _settle_trip_end_tasks(timeout=remaining())
        target, open_trip = shutdown_trip_target(components, active_session)
        if target is not None:
            budget = remaining()
            if budget < MIN_FALLBACK_DIGEST_SECONDS:
                log.warning(
                    "shutdown deadline spent (%.1f s left); no fallback digest for %s — "
                    "the next digest read computes it",
                    budget,
                    target.name,
                )
                return
            # The child timeout bounds the computation; the outer bound covers
            # the preflight's footer reads too. Cancelling there takes the
            # ``interrupted_at_shutdown`` path, so either way it is recorded.
            await asyncio.wait_for(
                handle_trip_end_off_loop(
                    target,
                    config,
                    trip=open_trip,
                    emitter=components.emitter,
                    notifier=components.notifier,
                    timeout=budget,
                ),
                timeout=budget + MIN_FALLBACK_DIGEST_SECONDS,
            )
        else:
            # No digest: say so if the session was blind long enough that a
            # drive could have gone unseen, exactly as a rotation would have
            # (D03.29).
            closed = components.gps_tracker.close_session()
            if closed is not None and not closed.observed:
                await record_trip_end_unobservable(active_session, config, closed.detail)
    except TimeoutError:
        log.warning("trip-end fallback (shutdown) cut off at the shutdown deadline")
    except Exception:  # noqa: BLE001 — shutdown must never fail on this
        log.exception("trip-end fallback (shutdown) failed")


def obd_handoff_stats_observer(
    health: HealthMonitor,
) -> Callable[[CollectorHandoffStats], None]:
    """Adapt the Canable collector's handoff counters (C03.6) into ``/status``.

    Public so the validation harness wires the daemon's observer rather than a
    copy of it (R04.13).
    """

    def _observe(stats: CollectorHandoffStats) -> None:
        health.observe_collector_handoff(
            "obd_collect",
            accepted=stats.handoff.accepted,
            buffer_dropped=stats.handoff.dropped,
            buffer_high_water=stats.handoff.high_water,
            buffer_capacity=stats.handoff.capacity,
            queue_dropped=stats.queue_dropped,
            batches=stats.handoff.drains,
            raw_responses=stats.raw_responses,
            derived_records=stats.derived_records,
            reconnects=stats.reconnects,
            socket_dropped=stats.socket_dropped,
        )

    return _observe


def can_receive_stats_observer(health: HealthMonitor) -> Callable[[CanReceiveStats], None]:
    """Adapt the passive CAN receive counters (C07.5) into ``/status``.

    Public so the validation harness wires the daemon's observer rather than a
    field-for-field copy of it (R04.13).
    """

    def _observe(stats: CanReceiveStats) -> None:
        health.observe_receive_path(
            "can_receive",
            received=stats.frames,
            parse_errors=stats.parse_errors,
            buffer_dropped=stats.handoff.dropped,
            buffer_high_water=stats.handoff.high_water,
            buffer_capacity=stats.handoff.capacity,
            queue_dropped=stats.queue_dropped,
            batches=stats.handoff.drains,
            reconnects=stats.reconnects,
            socket_dropped=stats.socket_dropped,
        )

    return _observe


def drain_kwargs(
    config: CanaryConfig,
    components: DaemonComponents,
    *,
    active_session_path: Callable[[], Path],
    on_trip_complete: Callable[[Path, TripEnd], None] | None = None,
    on_trip_unobservable: Callable[[Path, TripEnd], None] | None = None,
) -> DrainWiring:
    """The daemon's wiring of the drain (:class:`~src.daemon.pipeline.DrainWiring`).

    Everything but the queue, writer, stop event and live source: the sinks'
    targets from ``components`` and the storage-warning and queue-warning
    thresholds from ``config``. It used to be a ``dict[str, Any]`` splatted into
    the 22-parameter ``drain_queue_with_broadcast``; it is a frozen dataclass
    whose :meth:`~src.daemon.pipeline.DrainWiring.drain` names every field.
    Callers start the drain through :func:`~src.daemon.pipeline.start_pipeline`
    (R29.12). The trip hooks are the daemon's own business (a trip end
    schedules a digest), so a caller that must not run one leaves them ``None``.
    """
    return DrainWiring.of(
        config,
        components,
        active_session_path=active_session_path,
        on_trip_complete=on_trip_complete,
        on_trip_unobservable=on_trip_unobservable,
    )


async def _build_live_source_off_loop(
    components: DaemonComponents, *, enabled: bool
) -> LiveFeatureSource | None:
    """Build the live feature source in a thread, or ``None`` if disabled.

    ~14 s on a cold boot (2026-09-22), reading bindings, DBCs, the DID map and
    the behavior models; run on the loop it stalled every sink while the
    collectors were already filling the queue. Built off the loop it costs
    nothing but the scoring of the records that arrive before it is ready.
    A build that fails leaves the daemon recording without live inference,
    loudly, rather than crash-looping with nothing recorded at all.
    """
    if not enabled:
        return None
    try:
        return await asyncio.to_thread(build_live_feature_source, components)
    except Exception:
        log.exception("could not build the live feature source; recording without live inference")
        return None


def restore_passive_state(path: Path) -> str:
    """Restore a persisted passive arm from ``path`` before anything transmits.

    A no-op when this process already restored from the same file
    (``src.main`` does, before its VIN probe), so the arm is not re-logged or
    re-dated. Returns :func:`src.collection.tx_gate.restore_persisted`'s
    outcome, or ``"already_restored"``.
    """
    if tx_gate.state_path() == path:
        return "already_restored"
    return tx_gate.restore_persisted(path)


async def run_daemon(
    config: CanaryConfig,
    stop_event: asyncio.Event,
    *,
    collectors: Sequence[Callable[..., Any]] | None = None,
    writer: ParquetTelemetryWriter | AsyncParquetTelemetryWriter | None = None,
    components: DaemonComponents | None = None,
    enable_live_inference: bool = True,
    startup: StartupTimeline | None = None,
    passive_state: Path | None = None,
) -> DaemonComponents:
    """Run the full daemon until ``stop_event`` fires.

    Builds components (or accepts pre-built ones for tests), spins up:
      * the collectors (CAN, OBD) → ``asyncio.Queue``
      * ``drain_queue_with_broadcast`` → Parquet + telemetry broadcaster +
        optional live source (every drained record fans out to all three)
      * ``run_live_inference`` → per-tick IF + LSTM + behavior scoring,
        fused into one calibrated ``fused`` event alongside the per-source
        events → emitter → anomalies broadcaster + JSONL (when
        ``enable_live_inference``; degrades to behavior/fusion-only when no
        model artifact is loaded)
      * ``poll_model_managers`` → hot-swap loop
      * ``poll_passive_ttl`` → auto-disarms ``tx_gate`` passive mode once a
        caller-supplied TTL expires
      * ``run_retention_sweeper`` → age + byte-cap + low-space retention
      * ``run_online_training_scheduler`` (Task 3.2) → config-gated, default
        disabled; scheduled retrain via the existing subprocess-isolated
        ``JobController``, never on this event loop
      * the dashboard via ``serve_in_background``

    **Collection starts first.** On a cold boot off the SD card the model
    artifacts, the live feature source and the dashboard app took ~60 s to
    build (2026-09-22: collectors started 93 s after the unit), and nothing
    was recorded until they were done. Now the collectors, storage and the
    fanout start before any of them: the model managers are built empty and
    ``poll_model_managers`` loads them off the loop, and the live source and
    the app are built in threads while collection runs. Inference and HTTP
    come up when their inputs are ready; the records before that are stored,
    just not scored.

    ``startup`` is the timeline ``src.main`` began at process start (S01.1);
    without one the health monitor's own is used. Either way it is served as
    ``/status``'s ``startup`` block and logs one summary line once every
    stage this start will reach has been reached.

    **Passive survives a restart (D03.30).** Before any collector exists, an
    armed passive persisted by the previous process is restored from
    ``passive_state`` (``src.main`` passes the path it already restored from
    before its VIN probe; any other caller gets
    :func:`src.collection.tx_gate.passive_state_path` over ``config``), and
    every later arm is written there.

    **So does an owed repair (W10).** A vehicle whose last ECU flash never
    verified starts with the ECM held (:func:`hold_for_repair`): nothing polls it
    until the repair has run.

    Returns the components so a caller can inspect counters / model
    versions for diagnostics or tests.
    """
    restore_passive_state(
        tx_gate.passive_state_path(config) if passive_state is None else passive_state
    )
    # Before any collector, for the same reason: the ECM may still be in the RAM
    # kernel a flash left running, and polling goes out on the id it listens to.
    hold_for_repair(config.daemon.flash_jobs_dir)
    components = components or build_components(config, load_models=False)
    if startup is not None:
        components.health_monitor.startup = startup
    timeline = components.health_monitor.startup
    timeline.mark("components_built")
    # R29.9: the host CPU baseline is sampled from here on its own clock, so the
    # first /status after boot already has a value and no poll moves it.
    components.health_monitor.start_host_sampler()
    timeline.expect(
        "collector_tasks_created", "first_record_stored", "models_polled", "app_built", "http_bound"
    )
    if enable_live_inference:
        timeline.expect("live_source_ready")
    queue: asyncio.Queue[TelemetryRecord] = asyncio.Queue(maxsize=config.collection.queue_max_size)
    # D02.9: collectors put through a closable door, so a runtime replay can
    # withhold live input for its duration; the barrier lets a replay boundary
    # wait for already-queued records to reach their sinks.
    live_ingress = LiveIngress(queue, note=MEASUREMENT_FEED.note)
    pipeline_barrier = PipelineBarrier(queue)
    arming_config = config.collection.record_arming
    # Task 8.6: config-gated, defaults off (RecordArmingConfig.enabled=False)
    # — an unconfigured/disabled daemon opens its writer exactly as before,
    # no gate object at all. Only applies to the writer this call builds
    # itself; a caller-supplied ``writer`` (tests, replay) is used as-is.
    arming_gate = (
        RecordArmingGate(
            arm_sources=arming_config.arm_sources,
            arm_channels=arming_config.arm_channels,
            arm_threshold=arming_config.arm_threshold,
            disarm_after_seconds=arming_config.disarm_after_seconds,
        )
        if arming_config.enabled
        else None
    )
    storage_writer = ensure_async_writer(
        ParquetTelemetryWriter(
            config.collection.storage_path,
            arming_gate=arming_gate,
            broadcast_stale_timeout_seconds=config.collection.broadcast_stale_timeout_seconds,
            # A slow card's fsync stall must not stop the sink draining
            # (2026-10-11: 12.8 s stalls, ~7,000 records dropped a minute).
            publish_in_background=True,
        )
        if writer is None
        else writer
    )
    # Task 1.1 follow-up: give run_live_inference the same writer instance
    # drain_queue_with_broadcast wires into run_storage_sink below, so derived
    # channels land in the same Parquet session as everything else.
    components.storage_writer = storage_writer
    # R03.5: one capture lifecycle, shared by the routes and the shutdown
    # below, so a capture shutdown ends is judged against its start epoch.
    capture_session = ProfileCaptureSession(
        storage_writer=storage_writer,
        capture_controller=components.capture_controller,
        profile_store=CaptureProfileStore.for_config(config),
        health_monitor=components.health_monitor,
    )

    interrupted = recover_interrupted_capture(config.collection.storage_path)
    if interrupted is not None:
        interrupted_dir, _manifest = interrupted
        # Never raises: a capture too large for its child's address-space cap
        # (D03.64) is a logged refusal, not a daemon that does not start.
        await finalize_interrupted_capture(interrupted_dir)

    # Lazy import — keeps daemon module importable without the collector deps
    # at module-load time. Task 4.7: this used to reach into `src.main`
    # (a daemon → main import inversion — `main.py` is the CLI entry point,
    # it should depend on the daemon package, not the other way around);
    # `default_collectors` now lives in `src.collection` instead.
    from src.collection.collectors import default_collectors as _default_collectors

    if collectors is not None:
        active_collectors = list(collectors)
    elif config.collection.replay_session:
        # Simulation backend: replay a recorded session instead of opening
        # real CAN/OBD. Same queue → same decode/broadcast/inference path.
        from src.collection.replay import make_replay_collector

        active_collectors = [make_replay_collector(config)]
        log.info(
            "replay mode: real collectors disabled",
            extra={"session": config.collection.replay_session},
        )
    else:
        active_collectors = _default_collectors(
            config,
            capture_store=capture_session.profile_store,
            obd_scheduler_metrics_callback=functools.partial(
                components.health_monitor.set_detector_block, "obd_scheduler"
            ),
            freeze_frame_trigger=components.freeze_frame_trigger,
            force_poll_trigger=components.force_poll_trigger,
            can_receive_stats_callback=can_receive_stats_observer(components.health_monitor),
            can_receiver_state_callback=functools.partial(
                components.health_monitor.set_detector_block, "can_receiver"
            ),
            hat_adc_state_callback=functools.partial(
                components.health_monitor.set_detector_block, "hat_adc"
            ),
            obd_handoff_stats_callback=obd_handoff_stats_observer(components.health_monitor),
            imu_health=components.imu_health,
        )

    # The trip tracker (D03.29) reads the binding declared ``quantity:
    # road_speed`` so a drive with no GPS fix still ends a trip; it decodes
    # that frame itself. Nothing else here decodes: decoded rows are never
    # stored (P02.8, ``drain.storable``), and the live source decodes every
    # binding for the detectors and the dashboard on its own.
    components.gps_tracker.use_bindings(
        load_bindings(DEFAULT_BINDINGS_PATH) if DEFAULT_BINDINGS_PATH.exists() else None
    )

    # The live source is built after collection starts (below); the drain's
    # live sink joins the fanout when this resolves.
    live_source_ready: asyncio.Future[LiveFeatureSource | None] | None = (
        asyncio.get_running_loop().create_future() if enable_live_inference else None
    )
    # Every task the daemon starts goes through one registry (R29.12): what is
    # running when shutdown begins is what was spawned, not a second list.
    tasks = TaskRegistry()
    pipeline = start_pipeline(
        components,
        config,
        queue=queue,
        writer=storage_writer,
        stop_event=stop_event,
        active_session_path=lambda: storage_writer.paths.root,
        on_trip_complete=lambda session_dir, end: _run_trip_end_hook(
            session_dir, config, components, end
        ),
        on_trip_unobservable=lambda session_dir, end: _run_trip_unobservable_hook(
            session_dir, end.detail, config, end if end.started_epoch is not None else None
        ),
        live_source_ready=live_source_ready,
        barrier=pipeline_barrier,
        run_inference=run_live_inference,
    )
    tasks.adopt("drain", pipeline.drain_task, group=Group.DRAIN)
    tasks.spawn(
        "model_poll",
        poll_model_managers(
            components.model_managers,
            stop_event,
            interval_seconds=config.daemon.model_poll_seconds,
            health=components.health_monitor,
            role_gate=components.role_gate,
            may_load=components.own_models_may_load,
        ),
    )
    tasks.spawn("passive_ttl", poll_passive_ttl(stop_event))
    tasks.spawn("bus_budget_ttl", poll_bus_budget_ttl(stop_event))
    tasks.spawn(
        "gc_pauses",
        watch_gc_pauses(components.health_monitor.gc_pauses, timeline, stop_event),
    )
    tasks.spawn(
        "retention",
        run_retention_sweeper(
            config.collection.storage_path,
            config.collection.session_retention_days,
            stop_event,
            interval_seconds=config.daemon.retention_sweep_seconds,
            active_session_path=lambda: storage_writer.paths.root,
            storage_max_mb=config.collection.storage_max_mb,
            storage_warning_mb=config.collection.storage_warning_mb,
            replay_retention_days=config.collection.replay_retention_days,
            active_replay_dir=lambda: _active_replay_dir(components),
            catalog_db=config.daemon.catalog_db,
            footer_ledger=config.daemon.retention_footer_ledger,
        ),
    )
    if config.online_training.enabled:
        # Task 3.2: config-gated, defaults off (see OnlineTrainingConfig). Only
        # created when explicitly enabled — an unconfigured/disabled daemon
        # behaves exactly as before, no new background task at all.
        tasks.spawn(
            "online_training",
            run_online_training_scheduler(
                components.job_controller,
                stop_event,
                interval_seconds=config.online_training.interval_seconds,
                window_days=config.online_training.window_days,
                poll_interval_seconds=config.online_training.poll_interval_seconds,
            ),
        )
    # Recording starts here. Everything below it is slow on a cold boot and
    # none of it is needed to record.
    collector_tasks = [
        tasks.spawn(f"collector-{index}", starter(live_ingress, stop_event), group=Group.ON_STOP)
        for index, starter in enumerate(active_collectors)
    ]
    stop_task = tasks.spawn("stop_waiter", stop_event.wait(), group=Group.ON_STOP)
    timeline.mark("collector_tasks_created")
    log.info("collectors started; building live inference and the dashboard")

    # The stack enters the dashboard server last, so it exits after the
    # shutdown sequence in ``finally`` (HTTP answers while the daemon winds
    # down, as before) — and a failure while building still runs that
    # sequence, now that collectors are already recording by then.
    capture_autostart: CaptureAutostart | None = None
    async with AsyncExitStack() as stack:
        try:
            live_source = await _build_live_source_off_loop(
                components, enabled=enable_live_inference
            )
            components.live_source = live_source
            capture_autostart = CaptureAutostart.standard(
                capture_session,
                live_source,
                lambda: components.replay_controller,
                state_path=autostart_state_path(config),
            )
            capture_autostart.restore()
            if live_source_ready is not None:
                live_source_ready.set_result(live_source)
                if live_source is not None:
                    timeline.mark("live_source_ready")
                else:
                    timeline.skip("live_source_ready", "build failed; recording without it")
            # After the live source, so 7.1's in-memory reset can reach it (and
            # the shared persistence gate / emitter) on replay boundaries.
            components.replay_controller = ReplayController(
                queue=queue,
                writer=storage_writer,
                anomaly_logger=components.event_logger,
                storage_root=config.collection.storage_path,
                broadcast_stale_timeout_seconds=config.collection.broadcast_stale_timeout_seconds,
                live_source=live_source,
                persistence_gate=components.persistence_gate,
                emitter=components.emitter,
                live_ingress=live_ingress,
                settle_pipeline=pipeline_barrier.settle,
            )
            # E04.4: the brain's idle-time jobs. Started after the live source
            # and replay controller, which decide whether collection is active.
            _start_brain_scheduler(tasks, config, components, stop_event)
            tasks.spawn(
                "queued_update",
                QueuedUpdateRunner(
                    queued_update_path(config),
                    lambda: _vehicle_state_name(components),
                ).run(stop_event),
            )
            if live_source is None:
                # No inference, so no scoring child to wait for.
                components.own_models_may_load.set()
            if live_source is not None:
                # Hot-reload the behavior-models YAML so refit deployments don't
                # require a daemon restart (otherwise a ``label_sessions →
                # refit_behavior_models → upload`` cycle stops here until the
                # operator can ssh in and ``systemctl restart canary``).
                tasks.spawn(
                    "behavior_models",
                    poll_behavior_models(
                        config.daemon.behavior_models,
                        live_source,
                        stop_event,
                        interval_seconds=config.daemon.model_poll_seconds,
                    ),
                )
                # Hot-reload operating-mode config so an operating_modes edit
                # doesn't require a restart (structural changes still do — see
                # poll_config).
                tasks.spawn(
                    "config",
                    poll_config(
                        canary_config_path(),
                        live_source,
                        stop_event,
                        interval_seconds=config.daemon.model_poll_seconds,
                    ),
                )
                # One unified task scores IF + LSTM + behavior per tick and
                # fuses them (7.2). It owns the LSTM engine/hot-swap internally
                # — the old standalone LSTM-only task was production-dead and
                # deleted (4.1). Models still loading score as absent.
                tasks.adopt(
                    "inference",
                    pipeline.start_inference(live_source, stop_event),
                    group=Group.INFERENCE,
                )

            await stack.enter_async_context(
                serve_in_background(
                    components,
                    capture=CaptureLifecycle(session=capture_session, autostart=capture_autostart),
                )
            )
            done, _ = await asyncio.wait(
                [stop_task, *collector_tasks], return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                if task is not stop_task:
                    task.result()
        finally:
            shutdown_started = asyncio.get_running_loop().time()
            # One deadline for the capture's stop and the trip-end work (D03.6):
            # the stop waits on the same analysis child the digests use, so it
            # is spent from the same budget.
            stop_deadline = shutdown_started + TRIP_END_SHUTDOWN_SECONDS
            if live_source_ready is not None and not live_source_ready.done():
                live_source_ready.set_result(None)
            stop_event.set()
            # Before the drain, which can take longer than a permission lasts.
            await asyncio.to_thread(MEASUREMENT_FEED.disarm, "daemon stopping")
            await tasks.wait_ended(Group.ON_STOP)
            # Bound the drain: if the drain task wedged, queue.join() would block
            # forever and the collector exception below would never reach
            # asyncio.run — the unit would sit "active" with a dead port.
            try:
                await asyncio.wait_for(queue.join(), timeout=DRAIN_SHUTDOWN_SECONDS)
                await asyncio.wait_for(pipeline.drain_task, timeout=DRAIN_SHUTDOWN_SECONDS)
            except TimeoutError:
                log.warning("telemetry drain shutdown timed out; cancelling")
                pipeline.drain_task.cancel()
                with suppress(asyncio.CancelledError):
                    await pipeline.drain_task
            if capture_autostart is not None:
                await capture_autostart.aclose()
            if tuning_profile.is_active():
                # The same stop the routes use, so the verdict reconciles
                # against the capture's own start epoch (R03.5); before, this
                # path passed `start=None` and reported no loss_epoch_start.
                await capture_session.stop("daemon_shutdown", deadline=stop_deadline)
            # Task 5.4 fallback trip-end trigger: the drive can end because
            # the daemon stopped (Pi shutdown) rather than a clean
            # GPS-detected stop. One deadline, from the start of shutdown
            # (D03.6), so the whole stop fits TimeoutStopSec.
            await shutdown_trip_end(
                config,
                components,
                storage_writer.paths.root,
                deadline=stop_deadline,
            )
            # Not the reverse of the start order, and not meant to be: the
            # pollers and schedulers in the order they started, then the brain
            # scheduler (started before the reloaders, ended after them), then
            # inference, which returns on the stop event on its own.
            await tasks.cancel(Group.BACKGROUND, Group.SCHEDULER)
            await tasks.join_or_cancel(Group.INFERENCE, timeout=2.0)
            # The net for a task spawned without a step above.
            await tasks.cancel_all()
            components.event_logger.close()
    return components


def _start_brain_scheduler(
    tasks: TaskRegistry,
    config: CanaryConfig,
    components: DaemonComponents,
    stop_event: asyncio.Event,
) -> None:
    """Run the second brain's idle-time jobs (E04.4) for a vehicle-scoped
    daemon; nothing (no task) when the config names no vehicle, since brain
    state is per vehicle."""
    if config.scoped_profile is None:
        return
    tasks.spawn(
        "brain",
        _run_brain_scheduler(config, components, stop_event),
        group=Group.SCHEDULER,
    )


async def _run_brain_scheduler(
    config: CanaryConfig, components: DaemonComponents, stop_event: asyncio.Event
) -> None:
    """Import the twin's modules in a thread (never on the loop at boot), then
    run the scheduler."""
    brain_jobs = await asyncio.to_thread(importlib.import_module, "src.control.brain_jobs")
    scheduler = brain_jobs.BrainScheduler(
        config,
        activity=lambda: brain_jobs.collection_activity(
            live_source=components.live_source, replay_controller=components.replay_controller
        ),
    )
    await scheduler.run_forever(stop_event)


__all__ = [
    "DRAIN_SHUTDOWN_SECONDS",
    "MIN_FALLBACK_DIGEST_SECONDS",
    "SHUTDOWN_TEARDOWN_RESERVE_SECONDS",
    "TRIP_END_SHUTDOWN_SECONDS",
    "UNIT_STOP_TIMEOUT_SECONDS",
    "can_receive_stats_observer",
    "drain_kwargs",
    "obd_handoff_stats_observer",
    "restore_passive_state",
    "run_daemon",
    "run_retention_sweeper",
    "serve_in_background",
    "shutdown_trip_end",
]
