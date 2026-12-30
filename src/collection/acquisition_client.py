"""The daemon's side of the Rust acquisition programs (``rust/canary_acq``, H10).

Each program reads one device in a process of its own and keeps the last few
minutes. The daemon connects, asks for what it has not had, and acknowledges
each batch once the records are in its ingest queue. A daemon that stalls, or
is restarted, is then late rather than missing data: it waits in the other
process.

:func:`follow` is that conversation, for any program. What a record is, and what
to do with it, is the caller's (:mod:`src.collection.can_receiver`,
:mod:`src.collection.hat_adc_process`).

**Nothing is dropped here.** A batch is queued only when the ingest queue has
room, and only then acknowledged. Until it is, the program would send it again
to the next connection. What can be lost is counted by the program, and only
there: what it could not read in time, and what fell off the end of its history
because the daemon was away too long.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import struct
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from src.collection.reconnect import ReconnectPolicy, run_with_reconnect
from src.telemetry import TelemetryRecord

log = logging.getLogger(__name__)

#: ``rust/canary_acq/src/wire.rs`` is the other half of what follows, and
#: ``tests/fixtures/acq_wire/`` holds the bytes both are tested on.
PROTOCOL_VERSION: Final = 1
_HELLO, _BATCH = 0, 1
_SUBSCRIBE, _ACK, _LATEST, _CONFIGURE = 1, 2, 3, 4
_LINK_UP, _REALTIME = 1, 2
_HEADER = struct.Struct("<HHI5QIIQQ")
_REQUEST = struct.Struct("<HHIQ")
_ANY_AGE = 0xFFFF_FFFF
#: Larger than any packet, so a truncated read cannot pass for a whole one.
PACKET_BYTES: Final = 64 * 1024

#: A program sends something every second, records or not.
SILENT_SECONDS = 5.0
#: Records wait in the program while the ingest queue is fuller than this: the
#: other collectors drop what they cannot queue, so the rest is theirs.
QUEUE_SHARE = 0.5
_ROOM_POLL_SECONDS = 0.01
#: A busy device reports its counters this often; an idle one every second.
_REPORT_SECONDS = 0.2


class AcquisitionError(RuntimeError):
    """The program sent something this daemon cannot use, or went silent."""


@dataclass(frozen=True)
class Program:
    """One of the programs, and the layout of its records."""

    #: Its name, which is also its systemd service's.
    name: str
    #: The stamp in ns comes first in every one.
    record: struct.Struct


@dataclass(frozen=True)
class Packet:
    """One message from a program. The counters are its totals."""

    first_seq: int
    records: list[tuple[Any, ...]]
    #: Lost before the program had them.
    lost_reading: int
    #: Overwritten in its history before the daemon took them.
    overrun: int
    #: Left out because they were older than a new daemon asked for.
    expired: int
    pending: int
    link_up: bool
    realtime: bool
    instance: int
    capacity: int

    @property
    def next_seq(self) -> int:
        return self.first_seq + len(self.records)


def parse_packet(program: Program, data: bytes) -> Packet:
    if len(data) < _HEADER.size:
        raise AcquisitionError(f"a {len(data)}-byte packet from {program.name}")
    (
        version,
        kind,
        count,
        first_seq,
        _received,
        lost_reading,
        overrun,
        expired,
        pending,
        flags,
        instance,
        capacity,
    ) = _HEADER.unpack_from(data)
    if version != PROTOCOL_VERSION:
        raise AcquisitionError(
            f"{program.name} speaks protocol {version}, this daemon {PROTOCOL_VERSION}: "
            "rebuild and restart it (scripts/update_canary.sh)"
        )
    if kind not in (_HELLO, _BATCH) or len(data) != _HEADER.size + count * program.record.size:
        raise AcquisitionError(f"malformed packet: kind {kind}, {count} records, {len(data)} bytes")
    return Packet(
        first_seq=first_seq,
        records=list(program.record.iter_unpack(data[_HEADER.size :])),
        lost_reading=lost_reading,
        overrun=overrun,
        expired=expired,
        pending=pending,
        link_up=bool(flags & _LINK_UP),
        realtime=bool(flags & _REALTIME),
        instance=instance,
        capacity=capacity,
    )


def subscribe_request(backlog_seconds: float | None) -> bytes:
    """Ask for every record not acknowledged yet, or (with ``backlog_seconds``)
    only those of them that are no older."""
    age = _ANY_AGE if backlog_seconds is None else round(backlog_seconds * 1000)
    return _REQUEST.pack(PROTOCOL_VERSION, _SUBSCRIBE, age, 0)


def ack_request(next_seq: int) -> bytes:
    return _REQUEST.pack(PROTOCOL_VERSION, _ACK, 0, next_seq)


def latest_request() -> bytes:
    """Ask for the newest record, once, on a connection of its own."""
    return _REQUEST.pack(PROTOCOL_VERSION, _LATEST, 0, 0)


def configure_request(setup: bytes) -> bytes:
    """Say how to read the device; ``setup`` is that program's own layout."""
    return _REQUEST.pack(PROTOCOL_VERSION, _CONFIGURE, 0, 0) + setup


class Counters:
    """This daemon's share of a program's totals, across connections."""

    def __init__(self) -> None:
        self.records = 0
        self.batches = 0
        self.largest = 0
        self.most_pending = 0
        self.capacity = 0
        self.connections = 0
        self.connected = False
        self.link_up = False
        self.realtime = False
        self.pending = 0
        self.expired = 0
        self.error: str | None = None
        self.lost_reading = 0
        self.overrun = 0
        self._seen = (0, 0)
        self._instance: int | None = None

    def subscribed(self, program: Program, hello: Packet) -> None:
        self.connections += 1
        self.connected = True
        self.error = None
        self.capacity = hello.capacity
        self.expired = hello.expired
        if self._instance is None:
            # What it lost before this daemon first subscribed is not this
            # daemon's loss.
            self._seen = (hello.lost_reading, hello.overrun)
        elif self._instance != hello.instance:
            log.warning("%s was restarted: what it held is gone", program.name)
            self._seen = (0, 0)
        self._instance = hello.instance
        self.take(hello)

    def take(self, packet: Packet) -> None:
        self.link_up = packet.link_up
        self.realtime = packet.realtime
        self.pending = packet.pending
        self.most_pending = max(self.most_pending, packet.pending)
        self.lost_reading += packet.lost_reading - self._seen[0]
        self.overrun += packet.overrun - self._seen[1]
        self._seen = (packet.lost_reading, packet.overrun)

    def queued(self, records: int) -> None:
        self.records += records
        self.batches += 1
        self.largest = max(self.largest, records)

    def disconnected(self, error: str) -> None:
        self.connected = self.link_up = self.realtime = False
        self.error = error

    def state(self) -> dict[str, Any]:
        """What ``/status.health`` shows of the connection."""
        return {
            "connected": self.connected,
            "link_up": self.link_up,
            "pending": self.pending,
            "expired_total": self.expired,
            "connections": self.connections,
            "error": self.error,
        }


async def queue_when_room(
    queue: asyncio.Queue[TelemetryRecord], records: Sequence[TelemetryRecord]
) -> None:
    """Put all of ``records``, once they fit in this collector's share."""
    if queue.maxsize > 0:
        limit = max(0, int(queue.maxsize * QUEUE_SHARE) - len(records))
        while queue.qsize() > limit:
            await asyncio.sleep(_ROOM_POLL_SECONDS)
    for record in records:
        queue.put_nowait(record)


async def _connect(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, str(path))
    except BaseException:
        sock.close()
        raise
    return sock


async def _readable(sock: socket.socket) -> None:
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[None] = loop.create_future()

    def wake() -> None:
        if not ready.done():
            ready.set_result(None)

    loop.add_reader(sock, wake)
    try:
        await ready
    finally:
        loop.remove_reader(sock)


async def _packet(program: Program, sock: socket.socket) -> Packet:
    # The wait and the read are apart because it may be this daemon that said
    # nothing for so long: the time is then up and the packet is here. (A read
    # that is cancelled can also have taken a packet, which would be gone.)
    with suppress(TimeoutError):
        async with asyncio.timeout(SILENT_SECONDS):
            await _readable(sock)
    try:
        data = sock.recv(PACKET_BYTES)
    except BlockingIOError:
        raise AcquisitionError(f"nothing from {program.name} for {SILENT_SECONDS:g} s") from None
    if not data:
        raise AcquisitionError(f"{program.name} closed the connection")
    return parse_packet(program, data)


async def follow(
    program: Program,
    path: Path,
    take: Callable[[Packet], Awaitable[None]],
    stop_event: asyncio.Event,
    *,
    counters: Counters,
    report: Callable[[], None],
    backlog_seconds: float,
    reconnect_policy: ReconnectPolicy | None,
    unavailable: str,
    setup: bytes | None = None,
) -> None:
    """Hand every packet to ``take``, and acknowledge it when that returns,
    until ``stop_event``.

    A program that is missing or fails is tried again on the reconnect schedule
    and named in ``counters``, which ``report`` is told about; ``unavailable``
    is what the log says each time. Reading the device directly instead would
    hide that the program is down, so nothing here does.
    """

    async def attempt(capture: Callable[[socket.socket], None]) -> None:
        try:
            sock = await _connect(path)
            capture(sock)
            await serve(sock)
        except (OSError, AcquisitionError) as exc:
            counters.disconnected(f"{type(exc).__name__}: {exc}")
            report()
            raise

    async def serve(sock: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        if setup is not None:
            await loop.sock_sendall(sock, configure_request(setup))
        # The age limit is for what happened before this daemon started. Once it
        # is recording, a record it has not had is owed however late it comes.
        fresh_start = counters.connections == 0
        await loop.sock_sendall(sock, subscribe_request(backlog_seconds if fresh_start else None))
        previous = await _packet(program, sock)
        counters.subscribed(program, previous)
        log.info(
            "receiving from %s",
            program.name,
            extra={"socket": str(path), "waiting": counters.pending},
        )
        report()
        reported = loop.time()
        while True:
            packet = await _packet(program, sock)
            overrun = packet.overrun - previous.overrun
            if packet.first_seq != previous.next_seq + overrun:
                # Acknowledging this one would write off what is missing.
                raise AcquisitionError(
                    f"{program.name} went from record {previous.next_seq} to {packet.first_seq}"
                )
            previous = packet
            counters.take(packet)
            if packet.records:
                await take(packet)
                await loop.sock_sendall(sock, ack_request(packet.next_seq))
            if not packet.records or loop.time() - reported >= _REPORT_SECONDS:
                report()
                reported = loop.time()

    async def attempt_until_stopped(capture: Callable[[socket.socket], None]) -> None:
        # Stopping ends a wait for the next packet, or for room in the queue,
        # at once. A batch not yet acknowledged stays with the program.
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
            reconnect_message=unavailable,
            log_extra=lambda: {"socket": str(path)},
        )
    finally:
        report()


def latest_record(program: Program, path: Path, *, timeout: float) -> tuple[Any, ...] | None:
    """The newest record ``program`` has, or ``None``. Blocks up to ``timeout``.
    Leaves the daemon's subscription alone."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(latest_request())
        data = sock.recv(PACKET_BYTES)
    records = parse_packet(program, data).records
    return records[-1] if records else None


__all__ = [
    "PROTOCOL_VERSION",
    "AcquisitionError",
    "Counters",
    "Packet",
    "Program",
    "ack_request",
    "configure_request",
    "follow",
    "latest_record",
    "latest_request",
    "parse_packet",
    "queue_when_room",
    "subscribe_request",
]
