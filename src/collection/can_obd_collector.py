"""CAN-native (python-can) OBD streaming collector: the daemon and recorder entry points.

One ``python-can`` Bus records every received CAN frame and interleaves
active OBD requests on it. That matters for slcan/USB adapters: opening the
same serial adapter twice is not reliable, and two independent ``recv`` loops
would race each other for diagnostic response frames. It is the path for any
adapter python-can drives — the in-vehicle rig is SocketCAN on the HAT, a
Canable over slcan works the same — and it sits beside, not in place of, the
ELM327 collector (``obd_collector``) and the K-line collector.

The public surfaces mirror the ELM327 collector:

* daemon path: ``collect_can_obd_from_config`` emits ``TelemetryRecord`` rows
  for both raw CAN frames and decoded OBD readings;
* recorder path: ``record_can_obd`` writes ``frames.log`` plus ``pids.jsonl``.

The loop itself is ``can_obd_loop``, its wire I/O ``can_obd_io`` and the
response decoder ``obd_response_decode`` (R02.9). Mode 01 PIDs are decoded
through ``obd_registry.PID_DECODERS``; Mode 22 DIDs are emitted as
``DID_<hex>`` with the response payload hex string, matching the
``record.py --obd-dids`` sidecar shape.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable

import can

from src.collection.can_bus import (
    add_drops,
    broadcast_tap,
    bus_factory,
    mark_as_polling,
    socket_drops,
)
from src.collection.can_obd_loop import run_can_obd_loop
from src.collection.can_receiver import DIAGNOSTIC_FILTERS, wake_tap
from src.collection.obd_reading import (
    JsonlReadingWriter,
    ObdReading,
    reading_to_record,
)
from src.collection.obd_registry import PID_DECODERS
from src.collection.obd_scheduler import CanObdSpec, ObdSchedulerMetrics
from src.collection.queueing import (
    CollectorHandoffStats,
    HandoffStats,
    QueueDropCounter,
    threadsafe_enqueue,
)
from src.collection.reconnect import (
    DEFAULT_RECONNECT_POLICY,
    ReconnectPolicy,
    run_with_reconnect,
    wait_for_stop_or_timeout,
)
from src.collection.recording import DiskWriteError, RecorderRun, RecordingResult
from src.collection.vehicle_power import (
    ASLEEP_SECONDS,
    VEHICLE_POWER,
    VehiclePower,
    classify_supply,
    tells_a_module_is_awake,
)
from src.config import CanBusConfig, VehicleConfig
from src.session import SessionPaths
from src.telemetry import TelemetryRecord

log = logging.getLogger(__name__)


AUTO_BASELINE_PID_NAMES = tuple(name for _pid, (name, _decoder) in sorted(PID_DECODERS.items()))


#: How often a collector waiting on the bench looks at the supply again.
BENCH_RECHECK_SECONDS = 2.0


#: How long a collector waits for a configured 12 V sense's first reading.
FIRST_READING_TIMEOUT_SECONDS = 5.0


#: A bus quiet this long when a transmit fails is going to sleep, not faulty.
GOING_QUIET_SECONDS = 1.0


def bus_going_quiet(power: VehiclePower) -> bool:
    """A battery on the port and no module heard for GOING_QUIET_SECONDS."""
    silent = power.bus_silent_for()
    return power.connection() == "vehicle" and (silent is None or silent >= GOING_QUIET_SECONDS)


async def listen_until_awake(
    bus: can.BusABC,
    on_frame: Callable[[can.Message], None],
    stop: threading.Event,
    power: VehiclePower,
    slept_at: float | None,
) -> bool:
    """Read ``bus`` without transmitting until a module talks: ``True``, or
    ``False`` once ``stop`` is set. Every frame read goes to ``on_frame``, so
    the broadcast bus is recorded while OBD polling sleeps.

    ``slept_at`` (epoch): polling just stopped because the bus fell asleep,
    so only a frame stamped later wakes it (frames already queued in the
    socket are from before). Otherwise a bus heard within ``ASLEEP_SECONDS``
    is awake now, and a bus not heard yet gets ``ASLEEP_SECONDS`` to speak
    before the sleep is announced: at a key-on start the first frame arrives
    within milliseconds."""

    def wakes(msg: can.Message) -> bool:
        if not tells_a_module_is_awake(msg.arbitration_id, is_error=msg.is_error_frame):
            return False
        return slept_at is None or msg.timestamp > slept_at

    def listen(seconds: float | None) -> bool:
        deadline = None if seconds is None else time.monotonic() + seconds
        while not stop.is_set():
            wait = 0.5 if deadline is None else min(0.5, deadline - time.monotonic())
            if wait <= 0:
                return False
            msg = bus.recv(timeout=wait)
            if msg is None:
                continue
            on_frame(msg)
            if wakes(msg):
                return True
        return False

    if slept_at is None:
        silent = power.bus_silent_for()
        if silent is not None and silent < ASLEEP_SECONDS:
            return True
        if await asyncio.to_thread(listen, ASLEEP_SECONDS):
            return True
        if stop.is_set():
            return False
    log.info("vehicle parked: 12 V on the port and no module talking: OBD polling sleeps")
    woke = await asyncio.to_thread(listen, None)
    if woke:
        log.info("vehicle bus awake: OBD polling resumes")
    return woke


async def wait_off_the_bench(stop_event: asyncio.Event, power: VehiclePower) -> None:
    """Return once the port is not ``bench`` (or ``stop_event`` is set).

    With a 12 V sense configured but no reading yet, waits up to
    :data:`FIRST_READING_TIMEOUT_SECONDS` for one first."""
    if power.expected and power.latest() is None:
        deadline = asyncio.get_running_loop().time() + FIRST_READING_TIMEOUT_SECONDS
        while (
            power.latest() is None
            and not stop_event.is_set()
            and asyncio.get_running_loop().time() < deadline
        ):
            await wait_for_stop_or_timeout(stop_event, 0.1)
    if power.connection() != "bench":
        return
    log.info(
        "no vehicle on the OBD port (12 V sense reads %.2f V): OBD polling waits",
        power.latest() or 0.0,
    )
    while power.connection() == "bench" and not stop_event.is_set():
        await wait_for_stop_or_timeout(stop_event, BENCH_RECHECK_SECONDS)
    if stop_event.is_set():
        return
    sensed = power.latest()
    if classify_supply(sensed) == "bench":
        log.warning(
            "a module is talking on the bus but the 12 V sense reads %.2f V: "
            "OBD polling starts (check the HAT's 12 V input)",
            sensed or 0.0,
        )
    else:
        log.info("vehicle power on the OBD port: OBD polling starts")


async def collect_can_obd_from_config(
    spec: CanObdSpec,
    queue: asyncio.Queue[TelemetryRecord],
    stop_event: asyncio.Event,
    *,
    factory: Callable[[CanBusConfig], can.BusABC] = bus_factory,
    reconnect_policy: ReconnectPolicy | None = DEFAULT_RECONNECT_POLICY,
    on_scheduler_metrics: Callable[[ObdSchedulerMetrics], None] | None = None,
    on_handoff_stats: Callable[[CollectorHandoffStats], None] | None = None,
    power: VehiclePower = VEHICLE_POWER,
    sleeps_with_bus: bool = False,
    records_broadcast: bool = True,
) -> None:
    """Daemon producer for the Canable-native path.

    With ``sleeps_with_bus`` (``collection.obd_sleeps_with_bus``) it stops
    polling while the vehicle is parked, a battery on the port and no module
    talking, and starts again when one does (operator, 2026-10-05).

    On the bench (the HAT's 12 V sense reads no battery: USB-C or UPS power,
    no vehicle) it does not open the bus: nothing would answer, and every
    request only filled the transmit queue until ``ENOBUFS`` and a reconnect
    warning, once a minute (2026-10-05). It waits, says so once, and starts
    when a battery appears. Without a 12 V reading it runs as it always did.

    Without ``records_broadcast`` another collector records the bus
    (``can_receiver``, H10.6). This one's socket then takes only diagnostic
    frames while it polls. While the vehicle sleeps it listens to everything
    again, storing nothing: hearing the engine start must not depend on the
    receiver being up.

    ``on_handoff_stats`` (C03.6) receives the collector's cumulative
    thread-handoff and ingest-queue drop counters each time scheduler metrics
    are published, so loss between the poll thread and the ingest queue is
    attributable in ``/status`` (``telemetry_sinks.obd_collect``) instead of
    only in a log line.
    """
    loop = asyncio.get_running_loop()
    drop_counter = QueueDropCounter("canable-obd")
    thread_stop = threading.Event()
    #: Handoff counters from attempts that already ended; the live attempt's
    #: are added on each report so the total is cumulative across reconnects.
    finished_handoffs = HandoffStats(0, 0, 0, 0, 0, 0)
    #: The same for frames the kernel dropped: one count per socket, and a
    #: reconnect opens a new one. ``live_bus`` is the attempt's while it is up.
    finished_drops: int | None = None
    live_bus: can.BusABC | None = None
    attempts = 0

    async def _mirror_stop() -> None:
        await stop_event.wait()
        thread_stop.set()

    mirror_task = asyncio.create_task(_mirror_stop())

    def _report_handoff(enqueue_stats: HandoffStats, metrics: ObdSchedulerMetrics) -> None:
        if on_handoff_stats is None:
            return
        raw = sum(int(row.get("responses") or 0) for row in metrics.by_tier.values())
        on_handoff_stats(
            CollectorHandoffStats(
                handoff=finished_handoffs + enqueue_stats,
                queue_dropped=drop_counter.dropped,
                derived_records=metrics.readings_emitted,
                raw_responses=raw,
                reconnects=max(0, attempts - 1),
                socket_dropped=(
                    finished_drops
                    if live_bus is None
                    else add_drops(finished_drops, socket_drops(live_bus))
                ),
            )
        )

    async def _attempt(capture: Callable[[can.BusABC], None]) -> None:
        # One attempt spans every sleep and wake of a parked vehicle, on one
        # socket: waking is not a failure, so it must not cost a reconnect
        # warning. On the canable path this socket is also the only one that
        # receives the broadcast bus, so it stays open and read while asleep
        # (2026-10-08: closing it stopped all capture and left nothing to hear
        # the engine start; the truck read ``parked`` while running).
        nonlocal finished_drops, live_bus
        slept_at: float | None = None
        try:
            while True:
                await wait_off_the_bench(stop_event, power)
                if stop_event.is_set():
                    return
                if live_bus is None:
                    live_bus = factory(spec.can)
                    capture(live_bus)
                    if not records_broadcast:
                        mark_as_polling(live_bus)
                slept_at = await _cycle(live_bus, slept_at)
                if slept_at is None:
                    return
        finally:
            # Read before ``run_with_reconnect`` closes the socket and its
            # count with it.
            if live_bus is not None:
                finished_drops = add_drops(finished_drops, socket_drops(live_bus))
                live_bus = None

    async def _cycle(bus: can.BusABC, slept_at: float | None) -> float | None:
        """Listen while the vehicle is asleep (with ``sleeps_with_bus``), then
        poll until ``stop_event`` (``None``) or until the bus falls asleep
        (the epoch it did, so the next cycle waits for a later frame)."""
        nonlocal finished_handoffs, attempts
        thread_stop.clear()
        attempts += 1
        asleep = False
        # One bounded, coalescing handoff per cycle (C07.4); closed once the
        # workers have returned so a late callback can never touch the queue.
        enqueue = threadsafe_enqueue(loop, queue, on_drop=drop_counter, name="canable-obd")

        on_frame = broadcast_tap(power, enqueue) if records_broadcast else wake_tap(power)
        if not records_broadcast:
            bus.set_filters(None)

        def on_reading(reading: ObdReading) -> None:
            enqueue(reading_to_record(reading))

        metrics_callback = None
        if on_scheduler_metrics is not None or on_handoff_stats is not None:

            def _publish(metrics: ObdSchedulerMetrics) -> None:
                if on_scheduler_metrics is not None:
                    on_scheduler_metrics(metrics)
                _report_handoff(enqueue.stats(), metrics)

            def metrics_callback(metrics: ObdSchedulerMetrics) -> None:
                loop.call_soon_threadsafe(_publish, metrics)

        async def _watch_for_sleep() -> None:
            nonlocal asleep
            while not thread_stop.is_set():
                if power.asleep():
                    asleep = True
                    thread_stop.set()
                    return
                await asyncio.sleep(0.5)

        watcher: asyncio.Task[None] | None = None
        try:
            if sleeps_with_bus and power.connection() == "vehicle":
                if not await listen_until_awake(bus, on_frame, thread_stop, power, slept_at):
                    return None
            if not records_broadcast:
                bus.set_filters(DIAGNOSTIC_FILTERS)
            if sleeps_with_bus:
                watcher = asyncio.create_task(_watch_for_sleep())
            try:
                await asyncio.to_thread(
                    run_can_obd_loop,
                    bus,
                    spec,
                    on_frame=on_frame,
                    on_reading=on_reading,
                    stop_event=thread_stop,
                    on_scheduler_metrics=metrics_callback,
                )
            except can.CanOperationError:
                # At key-off the modules stop answering and acknowledging
                # before the silence has lasted ASLEEP_SECONDS; the transmit
                # queue fills first (ENOBUFS). On a live battery with the bus
                # already quiet that is the vehicle going to sleep.
                if not (sleeps_with_bus and bus_going_quiet(power)):
                    raise
                asleep = True
        finally:
            thread_stop.set()
            if watcher is not None:
                watcher.cancel()
            enqueue.close()
            finished_handoffs = finished_handoffs + enqueue.stats()
        return time.time() if asleep and not stop_event.is_set() else None

    try:
        await run_with_reconnect(
            _attempt,
            stop_event=stop_event,
            policy=reconnect_policy,
            teardown=lambda bus: bus.shutdown(),
            log=log,
            reconnect_message="canable obd collector failed; reconnecting",
            log_extra=lambda: {"interface": spec.can.interface, "channel": spec.can.channel},
        )
    finally:
        mirror_task.cancel()
        try:
            await mirror_task
        except asyncio.CancelledError:
            pass


def record_can_obd(
    bus: can.BusABC,
    paths: SessionPaths,
    *,
    spec: CanObdSpec,
    vehicle: VehicleConfig | None,
    duration: float | None,
    obd_writer: JsonlReadingWriter,
    vehicle_state: str | None = None,
    stop_event: threading.Event | None = None,
    factory: Callable[[CanBusConfig], can.BusABC] | None = None,
    reconnect_policy: ReconnectPolicy | None = None,
    max_reconnects: int | None = 10,
) -> RecordingResult:
    """Record ``frames.log`` and ``pids.jsonl`` from one Canable.

    When ``factory`` AND ``reconnect_policy`` are provided, a bus-level
    failure mid-capture (USB disconnect / re-enumeration, adapter reset,
    ``OSError`` / ``can.CanError`` out of ``bus.recv``/``bus.send``) triggers
    an auto-reconnect instead of ending the drive: the dead bus is shut down,
    we wait per the policy, and ``factory(spec.can)`` rebuilds it. The SAME
    ``CanutilsLogWriter`` stays open across reconnects so ``frames.log``
    remains one continuous file. Without both params, bus-level exceptions
    propagate as before (backward-compatible) — this is the behavior the
    daemon path ``collect_can_obd_from_config`` has always had, now also on
    the recorder path used by ``scripts/record.py --obd-source canable`` for
    the drive backlog.

    ``max_reconnects`` caps CONSECUTIVE failed rebuilds (default 10); a
    successful rebuild resets the counter. Once exhausted the recording stops
    with ``stopped_by = "reconnect_exhausted"``, mirroring ``record()``. This
    matters because a wedged USB adapter can leave the rebuild call in
    uninterruptible kernel I/O (the WSL2 failure mode that motivated the cap
    on the CAN-only path); the in-vehicle analogue is a brown-out on the
    Canable's USB power during a drive.

    ``frames_recorded`` counts frames written to ``frames.log``, across
    reconnects. A full disk ends the run as ``disk_error`` on the first
    failed write (R02.6): the writer runs inside the loop's frame tap, and its
    ``OSError`` used to be taken for a bus fault and "fixed" by rebuilding the
    bus until the deadline. The shared skeleton is ``recording.RecorderRun``.
    """
    run = RecorderRun(
        bus,
        paths,
        spec=spec.can,
        vehicle=vehicle,
        duration=duration,
        vehicle_state=vehicle_state,
        stop_event=stop_event,
        factory=factory,
        reconnect_policy=reconnect_policy,
        max_reconnects=max_reconnects,
        log=log,
    )
    log.info(
        "canable obd recording started",
        extra={
            "frames_path": str(paths.frames),
            "interface": spec.can.interface,
            "channel": spec.can.channel,
            "duration_seconds": duration,
            "auto_reconnect": run.reconnect_enabled,
        },
    )

    with run, can.io.CanutilsLogWriter(str(paths.frames)) as writer:
        on_frame = run.frame_writer(writer)
        on_reading = run.reading_writer(obd_writer.write)
        while not run.should_stop():
            current_bus = run.ensure_bus()
            if current_bus is None:
                if run.finished:
                    break
                continue
            try:
                segment = run_can_obd_loop(
                    current_bus,
                    spec,
                    on_frame=on_frame,
                    on_reading=on_reading,
                    stop_event=run.stop_event,
                    deadline_monotonic=run.deadline,
                )
            except DiskWriteError as exc:
                run.on_disk_error(exc)
                break
            except ValueError:
                # Config error (bad PID/DID token) — not a transient bus
                # fault. Mirrors collect_can_obd_from_config.
                raise
            except Exception as exc:
                run.on_bus_failure(exc, "canable obd loop failed; will attempt reconnect")
                continue
            # Loop returned normally → stop_event or deadline ended it.
            run.parse_errors += segment.parse_errors
            run.settle_stop_reason()
            break
    assert run.result is not None
    return run.result


__all__ = [
    "AUTO_BASELINE_PID_NAMES",
    "collect_can_obd_from_config",
    "record_can_obd",
]
