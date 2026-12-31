"""The vehicle's broadcast frames, taken from ``canary-can-rx`` (H10.6).

``canary-can-rx`` (``rust/canary_acq``) is a process of its own that receives
the CAN bus and keeps the last five minutes. This collector fetches its frames
(:mod:`src.collection.acquisition_client`) and queues them.

It is the ``process`` setting of ``hardware.can_receiver``. The daemon's own
readers (``can_collector``, and the tap in ``can_obd_collector``) are the other
one, and exactly one of the two records the bus. Both must turn a frame into
the same record; ``tests/test_can_receiver.py`` holds them to it.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import time
from collections.abc import Callable
from typing import Any, Final

import can
from can.typechecking import CanFilters

from src.collection import private_traffic
from src.collection.acquisition_client import Counters, Packet, Program, follow, queue_when_room
from src.collection.can_bus import FrameTap
from src.collection.can_collector import CanReceiveStats, ReceiveStatsCallback
from src.collection.queueing import HandoffStats
from src.collection.reconnect import DEFAULT_RECONNECT_POLICY, ReconnectPolicy
from src.collection.vehicle_power import VEHICLE_POWER, VehiclePower, tells_a_module_is_awake
from src.config import CanReceiverConfig
from src.telemetry import CanFrameKind, TelemetryRecord

log = logging.getLogger(__name__)

#: Its records: stamp in ns, SocketCAN id word, length, data.
PROGRAM: Final = Program("canary-can-rx", struct.Struct("<qIB3x8s"))

#: SocketCAN's id word.
_EFF, _RTR, _ERR = 0x8000_0000, 0x4000_0000, 0x2000_0000
_EXTENDED_ID, _STANDARD_ID = 0x1FFF_FFFF, 0x7FF

#: What the OBD loop's own socket receives while the receiver has the bus:
#: 0x700-0x7FF, every 11-bit diagnostic request and response.
DIAGNOSTIC_FILTERS: Final[CanFilters] = [{"can_id": 0x700, "can_mask": 0x700, "extended": False}]


def records_from(
    packet: Packet, power: VehiclePower, *, now: float, monotonic: float
) -> list[TelemetryRecord]:
    """The packet's frames as records, by the rules of ``can_bus.broadcast_tap``.

    Private traffic is left out, and a frame that another module sent says the
    bus is awake: at the moment the frame arrived, not now, because a backlog
    can be a minute old. The receiver's stamp is used as it is. The 5 s limit in
    ``frame_time`` is for a driver's stamp that may be stale or absent, and it
    would restamp exactly the frames this process exists to keep.
    """
    records = []
    heard: float | None = None
    for stamp_ns, word, length, data in packet.records:
        # Seconds the way python-can computes them: to the same last bit.
        seconds, nanoseconds = divmod(stamp_ns, 1_000_000_000)
        at = seconds + nanoseconds * 1e-9
        can_id = word & (_EXTENDED_ID if word & _EFF else _STANDARD_ID)
        if private_traffic.exclude_frame(can_id, at):
            continue
        if tells_a_module_is_awake(can_id, is_error=bool(word & _ERR)):
            heard = at
        kind: CanFrameKind | None = "error" if word & _ERR else "remote" if word & _RTR else None
        payload = b"" if word & _RTR else data[:length]
        records.append(TelemetryRecord.can(at, can_id, payload, frame_kind=kind))
    if heard is not None:
        power.note_bus_frame(at=monotonic - max(0.0, now - heard))
    return records


def wake_tap(power: VehiclePower) -> FrameTap:
    """What the OBD loop does with the frames on its own socket while the
    receiver records the bus: note that a module is talking, store nothing.

    The measurement feed's frames are this host's (``private_traffic``). Taking
    one for a module would keep the feed going on a bus that has gone to sleep."""

    def tap(msg: can.Message) -> None:
        awake = tells_a_module_is_awake(msg.arbitration_id, is_error=msg.is_error_frame)
        if awake and not private_traffic.exclude(msg):
            power.note_bus_frame()

    return tap


def _stats(counters: Counters) -> CanReceiveStats:
    return CanReceiveStats(
        frames=counters.records,
        parse_errors=0,
        queue_dropped=0,
        handoff=HandoffStats(
            accepted=counters.records,
            dropped=counters.overrun,
            high_water=counters.most_pending,
            capacity=counters.capacity,
            drains=counters.batches,
            max_batch=counters.largest,
        ),
        reconnects=max(0, counters.connections - 1),
        socket_dropped=counters.lost_reading,
    )


async def collect_can_from_receiver(
    spec: CanReceiverConfig,
    queue: asyncio.Queue[TelemetryRecord],
    stop_event: asyncio.Event,
    *,
    reconnect_policy: ReconnectPolicy | None = DEFAULT_RECONNECT_POLICY,
    on_receive_stats: ReceiveStatsCallback | None = None,
    on_state: Callable[[dict[str, Any]], None] | None = None,
    power: VehiclePower = VEHICLE_POWER,
) -> None:
    """Queue the receiver's frames until ``stop_event``.

    The daemon never goes back to reading the bus itself: two recorders of one
    bus would store every frame twice."""
    counters = Counters()

    def report() -> None:
        if on_receive_stats is not None:
            on_receive_stats(_stats(counters))
        if on_state is not None:
            on_state(counters.state())

    async def take(packet: Packet) -> None:
        records = records_from(packet, power, now=time.time(), monotonic=time.monotonic())
        await queue_when_room(queue, records)
        counters.queued(len(records))

    await follow(
        PROGRAM,
        spec.socket,
        take,
        stop_event,
        counters=counters,
        report=report,
        backlog_seconds=spec.backlog_seconds,
        reconnect_policy=reconnect_policy,
        unavailable="canary-can-rx unavailable; no CAN frames are being recorded",
    )


__all__ = [
    "DIAGNOSTIC_FILTERS",
    "PROGRAM",
    "collect_can_from_receiver",
    "records_from",
    "wake_tap",
]
