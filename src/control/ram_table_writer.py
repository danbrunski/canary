"""Send a planned table change to an ECM running UpRev's patch, over the K-line (W11).

An ECM running CANary's own ROM goes through :mod:`src.control.ram_table_receiver`
instead. This path retires with the patch (W12.C3), so nothing new is built on it.

The write is volatile: RAM only, and a restart loads the flashed table again. It
needs no flash permission (AGENTS.md: the ECM's RAM tables are volatile writes),
but the ECM checks nothing about it, so everything the change relies on is
checked here:

* only a :class:`~src.analysis.ram_tables.TableChangePlan` can be sent, and the
  link refuses any address outside the table window by itself;
* the ECM must identify itself as running the patch the plan was made for;
* the live table must still be the one the plan was made from;
* the vehicle must be parked, at idle or with the engine off, on a fresh reading,
  before every request;
* the restart marker is cleared before the first table byte, so from then on
  turning the key off and on is a way back that does not need CANary;
* the whole table is read back. A change that did not land whole is undone.

:func:`apply_table_change` raises when it refused before writing a table byte.
After that it never raises: it returns what the ECM was *read* to hold.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from src.analysis.ram_tables import (
    RamTableRefusalError,
    RamTables,
    RamWrite,
    TableChangePlan,
)
from src.collection.kline import protocol as kp
from src.collection.kline.transport import KlineTransport
from src.control.audit import ControlAuditLogger
from src.control.nonvolatile_write import NonvolatileWriteSignals
from src.vehicle_state import KEY_ON_STATES

logger = logging.getLogger(__name__)

#: Above this the engine is not idling. The Xterra's warm idle is about 650 rpm
#: and a cold one stays under this; a change waits for a fast idle to settle.
MAX_IDLE_RPM = 1200.0
#: A road speed older than this says nothing about now.
MAX_SPEED_AGE_SECONDS = 2.0
_REPLY_TIMEOUT_S = 0.3
_PENDING_MAX_S = 5.0
_START_ATTEMPTS = 3

Outcome = Literal["applied", "restored", "unknown"]


class TableLinkError(RuntimeError):
    """The ECM refused a request, or answered something else."""


class TableLink(Protocol):
    """The live ECM's tables. Nothing here takes an arbitrary write address."""

    def reopen(self) -> None:
        """Start the diagnostic session again, after a failure may have ended it."""

    def require_identity(self) -> None:
        """Refuse an ECM that is not running the patch these addresses belong to."""

    def read(self, address: int, size: int) -> bytes: ...

    def read_window(self, address: int) -> bytes: ...

    def read_table(self) -> bytes: ...

    def read_marker(self) -> int: ...

    def clear_marker(self) -> None: ...

    def write(self, address: int, data: bytes) -> None: ...


class KlineTableLink:
    """UpRev's memory service over the K-line.

    The caller owns ``transport`` and has already started the session: the K-line
    collector does both (:mod:`src.collection.kline.actions`).
    """

    def __init__(
        self,
        transport: KlineTransport,
        spec: RamTables,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._spec = spec
        self._gap = transport.profile.timing.p3_min_ms / 1000.0
        self._sleep = sleep
        self._clock = clock

    def reopen(self) -> None:
        for attempt in range(1, _START_ATTEMPTS + 1):
            try:
                self._transport.start_communication()
                return
            except Exception:
                if attempt == _START_ATTEMPTS:
                    raise
                self._sleep(0.5)

    def _ask(self, function: int, body: bytes, reply_length: int) -> bytes:
        service = self._spec.service
        self._sleep(self._gap)
        self._transport.send_frame(kp.encode_length_frame(bytes([service.sid, function]) + body))
        deadline = self._clock() + _PENDING_MAX_S
        while True:
            reply = kp.decode_length_frame(self._transport.read_frame("length", _REPLY_TIMEOUT_S))
            if reply[:1] != b"\x7f" or reply[2:3] != b"\x78" or self._clock() > deadline:
                break
        if reply[:1] != bytes([service.sid + kp.POSITIVE_OFFSET]) or len(reply) != reply_length + 1:
            raise TableLinkError(
                f"{service.sid:02X} {function:02X} was answered {reply.hex(' ') or 'nothing'}"
            )
        return reply[1:]

    def identify(self) -> bytes:
        service = self._spec.service
        return self._ask(service.identify_function, b"\x00", service.read_size)

    def require_identity(self) -> None:
        if self.identify() != self._spec.service.identity_bytes:
            raise RamTableRefusalError(
                "not_this_patch", "the ECM does not identify as the patch these addresses are for"
            )

    def _read(self, address: int) -> bytes:
        service = self._spec.service
        return self._ask(service.read_function, address.to_bytes(4, "big"), service.read_size)

    def read(self, address: int, size: int) -> bytes:
        step = self._spec.service.read_size
        return b"".join(self._read(address + k) for k in range(0, size, step))[:size]

    def read_window(self, address: int) -> bytes:
        """As many bytes as the table window holds, from ``address``: the live
        table, or the flashed one it was loaded from."""
        return self.read(address, self._spec.window.size)

    def read_table(self) -> bytes:
        return self.read_window(self._spec.window.address)

    def read_marker(self) -> int:
        return int.from_bytes(self._read(self._spec.restart_marker.address)[:4], "big")

    def clear_marker(self) -> None:
        self._send(self._spec.restart_marker.address, bytes(4))

    def write(self, address: int, data: bytes) -> None:
        window = self._spec.window
        if not window.address <= address <= address + len(data) - 1 <= window.end:
            raise TableLinkError(
                f"refused: {len(data)} bytes at 0x{address:08X} are not inside the table window"
            )
        self._send(address, data)

    def _send(self, address: int, data: bytes) -> None:
        service = self._spec.service
        if not 1 <= len(data) <= service.max_write_bytes:
            raise TableLinkError(f"refused: {len(data)} bytes in one write")
        self._ask(service.write_function, address.to_bytes(4, "big") + data, 0)


@dataclass(frozen=True)
class TableChangeOutcome:
    """What the ECM holds now. ``table_id`` is ``None`` when that is not known."""

    outcome: Outcome
    table_id: str | None
    detail: str
    requests_sent: int
    seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "table_id": self.table_id,
            "detail": self.detail,
            "requests_sent": self.requests_sent,
            "seconds": round(self.seconds, 2),
        }


def parked_refusal(signals: NonvolatileWriteSignals) -> str | None:
    """Why the vehicle is not known to be parked with the key on, or ``None``."""
    state = signals.vehicle_state
    # Holding the ECM for the K-line pauses CANary's own polling, so with the
    # engine off the verdict turns ``passive`` 10 s in, part-way through a change.
    # A broadcast engine speed (only ever a fresh one) still shows the key is on.
    asking_paused = state.state == "passive" and state.broadcast_rpm is not None
    if state.state not in KEY_ON_STATES and not asking_paused:
        return f"the vehicle state is {state.state}; it must be engine_running or ignition_only"
    speed, age = signals.vehicle_speed_kph, signals.vehicle_speed_freshness_seconds
    if speed is None or age is None or age > MAX_SPEED_AGE_SECONDS:
        return "there is no fresh road speed, so nothing shows the vehicle is stationary"
    if speed != 0:
        return f"the vehicle is moving ({speed:g} km/h)"
    speeds = [rpm for rpm in (state.rpm, state.broadcast_rpm) if rpm is not None]
    if not speeds:
        return "there is no engine speed reading"
    if max(speeds) > MAX_IDLE_RPM:
        return f"the engine is at {max(speeds):.0f} rpm, above the {MAX_IDLE_RPM:.0f} idle limit"
    return None


def require_parked(read_signals: Callable[[], NonvolatileWriteSignals]) -> None:
    reason = parked_refusal(read_signals())
    if reason is not None:
        raise RamTableRefusalError("not_parked", reason)


def _check_ecm(plan: TableChangePlan, link: TableLink) -> None:
    link.require_identity()
    if link.read_table() != plan.live:
        raise RamTableRefusalError(
            "table_moved",
            f"the ECM no longer runs {plan.live_id}, the table this change was planned from; "
            "read it again and plan again",
        )


def apply_table_change(
    plan: TableChangePlan,
    link: TableLink,
    *,
    read_signals: Callable[[], NonvolatileWriteSignals],
    audit: ControlAuditLogger,
    monotonic: Callable[[], float] = time.monotonic,
) -> TableChangeOutcome:
    """Send ``plan`` and return what the ECM was read to hold afterwards."""
    started = monotonic()
    summary = plan.summary()
    try:
        require_parked(read_signals)
        _check_ecm(plan, link)
        require_parked(read_signals)
        link.clear_marker()
        if (marker := link.read_marker()) != 0:
            raise RamTableRefusalError(
                "marker_not_cleared",
                f"the restart marker still reads 0x{marker:08X}, so a restart might keep a "
                "changed table; no table byte was sent",
            )
    except Exception as exc:
        record_change(audit, "refused", {**summary, "reason": str(exc)})
        raise

    sent = 0
    failure: str | None = None
    try:
        for write in plan.writes:
            require_parked(read_signals)
            sent += 1  # counted first: a write whose reply was lost may have landed
            link.write(write.address, write.after)
        if link.read_table() != plan.target:
            failure = "the table read back is not the one that was sent"
    except Exception as exc:  # noqa: BLE001 - whatever stopped it, the table is half changed
        failure = str(exc) or type(exc).__name__

    if failure is None:
        outcome: Outcome = "applied"
        held: str | None = plan.target_id
        detail = f"{len(plan.cells)} cells changed and the whole table read back"
    elif _restore(link, plan.writes[:sent], plan.live):
        outcome, held = "restored", plan.live_id
        detail = f"the change failed ({failure}); the table it started from is back"
    else:
        outcome, held = "unknown", None
        detail = (
            f"the change failed ({failure}) and the old table could not be confirmed. Do not "
            "drive: turn the key off, wait for the ECM to shut down, and restart. The restart "
            f"loads the flashed table"
        )
        logger.error("RAM table change left the ECM's table unknown: %s", failure)
    result = TableChangeOutcome(outcome, held, detail, sent, monotonic() - started)
    record_change(audit, outcome, {**summary, **result.to_dict()})
    return result


def record_change(audit: ControlAuditLogger, result: str, payload: dict[str, Any]) -> None:
    """A full disk must not hide what happened to the ECM."""
    try:
        audit.record(action="ram_tables.apply", result=result, payload=payload)
    except OSError:
        logger.exception("could not record a RAM table change (%s)", result)


def _restore(link: TableLink, writes: tuple[RamWrite, ...], live: bytes) -> bool:
    """Put back every cell that may have changed; true only when read back whole.

    Not gated on being parked: a table that is half one tune and half another is
    worse than finishing the way back.
    """
    for attempt in range(2):
        try:
            if attempt:
                link.reopen()
            for write in writes:
                link.write(write.address, write.before)
            if link.read_table() == live:
                return True
        except Exception:  # noqa: BLE001 - reported as unknown when both tries fail
            logger.warning("restoring the ECM's RAM table failed", exc_info=True)
    return False


__all__ = [
    "MAX_IDLE_RPM",
    "MAX_SPEED_AGE_SECONDS",
    "KlineTableLink",
    "TableChangeOutcome",
    "TableLink",
    "TableLinkError",
    "apply_table_change",
    "parked_refusal",
    "record_change",
    "require_parked",
]
