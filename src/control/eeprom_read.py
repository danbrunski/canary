"""Read the ECM's EEPROM over CAN (W14.A1). It cannot write it.

Service 0xA0 has three requests that read the chip. Beside them are requests that write
one word or byte, and five that overwrite the whole chip. :class:`EepromRead` is the only
thing :class:`EepromLink` sends to that service, and it cannot be made for any other
sub-function, so no caller can send a write by mistake. Writing the EEPROM is a
non-volatile write and this module is not the place for one.

The service answers in a diagnostic session in which the ECM ignores Mode 01, so
:func:`eeprom_session` always hands the normal session back.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType

import can

from src.analysis.eeprom import BLOCK_BYTES, EepromRecipe
from src.collection import private_traffic, tx_gate
from src.collection.can_obd_client import CanObdClient
from src.collection.isotp import DEFAULT_REQUEST_ID, nrc_name

log = logging.getLogger(__name__)

HOLDER: tx_gate.TurnHolder = "eeprom_read"
#: Both reads of the chip (:class:`~src.control.eeprom_job.EepromJob`).
EXPECTED_SECONDS = 7.0
#: Renewed every block, so a read that hangs cannot keep polling paused for longer.
TURN_TTL_SECONDS = 15.0

SERVICE = 0xA0
READ_WORD, READ_BYTE, READ_BLOCK = 0x82, 0x92, 0x93
#: Sub-function: (bytes that say where, places it can name, bytes it answers).
_READS = MappingProxyType(
    {READ_WORD: (1, 0x100, 2), READ_BYTE: (2, 0x1000, 1), READ_BLOCK: (2, 0x1000, BLOCK_BYTES)}
)

VEHICLE_INFORMATION = 0x09
#: The ECM has not finished: the same request sent again gets the answer.
_NOT_FINISHED = frozenset({0x21, 0x23})
#: The diagnostic session lapsed: enter it again.
_SESSION_LOST = frozenset({0x11, 0x7F, 0x80})
#: Requests in a row that may go unanswered. An ECM that is off answers none.
_SILENT_TRIES = 3


class EepromReadError(Exception):
    """The read stopped, with the reason in words. Nothing was kept."""


@dataclass(frozen=True)
class EepromRead:
    """One request that reads. ``at`` is a record for a word, else a byte address."""

    function: int
    at: int

    def __post_init__(self) -> None:
        if self.function not in _READS:
            raise ValueError(
                f"0x{self.function:02X} does not read the EEPROM; only 0x82, 0x92 and 0x93 do, "
                "and CANary sends nothing else to service 0xA0"
            )
        _, places, _ = _READS[self.function]
        if not 0 <= self.at < places:
            raise ValueError(f"0x{self.at:X} is not on the chip")

    @property
    def body(self) -> bytes:
        """What follows the service byte."""
        width, _, _ = _READS[self.function]
        return bytes([self.function]) + self.at.to_bytes(width, "big")

    @property
    def answer_size(self) -> int:
        return _READS[self.function][2]


class EepromLink:
    """The ECM, held for one conversation. ``problem`` says why it must end now, or
    ``None``; it is asked before every request."""

    def __init__(
        self,
        client: CanObdClient,
        recipe: EepromRecipe,
        *,
        turn: tx_gate.Turn,
        problem: Callable[[], str | None] = lambda: None,
        wait: Callable[[float], object] = time.sleep,
    ) -> None:
        self._client = client
        self._recipe = recipe
        self._turn = turn
        self._problem = problem
        self._wait = wait

    def enter(self) -> None:
        for sub in self._recipe.session.enter:
            self._client.enter_diagnostic_session(sub)  # a lost one shows at the next read

    def leave(self) -> bool:
        """Back to the normal session. Whether the ECM said so."""
        acknowledged = [
            self._client.enter_diagnostic_session(sub) for sub in self._recipe.session.exit
        ]
        if not all(acknowledged):
            log.warning("the ECM did not acknowledge its normal session after the EEPROM read")
        return all(acknowledged)

    def _go_on(self) -> None:
        if (problem := self._problem()) is not None:
            raise EepromReadError(problem)

    def read(self, request: EepromRead) -> bytes:
        what = f"EEPROM read 0x{request.function:02X} at 0x{request.at:03X}"
        silent, last = 0, ""
        for _ in range(self._recipe.pacing.tries):
            self._go_on()
            reply, code = self._client.query_body_or_nrc(service=SERVICE, body=request.body)
            if reply is not None:
                answer = bytes(reply.payload)
                if answer[:1] == request.body[:1] and len(answer) == 1 + request.answer_size:
                    return answer[1:]
                last = f"an answer of {len(answer)} bytes that is not one to this request"
            elif code is None:
                silent, last = silent + 1, "no answer"
                if silent == _SILENT_TRIES:
                    self._go_on()  # passive mode or another holder also looks like silence
                    raise EepromReadError(f"{what}: the ECM stopped answering (key off?)")
                continue
            elif code in _SESSION_LOST:
                last = f"refused with 0x{code:02X} ({nrc_name(code)})"
                self.enter()
            elif code in _NOT_FINISHED:
                last = "never finished"
            else:
                raise EepromReadError(f"{what}: refused with 0x{code:02X} ({nrc_name(code)})")
            silent = 0
            self._wait(self._recipe.pacing.retry_delay_seconds)
        raise EepromReadError(f"{what}: gave up after {self._recipe.pacing.tries} tries: {last}")

    def read_chip(self, progress: Callable[[int], None] = lambda _bytes: None) -> bytes:
        """The whole chip, once."""
        data = b""
        while len(data) < self._recipe.read.size:
            try:
                self._turn.renew()
            except tx_gate.TurnLapsedError as exc:
                raise EepromReadError(str(exc)) from exc
            data += self.read(EepromRead(READ_BLOCK, len(data)))
            progress(len(data))
        return data

    def vehicle_information(self, info_type: int) -> tuple[bytes | None, str]:
        """A Mode 09 answer, or ``None`` and why. Only after :meth:`leave`."""
        code = None
        for _ in range(2):
            reply, code = self._client.query_or_nrc(
                service=VEHICLE_INFORMATION, identifier=info_type, request_id=DEFAULT_REQUEST_ID
            )
            if reply is not None:
                return bytes(reply.payload), ""
        why = "did not answer" if code is None else f"refused ({nrc_name(code)})"
        return None, f"the ECM {why} Mode 09 PID {info_type:02X}"


class ForeignRequests:
    """Hears another tester on CAN: this bus never hears its own requests."""

    def __init__(self, request_ids: frozenset[int]) -> None:
        self.request_ids = request_ids
        self.heard: int | None = None

    def __call__(self, message: can.Message) -> None:
        if self.heard is None and message.arbitration_id in self.request_ids:
            self.heard = int(message.arbitration_id)

    def listen(self, bus: can.BusABC, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while self.heard is None and (left := deadline - time.monotonic()) > 0:
            message = bus.recv(timeout=min(0.05, left))
            if message is not None:
                self(message)


@contextmanager
def eeprom_session(
    recipe: EepromRecipe,
    *,
    open_bus: Callable[[], can.BusABC],
    problem: Callable[[int | None], str | None],
    listen_seconds: float,
    wait: Callable[[float], object] = time.sleep,
) -> Iterator[EepromLink]:
    """The ECM held and its diagnostic session entered, for the length of the body.

    ``problem`` gets the id another tester was heard on, if one was. However the body ends,
    the ECM is sent back to its normal session, the bus is closed and the claim released.
    """
    foreign = ForeignRequests(frozenset({recipe.request_id, DEFAULT_REQUEST_ID}))
    bus: can.BusABC | None = None
    link: EepromLink | None = None
    try:
        turn = tx_gate.take_turn(
            HOLDER,
            why="reading the ECM's EEPROM",
            expected_seconds=EXPECTED_SECONDS,
            ttl_seconds=TURN_TTL_SECONDS,
        )
    except tx_gate.EcmBusyError as exc:
        raise EepromReadError(str(exc)) from exc
    private_traffic.hold(HOLDER, {recipe.request_id, recipe.response_id})
    try:
        try:
            bus = open_bus()
        except (OSError, can.CanError) as exc:
            raise EepromReadError(f"could not open the CAN bus: {exc}") from exc
        _filter(bus, {recipe.response_id, *foreign.request_ids})
        client = CanObdClient(
            bus,
            request_id=recipe.request_id,
            response_id_min=recipe.response_id,
            response_id_max=recipe.response_id,
            timeout_seconds=recipe.pacing.request_timeout_seconds,
            on_frame=foreign,
            parse_error_owner="eeprom-read",
            turn=turn,
        )
        foreign.listen(bus, listen_seconds)
        waiting = EepromLink(
            client, recipe, turn=turn, problem=lambda: problem(foreign.heard), wait=wait
        )
        waiting._go_on()
        link = waiting
        link.enter()
        yield link
    finally:
        try:
            if link is not None:
                link.leave()
            if bus is not None:
                bus.shutdown()
        except Exception:  # noqa: BLE001 - the release below must still run
            log.exception("ending the EEPROM read failed")
        private_traffic.release(HOLDER)
        turn.release()


def _filter(bus: can.BusABC, ids: set[int]) -> None:
    try:
        bus.set_filters([{"can_id": i, "can_mask": 0x7FF, "extended": False} for i in sorted(ids)])
    except (NotImplementedError, can.CanError, OSError):
        log.debug("CAN filters unavailable on this interface; filtering in software")


__all__ = [
    "HOLDER",
    "READ_BLOCK",
    "READ_BYTE",
    "READ_WORD",
    "SERVICE",
    "EepromLink",
    "EepromRead",
    "EepromReadError",
    "eeprom_session",
]
