"""Opening a CAN bus, and the frame primitives every receive path shares (R02.12).

``bus_factory`` lived in ``can_collector``, the passive sniffer, whose
docstring says it never calls ``bus.send()`` — while most of its fifteen
importers transmit (the OBD control routes, calibration, the probe tools,
``preflight``). Whether a bus is ever written is the caller's business, not
the constructor's, so construction lives here. ``can_collector`` re-exports
``bus_factory`` and ``frame_to_record`` for existing callers.

Also here: :func:`receive_frame`, the one place a frame is taken off a bus
(slcan parse errors become counted, dropped frames — R02.1), and
:func:`frame_to_record`, stamped by the shared acquisition-time policy
(R02.4).
"""

from __future__ import annotations

import logging
import socket
import struct
from collections.abc import Callable
from typing import Any

import can

from src.collection import private_traffic
from src.collection.frame_time import frame_arrival
from src.collection.queueing import flush_dropped_can_frame_log, log_dropped_can_frame
from src.collection.vehicle_power import VehiclePower, is_tester_request
from src.config import CanBusConfig
from src.telemetry import CanFrameKind, TelemetryRecord

log = logging.getLogger(__name__)

FrameTap = Callable[[can.Message], None]
ParseErrorTap = Callable[[Exception], None]

#: A driver-level parse failure: python-can's slcan parser raises these on a
#: corrupt serial line. One malformed frame, never a configuration error.
FRAME_PARSE_ERRORS: tuple[type[Exception], ...] = (ValueError, IndexError)

#: Parse-error log throttle identity for a receiver that does not name one.
DEFAULT_PARSE_ERROR_OWNER = "can-obd-client"


#: Asked of the kernel for every CAN socket (H10.3). The default 208 KiB holds
#: about 135 ms of the Xterra's bus, and in the 2026-12-26 to 12-28 captures the
#: daemon stalled for twice that about once a minute, so frames were lost. The
#: kernel grants double what is asked: 6 MiB at just under 1 KiB a frame is about
#: 4 s at 1,600 frames/s, and 1.4 s of a saturated 500 kbit/s bus. It was half
#: that until a cold start on the truck's Pi still stopped the reader for 1.9 s
#: and lost 5,850 frames (H10.5, 2026-12-29). Much more would hold frames past
#: ``KERNEL_STAMP_MAX_SKEW_SECONDS``. It is only used while frames wait.
#: ``net.core.rmem_max`` caps the request, so ``systemd/sysctl-canary.conf``
#: raises that to match.
RECEIVE_BUFFER_BYTES = 3 * 1024 * 1024

#: ``SO_MEMINFO`` (Linux 4.12): the socket's memory counters as nine ``__u32``,
#: the last of which counts frames the kernel dropped because the receive buffer
#: was full. Neither ``can0``'s ``rx_dropped`` nor ``rx_over_errors`` includes
#: them. ``SO_RXQ_OVFL`` reports the same number, but as a second ancillary
#: message, and python-can asserts there is exactly one: every read after the
#: first drop would raise.
_SO_MEMINFO = 55
_MEMINFO = struct.Struct("=9I")
_MEMINFO_DROPS = 8


def bus_kwargs(interface: str, channel: str, bitrate: int) -> dict[str, Any]:
    """``can.Bus`` keyword arguments; ``bitrate`` is omitted for ``virtual``.

    The virtual backend rejects ``bitrate`` as unknown. One rule for the
    vehicle bus and the add-on sensor bus.
    """
    kwargs: dict[str, Any] = {"interface": interface, "channel": channel}
    if interface != "virtual":
        kwargs["bitrate"] = bitrate
    return kwargs


def bus_factory(spec: CanBusConfig) -> can.BusABC:
    """Construct a python-can Bus from config.

    Opening a bus says nothing about transmitting on it. The passive sniffer
    (``can_collector``) never calls ``bus.send()``; the OBD paths transmit
    through ``tx_gate``. Hardware bus-monitoring (no ACK either) is
    adapter-dependent: python-can's slcan ``listen_only=True`` sends the ``L``
    open command, but the knockoff "CANable2" CAN-FD adapter used in dev
    returns zero frames in that mode (its firmware doesn't honor ``L``), so
    the bus is opened normally (``O``). SocketCAN's listen-only is configured
    out-of-band via ``ip link set ... listen-only on`` (see
    docs/can-setup.md).
    """
    return open_bus(**bus_kwargs(spec.interface, spec.channel, spec.bitrate))


def open_bus(**kwargs: Any) -> can.BusABC:
    """``can.Bus``, with a receive buffer that outlasts a stall (H10.3).

    The one constructor for the vehicle bus and the add-on sensor bus, so
    neither can be opened with the kernel's default buffer.
    """
    bus = can.Bus(**kwargs)
    sock = _kernel_socket(bus)
    if sock is not None:
        _widen_receive_buffer(sock, channel=str(kwargs.get("channel")))
    return bus


#: The socket priority of the OBD loop's own bus while ``canary-can-rx`` records
#: (:func:`mark_as_polling`): the same constant as in ``rust/canary_acq/src/can.rs``.
#: 0-6 need no privilege, and 4 shares the default priority's transmit queue, so
#: it changes no frame's place in line.
POLLING_PRIORITY = 4


def mark_as_polling(bus: can.BusABC) -> None:
    """Tell ``canary-can-rx`` whose frames these are (H10.6).

    The receiver hears what every socket on this host sends. The OBD loop records
    its own exchanges as decoded readings, so its raw requests are left out;
    everybody else's (an ad-hoc request, another program's) are recorded. The mark
    is how the receiver tells them apart.
    """
    sock = _kernel_socket(bus)
    if sock is not None:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_PRIORITY, POLLING_PRIORITY)


def _kernel_socket(bus: can.BusABC) -> socket.socket | None:
    """The SocketCAN socket behind ``bus``; ``None`` for slcan, virtual and fakes."""
    sock = getattr(bus, "socket", None)
    return sock if isinstance(sock, socket.socket) else None


def _widen_receive_buffer(sock: socket.socket, *, channel: str) -> None:
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECEIVE_BUFFER_BYTES)
        granted = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
    except OSError as exc:
        log.warning("CAN receive buffer not changed", extra={"channel": channel, "error": str(exc)})
        return
    # Linux grants, and reports, double what was asked.
    if granted < 2 * RECEIVE_BUFFER_BYTES:
        log.warning(
            "the kernel capped the CAN receive buffer: a stalled daemon will lose frames "
            "sooner (net.core.rmem_max; scripts/install_pi.sh sets it)",
            extra={
                "channel": channel,
                "granted_bytes": granted,
                "wanted_bytes": 2 * RECEIVE_BUFFER_BYTES,
            },
        )


def socket_drops(bus: can.BusABC) -> int | None:
    """Frames the kernel dropped on ``bus`` because nobody read them in time.

    Counted since this bus was opened. ``None`` where there is no kernel socket
    to ask (slcan, a virtual bus) or it is already closed: unknown, not zero.
    """
    sock = _kernel_socket(bus)
    if sock is None:
        return None
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, _SO_MEMINFO, _MEMINFO.size)
    except OSError:
        return None
    if len(raw) < _MEMINFO.size:
        return None
    return int(_MEMINFO.unpack(raw)[_MEMINFO_DROPS])


def add_drops(first: int | None, second: int | None) -> int | None:
    """Two :func:`socket_drops` readings of different sockets, summed.

    ``None`` only when both are unknown.
    """
    if first is None:
        return second
    return first if second is None else first + second


def frame_to_record(msg: can.Message) -> TelemetryRecord:
    """Convert a python-can message into the shared telemetry schema.

    Stamped by :func:`~src.collection.frame_time.frame_arrival`, the policy
    the OBD path uses, so a broadcast row and an OBD reading from the same
    instant carry the same clock even when the driver stamp is stale (R02.4).

    Error and remote frames are tagged (``frame_kind``, P02.10): they keep
    their id spelling (``CAN_ERR_CRTL`` is ``0x4``), and change-only storage
    keeps every one, because each is an event (an RX overflow, a TX warning),
    not a repeating value.
    """
    kind: CanFrameKind | None = (
        "error" if msg.is_error_frame else "remote" if msg.is_remote_frame else None
    )
    return TelemetryRecord.can(
        frame_arrival(msg).at,
        int(msg.arbitration_id),
        bytes(msg.data),
        frame_kind=kind,
    )


def broadcast_tap(power: VehiclePower, push: Callable[[TelemetryRecord], object]) -> FrameTap:
    """What a raw-capture path does with every frame it hears (R23.9).

    Private traffic is skipped (W08.7: acquired while an exchange in this
    process held its id, the ECU backup's flash read; not telemetry). Any other
    frame that is not a tester request tells ``power`` the bus is awake, because
    another module talking is the only evidence of that (the OBD collector
    sleeps while none is, ``vehicle_power``); a tester request says nothing
    about the modules. Then the frame's record is handed to ``push``.

    The passive sniffer (``can_collector.CanReader``) and the CAN-OBD
    collector's ``on_frame`` both build their tap here, so the two cannot
    disagree about which frames count.
    """

    def tap(msg: can.Message) -> None:
        if private_traffic.exclude(msg):
            return
        if not is_tester_request(msg.arbitration_id):
            power.note_bus_frame()
        push(frame_to_record(msg))

    return tap


def receive_frame(
    bus: can.BusABC,
    *,
    timeout: float,
    on_frame: FrameTap | None,
    on_parse_error: ParseErrorTap | None = None,
    parse_error_owner: str = DEFAULT_PARSE_ERROR_OWNER,
) -> can.Message | None:
    """The one place a frame is taken off an OBD-owning bus.

    Whatever ``bus.recv`` returns is handed to ``on_frame`` first — before
    any caller looks at its arbitration id — so raw capture sees every frame
    exactly once regardless of which request, drain or probe was waiting.

    A driver parse error (:data:`FRAME_PARSE_ERRORS`) is a dropped frame, not
    an exception: it is reported to ``on_parse_error`` (the receiver's exact
    counter), logged through the throttled ``log_dropped_can_frame`` under
    ``parse_error_owner``, and ``None`` is returned. Letting it propagate
    ended the collector (R02.1): a ``ValueError`` raised inside a discovery
    probe reached ``run_with_reconnect(reraise=(ValueError,))``, which treats
    it as a configuration error. Every receiver goes through here, so none
    has to remember that.
    """
    try:
        msg = bus.recv(timeout=timeout)
    except FRAME_PARSE_ERRORS as exc:
        if on_parse_error is not None:
            on_parse_error(exc)
        log_dropped_can_frame(exc, owner=parse_error_owner)
        return None
    if msg is None:
        return None
    flush_dropped_can_frame_log(owner=parse_error_owner)
    if on_frame is not None:
        on_frame(msg)
    return msg


__all__ = [
    "DEFAULT_PARSE_ERROR_OWNER",
    "FRAME_PARSE_ERRORS",
    "RECEIVE_BUFFER_BYTES",
    "FrameTap",
    "ParseErrorTap",
    "add_drops",
    "broadcast_tap",
    "bus_factory",
    "bus_kwargs",
    "frame_to_record",
    "mark_as_polling",
    "open_bus",
    "receive_frame",
    "socket_drops",
]
