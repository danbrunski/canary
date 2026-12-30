"""Change the RAM tables of an ECM running CANary's own ROM, over CAN (W12.C).

The receiver in the ECM (``firmware/ecm-ram-tables``) does half of the work: a change is
staged in a second copy, and one request makes the whole copy live, or nothing. So there
is no half-changed table to undo here. :func:`change_tables` stages, compares the ECM's
sum of the staged copy with its own, asks for it to be used, and reads the RAM back.

The checks are the ones W11 has (:mod:`src.control.ram_table_writer`): only a
:class:`~src.analysis.ram_tables.TableChangePlan` can be sent, the ECM must hold the
receiver the plan was made for and still run the table it started from, and the vehicle
must be parked before every request. The ECM refuses a moving vehicle and a cell past its
limits by itself as well.

:func:`receiver_session` holds the ECM for one conversation, about a second. The service
needs a diagnostic session in which the ECM answers no Mode 01 polling, so it always hands
back the default one: on the bench, polling was silent for 34 s when nothing did.
"""

from __future__ import annotations

import logging
import struct
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import can

from src.analysis.ecm_receiver import (
    CONFIG_SIZE,
    MAGIC,
    ReceiverSpec,
    same_layout,
    table_sum,
)
from src.analysis.ram_tables import RamTableRefusalError, TableChangePlan, TableLayout
from src.collection import private_traffic, tx_gate
from src.collection.can_obd_client import CanObdClient
from src.control.audit import ControlAuditLogger
from src.control.nonvolatile_write import NonvolatileWriteSignals
from src.control.ram_table_writer import (
    Outcome,
    TableChangeOutcome,
    TableLinkError,
    record_change,
    require_parked,
)
from src.control.rom_backup_recipe import BackupRecipe

logger = logging.getLogger(__name__)

HOLDER: tx_gate.EcmSessionHolder = "ram_tables"
#: A conversation takes about a second. One request that is never answered ends it, after
#: a few seconds, so this only matters if the thread dies.
CLAIM_TTL_SECONDS = 30.0
MEMORY_READ_SERVICE = 0x23
_TRIES = 3

STATUS, BEGIN, STAGE, USE = 0x01, 0x02, 0x03, 0x04
_STATUS = struct.Struct(">BIHBBHHII")
_NO_CELL = 0xFFFF

SERVICE_NOT_SUPPORTED = 0x11
OUT_OF_RANGE = 0x31
#: The refusal of a change CANary allows and the ROM in the ECM, built with narrower limits,
#: does not. Raised while staging, so the running tables were not touched.
PAST_ECM_LIMITS = "past_ecm_limits"
#: The diagnostic session lapsed: enter it again.
_SESSION_LOST = frozenset({0x7F, 0x80})
_REFUSALS = {
    0x12: "it does not know this request",
    0x13: "the request had the wrong length",
    0x22: "it does not consider the vehicle parked",
    0x24: "nothing is staged",
    OUT_OF_RANGE: "a cell is outside its tables or past the limits in its ROM",
    0x72: "the staged tables do not match the sum",
}


class ReceiverRefusedError(TableLinkError):
    """The ECM's receiver said no. Nothing changed."""

    def __init__(self, code: int, what: str) -> None:
        super().__init__(code, what)
        self.code = code
        self.what = what

    def __str__(self) -> str:
        why = _REFUSALS.get(self.code, f"code 0x{self.code:02X}")
        return f"the ECM refused {self.what}: {why}"


@dataclass(frozen=True)
class ReceiverStatus:
    version: int
    staging: bool
    parked: bool
    #: Accepted since the ECM last filled the tables from flash.
    changes: int
    refused_offset: int | None
    live_sum: int
    staged_sum: int


class ReceiverLink:
    """The receiver's requests, on a client whose session steps are ``recipe``'s."""

    def __init__(
        self,
        client: CanObdClient,
        *,
        spec: ReceiverSpec,
        layout: TableLayout,
        config: bytes,
        recipe: BackupRecipe,
    ) -> None:
        self._client = client
        self._spec = spec
        self._layout = layout
        self._config = config
        self._recipe = recipe

    # -- requests -----------------------------------------------------------

    def enter(self) -> bool:
        return all(
            self._client.enter_diagnostic_session(s) for s in self._recipe.session.enter_once
        )

    def leave(self) -> None:
        for sub in self._recipe.session.exit:
            if not self._client.enter_diagnostic_session(sub):
                logger.warning("the ECM did not acknowledge session 0x%02X on the way out", sub)

    def _ask(self, service: int, body: bytes, what: str, *, tries: int = _TRIES) -> bytes:
        for attempt in range(tries):
            if attempt:
                self.enter()
            before = self._recipe.session.before_each_read
            if not all(self._client.enter_diagnostic_session(sub) for sub in before):
                continue
            reply, code = self._client.query_body_or_nrc(service=service, body=body)
            if reply is not None:
                return bytes(reply.payload)
            if code is not None and code not in _SESSION_LOST:
                raise ReceiverRefusedError(code, what)
        raise TableLinkError(f"no answer to {what}: {self._why_silent()}")

    @staticmethod
    def _why_silent() -> str:
        if tx_gate.passive_armed():
            return "passive mode was switched on, so nothing was sent"
        if (owner := tx_gate.ecm_session_owner()) != HOLDER:
            return f"the ECM's session went to {owner}, so nothing was sent"
        return "the ECM is silent"

    def _receiver(self, function: int, body: bytes, what: str, *, tries: int = _TRIES) -> bytes:
        reply = self._ask(self._spec.service.sid, bytes([function]) + body, what, tries=tries)
        if reply[:1] != bytes([function]):
            raise TableLinkError(f"{what} was answered {reply.hex(' ') or 'nothing'}")
        return reply[1:]

    def _sum(self, function: int, body: bytes, what: str, *, tries: int = _TRIES) -> int:
        reply = self._receiver(function, body, what, tries=tries)
        if len(reply) != 4:
            raise TableLinkError(f"{what} was answered with {len(reply)} bytes, not a sum")
        return int.from_bytes(reply, "big")

    def read(self, address: int, size: int) -> bytes:
        out = b""
        while len(out) < size:
            at, count = address + len(out), min(self._recipe.read.block_size, size - len(out))
            body = at.to_bytes(4, "big") + count.to_bytes(2, "big")
            block = self._ask(MEMORY_READ_SERVICE, body, f"a read at 0x{at:08X}")
            if len(block) != count:
                raise TableLinkError(f"{len(block)} bytes back for a {count}-byte read")
            out += block
        return out

    # -- what it holds ------------------------------------------------------

    def status(self) -> ReceiverStatus:
        reply = bytes([STATUS]) + self._receiver(STATUS, b"", "a status request")
        if len(reply) != _STATUS.size:
            raise TableLinkError(f"the status is {len(reply)} bytes, not {_STATUS.size}")
        _, magic, version, staging, parked, changes, refused, live, staged = _STATUS.unpack(reply)
        if magic != MAGIC:
            raise TableLinkError(f"the status starts 0x{magic:08X}; this is not our receiver")
        return ReceiverStatus(
            version=version,
            staging=bool(staging),
            parked=bool(parked),
            changes=changes,
            refused_offset=None if refused == _NO_CELL else refused,
            live_sum=live,
            staged_sum=staged,
        )

    def require_receiver(self) -> None:
        """Refuse an ECM whose receiver is not the one ``layout`` describes.

        The version alone would not show a table that moved, so the ROM's own list of
        tables is read too.
        """
        try:
            version = self.status().version
        except ReceiverRefusedError as exc:
            if exc.code != SERVICE_NOT_SUPPORTED:
                raise
            raise RamTableRefusalError(
                "no_receiver", "the ECM's program has no RAM-table receiver"
            ) from exc
        if version != self._spec.version or not same_layout(
            self.read(self._spec.config, CONFIG_SIZE), self._config
        ):
            raise RamTableRefusalError(
                "other_receiver",
                f"the ECM's receiver (version {version}) keeps its tables differently from the one "
                "this install describes; update CANary, or flash the ROM built with it",
            )

    def read_live(self) -> bytes:
        return self.read(self._layout.address, self._layout.size)

    def read_flashed(self) -> bytes:
        return self._layout.window(self.read)

    # -- a change -----------------------------------------------------------

    def begin(self) -> int:
        """Stage a copy of the running tables. Returns its sum."""
        return self._sum(BEGIN, b"", "the start of a change")

    def stage(self, address: int, data: bytes) -> None:
        offset = (address - self._layout.address).to_bytes(2, "big")
        try:
            echo = self._receiver(STAGE, offset + data, "a staged cell")
        except ReceiverRefusedError as exc:
            if exc.code == OUT_OF_RANGE:
                raise RamTableRefusalError(
                    PAST_ECM_LIMITS,
                    f"the ROM in the ECM has limits of its own, and {self._refused_cell()} is past "
                    "them. Nothing was changed. Make the change smaller, or flash the ROM built "
                    "with this CANary",
                ) from exc
            raise
        if echo != offset:
            raise TableLinkError(f"cells at +0x{offset.hex()} were answered {echo.hex(' ')}")

    def _refused_cell(self) -> str:
        try:
            at = self.status().refused_offset
        except TableLinkError:  # a lost reply must not hide the refusal itself
            at = None
        if at is None:
            return "a cell"
        placed = self._layout.owner(at)
        width = placed.table.size // (placed.table.rows * placed.table.cols)
        row, col = divmod((at - placed.offset) // width, placed.table.cols)
        return f"{placed.table.id} row {row}, column {col}"

    def use(self, total: int) -> None:
        """Make the staged tables the running ones. Asked once: the caller saw the vehicle
        parked for this request, not for one a timeout later. Reading the RAM afterwards
        says whether it landed."""
        if self._sum(USE, total.to_bytes(4, "big"), "the change", tries=1) != total:
            raise TableLinkError("the ECM confirmed another sum")


def change_tables(
    plan: TableChangePlan,
    link: ReceiverLink,
    *,
    read_signals: Callable[[], NonvolatileWriteSignals],
    audit: ControlAuditLogger,
    monotonic: Callable[[], float] = time.monotonic,
) -> TableChangeOutcome:
    """Send ``plan`` and return what the ECM was read to hold afterwards.

    Raises when it stopped before asking for the change: the running tables were not
    touched. After that it never raises.
    """
    started = monotonic()
    summary = plan.summary()
    try:
        require_parked(read_signals)
        link.require_receiver()
        if link.read_live() != plan.live or link.begin() != table_sum(plan.live):
            raise RamTableRefusalError(
                "table_moved",
                f"the ECM no longer runs {plan.live_id}, the table this change was planned from; "
                "read it again and plan again",
            )
        for write in plan.writes:
            require_parked(read_signals)
            link.stage(write.address, write.after)
        if link.status().staged_sum != table_sum(plan.target):
            raise TableLinkError("the ECM staged something other than what was sent")
        require_parked(read_signals)
    except Exception as exc:
        record_change(audit, "refused", {**summary, "reason": str(exc)})
        raise

    refusal: str | None = None
    try:
        link.use(table_sum(plan.target))
    except Exception as exc:  # noqa: BLE001 - it may still have landed; the read-back says
        refusal = str(exc) or type(exc).__name__
    held = _read_back(link)
    outcome: Outcome
    if held == plan.target:
        outcome, table = "applied", plan.target_id
        detail = f"{len(plan.cells)} cells changed and every live table read back"
    elif held == plan.live:
        outcome, table = "restored", plan.live_id
        detail = f"the change was not made ({refusal}); the ECM still runs the table it had"
    else:
        outcome, table = "unknown", None
        detail = (
            f"the ECM could not be confirmed to run either table ({refusal or 'the read-back'}). "
            "Do not drive: turn the key off, wait for the ECM to shut down, and restart. The "
            "restart loads the flashed table"
        )
        logger.error("RAM table change left the ECM's tables unknown: %s", refusal)
    result = TableChangeOutcome(outcome, table, detail, len(plan.writes) + 1, monotonic() - started)
    record_change(audit, outcome, {**summary, **result.to_dict()})
    return result


def _read_back(link: ReceiverLink) -> bytes | None:
    try:
        return link.read_live()
    except Exception:  # noqa: BLE001 - reported as unknown
        logger.warning("reading the ECM's live tables back failed", exc_info=True)
        return None


@contextmanager
def receiver_session(
    *,
    open_bus: Callable[[], can.BusABC],
    spec: ReceiverSpec,
    layout: TableLayout,
    config: bytes,
    recipe: BackupRecipe,
) -> Iterator[ReceiverLink]:
    """One conversation with the ECM held, and the default session handed back after it."""
    _require_free_ecm()
    if (owner := tx_gate.claim_ecm_session(HOLDER, ttl_seconds=CLAIM_TTL_SECONDS)) != (
        "can_diagnostics"
    ):
        tx_gate.release_ecm_session(HOLDER)
        raise _ecm_in_use(owner)
    private_traffic.hold(HOLDER, {recipe.request_id, recipe.response_id})
    bus: can.BusABC | None = None
    link: ReceiverLink | None = None
    try:
        try:
            bus = open_bus()
        except (OSError, can.CanError) as exc:
            raise RamTableRefusalError(
                "line_unavailable", f"could not open the CAN bus: {exc}"
            ) from exc
        _listen_only_to(bus, recipe.response_id)
        client = CanObdClient(
            bus,
            request_id=recipe.request_id,
            response_id_min=recipe.response_id,
            response_id_max=recipe.response_id,
            timeout_seconds=recipe.pacing.request_timeout_seconds,
            parse_error_owner="ram-tables",
            tx_holder=HOLDER,
        )
        link = ReceiverLink(client, spec=spec, layout=layout, config=config, recipe=recipe)
        link.enter()  # a lost reply is retried with the first request
        yield link
    finally:
        try:
            if link is not None:
                link.leave()
            if bus is not None:
                bus.shutdown()
        except Exception:  # noqa: BLE001 - the release below must still run
            logger.exception("ending the RAM table conversation failed")
        private_traffic.release(HOLDER)
        tx_gate.release_ecm_session(HOLDER)


def _require_free_ecm() -> None:
    if tx_gate.passive_armed():
        raise RamTableRefusalError(
            "line_unavailable", "passive mode is on, so CANary sends nothing; switch it off first"
        )
    if (owner := tx_gate.ecm_session_owner()) != "can_diagnostics":
        raise _ecm_in_use(owner)


def _ecm_in_use(owner: str) -> RamTableRefusalError:
    return RamTableRefusalError("line_unavailable", f"the ECM is in use by {owner}")


def _listen_only_to(bus: can.BusABC, response_id: int) -> None:
    try:
        bus.set_filters([{"can_id": response_id, "can_mask": 0x7FF, "extended": False}])
    except (NotImplementedError, can.CanError, OSError):
        logger.debug("CAN filters unavailable on this interface; filtering in software")


__all__ = [
    "HOLDER",
    "PAST_ECM_LIMITS",
    "ReceiverLink",
    "ReceiverRefusedError",
    "ReceiverStatus",
    "change_tables",
    "receiver_session",
]
