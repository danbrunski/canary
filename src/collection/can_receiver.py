"""The vehicle's broadcast frames, taken from ``canary-can-rx`` (H10.6).

``canary-can-rx`` (``rust/canary_acq``) is a process of its own that receives
the CAN bus and keeps the last five minutes. This collector fetches its frames
in batches and queues them, so a daemon that stalls, or is restarted, is late
rather than missing frames: they wait in the other process.

It is the ``process`` setting of ``hardware.can_receiver``. The daemon's own
readers (``can_collector``, and the tap in ``can_obd_collector``) are the other
one, and exactly one of the two records the bus. Both must turn a frame into
the same record; ``tests/test_can_receiver.py`` holds them to it.

**Nothing is dropped here.** A batch is queued only when the ingest queue has
room, and only then acknowledged. Until it is, the receiver would send it again
to the next connection. What can be lost is counted by the receiver, and only
there: frames the kernel dropped before it read them, and frames that fell off
the end of its history because the daemon was away too long.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import struct
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import can
from can.typechecking import CanFilters

from src.collection import private_traffic
from src.collection.can_bus import FrameTap
from src.collection.can_collector import CanReceiveStats, ReceiveStatsCallback
from src.collection.queueing import HandoffStats
from src.collection.reconnect import (
    DEFAULT_RECONNECT_POLICY,
    ReconnectPolicy,
    run_with_reconnect,
)
from src.collection.vehicle_power import VEHICLE_POWER, VehiclePower, is_tester_request
from src.config import CanReceiverConfig
from src.telemetry import CanFrameKind, TelemetryRecord

log = logging.getLogger(__name__)

#: ``rust/canary_acq/src/wire.rs`` is the other half of what follows, and
#: ``tests/fixtures/acq_wire/can_v1.txt`` holds the bytes both are tested on.
PROTOCOL_VERSION: Final = 1
_HELLO, _BATCH = 0, 1
_SUBSCRIBE, _ACK = 1, 2
_LINK_UP = 1
_HEADER = struct.Struct("<HHI5QIIQQ")
_FRAME = struct.Struct("<qIB3x8s")
_REQUEST = struct.Struct("<HHIQ")
_ANY_AGE = 0xFFFF_FFFF
#: Larger than any packet, so a truncated read cannot pass for a whole one.
_PACKET_BYTES = 64 * 1024

#: SocketCAN's id word.
_EFF, _RTR, _ERR = 0x8000_0000, 0x4000_0000, 0x2000_0000
_EXTENDED_ID, _STANDARD_ID = 0x1FFF_FFFF, 0x7FF

#: The receiver sends something every second, frames or not.
SILENT_SECONDS = 5.0
#: Records wait in the receiver while the ingest queue is fuller than this: the
#: other collectors drop what they cannot queue, so the rest is theirs.
QUEUE_SHARE = 0.5
_ROOM_POLL_SECONDS = 0.01

#: What the OBD loop's own socket receives while the receiver has the bus:
#: 0x700-0x7FF, every 11-bit diagnostic request and response.
DIAGNOSTIC_FILTERS: Final[CanFilters] = [{"can_id": 0x700, "can_mask": 0x700, "extended": False}]


class CanReceiverError(RuntimeError):
    """The receiver sent something this daemon cannot use, or went silent."""


@dataclass(frozen=True)
class Packet:
    """One message from the receiver. The counters are its totals."""

    first_seq: int
    #: ``(stamp in ns, SocketCAN id word, length, data)`` per frame.
    frames: list[tuple[int, int, int, bytes]]
    kernel_dropped: int
    overrun: int
    expired: int
    pending: int
    link_up: bool
    instance: int
    capacity: int

    @property
    def next_seq(self) -> int:
        return self.first_seq + len(self.frames)


def parse_packet(data: bytes) -> Packet:
    if len(data) < _HEADER.size:
        raise CanReceiverError(f"a {len(data)}-byte packet from canary-can-rx")
    (
        version,
        kind,
        count,
        first_seq,
        _received,
        kernel_dropped,
        overrun,
        expired,
        pending,
        flags,
        instance,
        capacity,
    ) = _HEADER.unpack_from(data)
    if version != PROTOCOL_VERSION:
        raise CanReceiverError(
            f"canary-can-rx speaks protocol {version}, this daemon {PROTOCOL_VERSION}: "
            "rebuild and restart it (scripts/update_canary.sh)"
        )
    if kind not in (_HELLO, _BATCH) or len(data) != _HEADER.size + count * _FRAME.size:
        raise CanReceiverError(f"malformed packet: kind {kind}, {count} frames, {len(data)} bytes")
    return Packet(
        first_seq=first_seq,
        frames=list(_FRAME.iter_unpack(data[_HEADER.size :])),
        kernel_dropped=kernel_dropped,
        overrun=overrun,
        expired=expired,
        pending=pending,
        link_up=bool(flags & _LINK_UP),
        instance=instance,
        capacity=capacity,
    )


def subscribe_request(backlog_seconds: float | None) -> bytes:
    """Ask for every frame not acknowledged yet, or (with ``backlog_seconds``)
    only those of them that are no older."""
    age = _ANY_AGE if backlog_seconds is None else round(backlog_seconds * 1000)
    return _REQUEST.pack(PROTOCOL_VERSION, _SUBSCRIBE, age, 0)


def ack_request(next_seq: int) -> bytes:
    return _REQUEST.pack(PROTOCOL_VERSION, _ACK, 0, next_seq)


def records_from(
    packet: Packet, power: VehiclePower, *, now: float, monotonic: float
) -> list[TelemetryRecord]:
    """The packet's frames as records, by the rules of ``can_bus.broadcast_tap``.

    Private traffic is left out, and any frame but a tester's request says the
    bus is awake: at the moment the frame arrived, not now, because a backlog
    can be a minute old. The receiver's stamp is used as it is. The 5 s limit in
    ``frame_time`` is for a driver's stamp that may be stale or absent, and it
    would restamp exactly the frames this process exists to keep.
    """
    records = []
    heard: float | None = None
    for stamp_ns, word, length, data in packet.frames:
        # Seconds the way python-can computes them: to the same last bit.
        seconds, nanoseconds = divmod(stamp_ns, 1_000_000_000)
        at = seconds + nanoseconds * 1e-9
        can_id = word & (_EXTENDED_ID if word & _EFF else _STANDARD_ID)
        if private_traffic.exclude_frame(can_id, at):
            continue
        if not is_tester_request(can_id):
            heard = at
        kind: CanFrameKind | None = "error" if word & _ERR else "remote" if word & _RTR else None
        payload = b"" if word & _RTR else data[:length]
        records.append(TelemetryRecord.can(at, can_id, payload, frame_kind=kind))
    if heard is not None:
        power.note_bus_frame(at=monotonic - max(0.0, now - heard))
    return records


def wake_tap(power: VehiclePower) -> FrameTap:
    """What the OBD loop does with the frames on its own socket while the
    receiver records the bus: note that a module is talking, store nothing."""

    def tap(msg: can.Message) -> None:
        if not is_tester_request(msg.arbitration_id):
            power.note_bus_frame()

    return tap


class _Counters:
    """This daemon's share of the receiver's totals, across connections."""

    def __init__(self) -> None:
        self.frames = 0
        self.batches = 0
        self.largest = 0
        self.most_pending = 0
        self.capacity = 0
        self.connections = 0
        self.connected = False
        self.link_up = False
        self.pending = 0
        self.expired = 0
        self.error: str | None = None
        self._lost = {"kernel_dropped": 0, "overrun": 0}
        self._seen: dict[str, int] = {}
        self._instance: int | None = None

    def subscribed(self, hello: Packet) -> None:
        self.connections += 1
        self.connected = True
        self.error = None
        self.capacity = hello.capacity
        self.expired = hello.expired
        if self._instance is None:
            # What it lost before this daemon first subscribed is not this
            # daemon's loss.
            self._seen = {name: getattr(hello, name) for name in self._lost}
        elif self._instance != hello.instance:
            log.warning("canary-can-rx was restarted: frames it held are gone")
            self._seen = dict.fromkeys(self._lost, 0)
        self._instance = hello.instance
        self.take(hello)

    def take(self, packet: Packet) -> None:
        self.link_up = packet.link_up
        self.pending = packet.pending
        self.most_pending = max(self.most_pending, packet.pending)
        for name in self._lost:
            total = getattr(packet, name)
            self._lost[name] += total - self._seen[name]
            self._seen[name] = total

    def queued(self, records: int) -> None:
        self.frames += records
        self.batches += 1
        self.largest = max(self.largest, records)

    def disconnected(self, error: str) -> None:
        self.connected = self.link_up = False
        self.error = error

    def stats(self) -> CanReceiveStats:
        return CanReceiveStats(
            frames=self.frames,
            parse_errors=0,
            queue_dropped=0,
            handoff=HandoffStats(
                accepted=self.frames,
                dropped=self._lost["overrun"],
                high_water=self.most_pending,
                capacity=self.capacity,
                drains=self.batches,
                max_batch=self.largest,
            ),
            reconnects=max(0, self.connections - 1),
            socket_dropped=self._lost["kernel_dropped"],
        )

    def state(self) -> dict[str, Any]:
        """``/status.health.can_receiver``."""
        return {
            "connected": self.connected,
            "link_up": self.link_up,
            "pending": self.pending,
            "expired_total": self.expired,
            "connections": self.connections,
            "error": self.error,
        }


async def _connect(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, str(path))
    except BaseException:
        sock.close()
        raise
    return sock


async def _packet(sock: socket.socket) -> Packet:
    try:
        async with asyncio.timeout(SILENT_SECONDS):
            data = await asyncio.get_running_loop().sock_recv(sock, _PACKET_BYTES)
    except TimeoutError:
        raise CanReceiverError(f"nothing from canary-can-rx for {SILENT_SECONDS:g} s") from None
    if not data:
        raise CanReceiverError("canary-can-rx closed the connection")
    return parse_packet(data)


async def _wait_for_room(queue: asyncio.Queue[TelemetryRecord], count: int) -> None:
    if queue.maxsize <= 0:
        return
    limit = max(0, int(queue.maxsize * QUEUE_SHARE) - count)
    while queue.qsize() > limit:
        await asyncio.sleep(_ROOM_POLL_SECONDS)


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

    A receiver that is missing or fails is tried again on the reconnect
    schedule and named in ``on_state``. The daemon never goes back to reading
    the bus itself: two recorders of one bus would store every frame twice, and
    a silent change of method would hide that the receiver is down.
    """
    counters = _Counters()

    def report() -> None:
        if on_receive_stats is not None:
            on_receive_stats(counters.stats())
        if on_state is not None:
            on_state(counters.state())

    async def attempt(capture: Callable[[socket.socket], None]) -> None:
        try:
            sock = await _connect(spec.socket)
            capture(sock)
            await serve(sock)
        except (OSError, CanReceiverError) as exc:
            counters.disconnected(f"{type(exc).__name__}: {exc}")
            report()
            raise

    async def serve(sock: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        # The age limit is for what happened before this daemon started. Once it
        # is recording, a frame it has not had is owed however late it comes.
        fresh_start = counters.connections == 0
        await loop.sock_sendall(
            sock, subscribe_request(spec.backlog_seconds if fresh_start else None)
        )
        counters.subscribed(await _packet(sock))
        log.info(
            "receiving CAN from canary-can-rx",
            extra={"socket": str(spec.socket), "waiting_frames": counters.pending},
        )
        report()
        reported = loop.time()
        while True:
            packet = await _packet(sock)
            counters.take(packet)
            if packet.frames:
                records = records_from(packet, power, now=time.time(), monotonic=time.monotonic())
                await _wait_for_room(queue, len(records))
                for record in records:
                    queue.put_nowait(record)
                counters.queued(len(records))
                await loop.sock_sendall(sock, ack_request(packet.next_seq))
            # Every heartbeat (one a second), and a busy bus five times a second.
            if not packet.frames or loop.time() - reported >= 0.2:
                report()
                reported = loop.time()

    async def attempt_until_stopped(capture: Callable[[socket.socket], None]) -> None:
        # Stopping ends a wait for the next packet, or for room in the queue,
        # at once. A batch not yet acknowledged stays with the receiver.
        run = asyncio.ensure_future(attempt(capture))
        stopping = asyncio.ensure_future(stop_event.wait())
        try:
            await asyncio.wait({run, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if run.done():
                await run
        finally:
            for task in (run, stopping):
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task

    report()
    try:
        await run_with_reconnect(
            attempt_until_stopped,
            stop_event=stop_event,
            policy=reconnect_policy,
            teardown=lambda sock: sock.close(),
            log=log,
            reconnect_message="canary-can-rx unavailable; no CAN frames are being recorded",
            log_extra=lambda: {"socket": str(spec.socket)},
        )
    finally:
        report()


__all__ = [
    "DIAGNOSTIC_FILTERS",
    "PROTOCOL_VERSION",
    "CanReceiverError",
    "Packet",
    "ack_request",
    "collect_can_from_receiver",
    "parse_packet",
    "records_from",
    "subscribe_request",
    "wake_tap",
]
