"""Read, preview and change the ECM's RAM tables from the daemon (W11.C).

The loop this serves: send a ROM image's tables to RAM, drive, park, analyze,
send the next image, and flash the one that wins. A change is always *an image
from the ROM library*, never cells typed in here, so the winner is already the
file to flash and what was driven is what gets written.

* :meth:`RamTableJob.read` asks the ECM what it runs and what it would load at a
  restart. Both come from the ECM, so nothing depends on the flash history being
  up to date. Needed before anything else, and again whenever the ECM restarts.
* :meth:`RamTableJob.preview` plans a change against that read. It sends nothing.
* :meth:`RamTableJob.apply` sends a change whose target the operator has seen.

How to talk to the ECM depends on the program in it (:class:`VehicleTables`). CANary's own
ROM is changed over CAN (:mod:`src.control.ram_table_receiver`): polling pauses for about a
second. UpRev's patch is changed over the K-line, whose port belongs to the collector, so
that conversation runs there (:func:`run_on_ecm`), for about 15 seconds.

Every result is appended to the vehicle's ledger and to the live session's
``ram_tables.jsonl`` with the whole table, so a session pulled to a laptop says which
tables it ran.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from src.analysis.ram_tables import (
    CellChange,
    RamTableRefusalError,
    RamTables,
    TableChangePlan,
    TableLayout,
    changes_from_flashed,
    flashed_table,
    plan_table_change,
    table_from_image,
    table_id,
)
from src.analysis.rom_image import read_calibration_id, sha256_hex
from src.collection import tx_gate
from src.collection.kline.actions import (
    KLINE_ACTIONS,
    KlineAction,
    KlineActionBusyError,
    KlineActions,
    KlineActionUnavailableError,
)
from src.collection.kline.transport import KlineTransport
from src.control.audit import ControlAuditLogger
from src.control.nonvolatile_write import NonvolatileWriteSignals
from src.control.ram_table_receiver import PAST_ECM_LIMITS, ReceiverLink, change_tables
from src.control.ram_table_writer import (
    MAX_SPEED_AGE_SECONDS,
    KlineTableLink,
    TableChangeOutcome,
    TableLink,
    apply_table_change,
    parked_refusal,
)
from src.jsonl_store import TailIndex, append_jsonl_line

logger = logging.getLogger(__name__)

#: The ledger's name, in the vehicle's flash-job directory and in each session.
RAM_TABLES_LEDGER = "ram_tables.jsonl"
#: The collector looks for work every 0.5 s; past this it is not going to.
PICKUP_TIMEOUT_S = 10.0
#: How long a change waits for polling to come back after CANary's last conversation.
SPEED_WAIT_S = 3.0
#: How long a change may stand in line for the ECM: enough to outlast one question to a module
#: that does not answer (1 s). Longer waits come first, with polling running, because a road
#: speed that is only polled ages while a change is in line. Whatever this is, the speed is
#: checked again before every request, so an old one refuses the change.
CHANGE_TURN_WAIT_S = 1.2
#: A change, its read-backs and both tries at undoing it, with room to spare.
FINISH_TIMEOUT_S = 180.0

Operation = Literal["read", "apply", "reload"]
#: Whose decision an entry in the record is. CANary only ever repeats the operator's.
Actor = Literal["operator", "canary"]


def run_on_ecm[T](
    spec: RamTables,
    ecm_address: int,
    work: Callable[[TableLink], T],
    *,
    actions: KlineActions = KLINE_ACTIONS,
    pickup_timeout: float = PICKUP_TIMEOUT_S,
    make_link: Callable[[KlineTransport, RamTables], TableLink] = KlineTableLink,
) -> T:
    """``work`` over the K-line, in a session the collector opens and closes.

    Raises what ``work`` raised, or a refusal when it never ran.
    """
    done: list[T] = []
    failed: list[Exception] = []

    def run(transport: KlineTransport) -> str:
        try:
            done.append(work(make_link(transport, spec)))
        except Exception as exc:
            failed.append(exc)
            raise
        return "finished"

    action = KlineAction(kind="ram_tables", module="ECM", address=ecm_address, run=run)
    try:
        future = actions.submit(action)
    except (KlineActionBusyError, KlineActionUnavailableError) as exc:
        raise RamTableRefusalError("line_unavailable", str(exc)) from exc
    try:
        result = future.result(timeout=pickup_timeout)
    except FutureTimeoutError as exc:
        if actions.cancel(action):
            raise RamTableRefusalError(
                "line_unavailable", "the K-line collector did not take the request; nothing sent"
            ) from exc
        result = future.result(timeout=FINISH_TIMEOUT_S)
    if done:
        return done[0]
    if failed:
        raise failed[0]
    raise RamTableRefusalError("line_unavailable", result.detail)


@dataclass(frozen=True)
class EcmRead:
    """What one conversation read out of the ECM."""

    live: bytes
    #: What a restart would load, and whether a restart will.
    flashed: bytes
    restart_reloads: bool
    #: The rest of the flash the lean limit depends on (``TableLayout.read_lean_inputs``).
    lean_inputs: Mapping[str, bytes]


class EcmTables(Protocol):
    """One conversation with the ECM, however it is reached."""

    def read(self) -> EcmRead: ...

    def change(
        self,
        plan: TableChangePlan,
        *,
        read_signals: Callable[[], NonvolatileWriteSignals],
        audit: ControlAuditLogger,
    ) -> TableChangeOutcome: ...


class Converse(Protocol):
    """Runs a conversation and returns what it returned, or raises a refusal when the ECM
    could not be reached, or not within ``wait_seconds`` where CANary takes turns on it."""

    def __call__(
        self, work: Callable[[EcmTables], Any], *, wait_seconds: float = tx_gate.TURN_WAIT_SECONDS
    ) -> Any: ...


@dataclass(frozen=True)
class VehicleTables:
    """What this vehicle's files say about the ECM on the bus, and how to reach it."""

    layout: TableLayout
    converse: Converse
    #: Whether CANary may ask the ECM on its own after a restart. Over CAN that takes half a
    #: second; over the K-line it stops polling for about 15.
    unasked: bool


@dataclass(frozen=True)
class _PatchedEcm:
    """UpRev's patch, over the K-line."""

    link: TableLink
    spec: RamTables
    layout: TableLayout

    def read(self) -> EcmRead:
        (slot,) = self.layout.copied
        self.link.require_identity()
        return EcmRead(
            live=self.link.read_table(),
            flashed=self.link.read_window(slot.address),
            restart_reloads=self.link.read_marker() != self.spec.restart_marker.loaded_value,
            lean_inputs=self.layout.read_lean_inputs(self.link.read),
        )

    def change(
        self,
        plan: TableChangePlan,
        *,
        read_signals: Callable[[], NonvolatileWriteSignals],
        audit: ControlAuditLogger,
    ) -> TableChangeOutcome:
        return apply_table_change(plan, self.link, read_signals=read_signals, audit=audit)


@dataclass(frozen=True)
class _CanaryEcm:
    """CANary's own ROM, over CAN."""

    link: ReceiverLink
    layout: TableLayout

    def read(self) -> EcmRead:
        self.link.require_receiver()
        return EcmRead(
            live=self.link.read_live(),
            flashed=self.link.read_flashed(),
            restart_reloads=True,  # its start-up always fills the tables from flash
            lean_inputs=self.layout.read_lean_inputs(self.link.read),
        )

    def change(
        self,
        plan: TableChangePlan,
        *,
        read_signals: Callable[[], NonvolatileWriteSignals],
        audit: ControlAuditLogger,
    ) -> TableChangeOutcome:
        return change_tables(plan, self.link, read_signals=read_signals, audit=audit)


def over_kline(
    spec: RamTables,
    layout: TableLayout,
    ecm_address: int,
    on_ecm: Callable[..., Any] = run_on_ecm,
) -> VehicleTables:
    def converse(
        work: Callable[[EcmTables], Any], *, wait_seconds: float = tx_gate.TURN_WAIT_SECONDS
    ) -> Any:
        return on_ecm(spec, ecm_address, lambda link: work(_PatchedEcm(link, spec, layout)))

    return VehicleTables(layout, converse, unasked=False)


def over_can(
    layout: TableLayout, session: Callable[[float], AbstractContextManager[ReceiverLink]]
) -> VehicleTables:
    """``session`` is given how long it may wait for its turn."""

    def converse(
        work: Callable[[EcmTables], Any], *, wait_seconds: float = tx_gate.TURN_WAIT_SECONDS
    ) -> Any:
        with session(wait_seconds) as link:
            return work(_CanaryEcm(link, layout))

    return VehicleTables(layout, converse, unasked=True)


@dataclass(frozen=True)
class SeenTables:
    """The ECM's own answer to what it runs, and what a restart would load."""

    flashed: bytes
    live: bytes
    #: Whether a restart reloads the flashed table (UpRev's marker is cleared).
    restart_reloads: bool
    lean_inputs: Mapping[str, bytes]
    read_at: str


#: What every row of the record has (:meth:`RamTableJob._note`).
_ROW_KEYS = frozenset({"at", "event", "table_id", "flashed_table_id", "image_sha256", "table_hex"})


@dataclass(frozen=True)
class ApprovedTables:
    """The change the operator last sent, and the flashed table it was approved on."""

    table: bytes
    flashed_id: str
    image_sha256: str
    approved_at: str

    @property
    def table_id(self) -> str:
        return table_id(self.table)


def _ledger_rows(ledger: Path) -> Iterator[dict[str, Any]]:
    """The vehicle's rows, oldest first. A power cut can damage a line, and the daemon has to
    start anyway: whatever that line said, nothing before it is certain after it. So it
    counts as a change of the operator's that broke off."""
    broken = {"event": "unreadable", "by": "operator", "table_id": None, "flashed_table_id": None}
    for line in TailIndex().read_new(ledger).lines:
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        whole = isinstance(row, dict) and _ROW_KEYS <= row.keys()
        if not whole:
            logger.warning("a damaged line in %s: what the ECM ran then is not known", ledger)
        yield row if whole else broken


def approved_tables(ledger: Path) -> ApprovedTables | None:
    """What the operator last sent and the ECM took. ``None`` when that was going back to
    the flashed table, when a later change of theirs did not land, or when they said stop."""
    found: ApprovedTables | None = None
    for row in _ledger_rows(ledger):
        if row.get("by", "operator") != "operator" or row["event"] in ("read", "running"):
            continue
        found = None
        if row["event"] == "applied" and row["image_sha256"] is not None:
            found = ApprovedTables(
                table=bytes.fromhex(row["table_hex"]),
                flashed_id=row["flashed_table_id"],
                image_sha256=row["image_sha256"],
                approved_at=row["at"],
            )
    return found


def _last_said(ledger: Path) -> dict[str, Any] | None:
    """The vehicle's newest row that says what the ECM ran; ``None`` when there is none."""
    said: dict[str, Any] | None = None
    for row in _ledger_rows(ledger):
        if row["event"] != "forgotten":
            said = row
    return said


class RamTableJob:
    """One conversation with the ECM at a time, on a thread of its own."""

    def __init__(
        self,
        *,
        vehicle: Callable[[], VehicleTables],
        image_for: Callable[[str], bytes],
        flashed_images: Callable[[], Iterable[tuple[str, bytes]]],
        signals: Callable[[], NonvolatileWriteSignals],
        audit: ControlAuditLogger,
        ledger: Path,
        session_dir: Callable[[], Path | None],
        publish: Callable[[str, str, dict[str, Any]], None],
    ) -> None:
        self._vehicle = vehicle
        self._image_for = image_for
        self._flashed_images = flashed_images
        self._signals = signals
        self._audit = audit
        self._ledger = ledger
        self._session_dir = session_dir
        self._publish = publish
        self._lock = threading.Lock()
        self._running: Operation | None = None
        self._thread: threading.Thread | None = None
        self._seen: SeenTables | None = None
        #: The library image the ECM's flashed table is from, once one is found: asked for
        #: again after each read, and until then, since the ROM may be read meanwhile.
        self._flashed_image: str | None = None
        self._last: dict[str, Any] | None = None
        #: The ECM answered, with a receiver this CANary does not describe.
        self._other_receiver = False
        self._approved = approved_tables(ledger)
        #: The ledger's last word on what the ECM runs, for when nothing has been read.
        self._said = _last_said(ledger)
        self._noted_in: Path | None = None

    # -- what is known -------------------------------------------------------

    def state(self) -> dict[str, Any]:
        """What is running, what the ECM was last read to hold, and the last result."""
        with self._lock:
            running, seen, last = self._running, self._seen, self._last
        return {
            "running": running,
            "tables": None if seen is None else self._describe(seen),
            "last": last,
            "other_receiver": self._other_receiver,
        }

    @property
    def seen(self) -> SeenTables | None:
        """What the ECM was last read to hold; ``None`` when that no longer stands."""
        with self._lock:
            return self._seen

    @property
    def approved(self) -> ApprovedTables | None:
        with self._lock:
            return self._approved

    def _describe(self, seen: SeenTables) -> dict[str, Any]:
        described: dict[str, Any] = {
            "read_at": seen.read_at,
            "live_id": table_id(seen.live),
            "flashed_id": table_id(seen.flashed),
            "runs_flashed_table": seen.live == seen.flashed,
            "restart_reloads_flashed": seen.restart_reloads,
            "image_sha256": self._image_sent_as(table_id(seen.live)),
            "flashed_image_sha256": None,
            "changes": [],
            "not_understood": None,
        }
        try:
            layout = self._vehicle().layout
            described["changes"] = [
                asdict(cell)
                for cell in changes_from_flashed(
                    layout=layout, flashed=seen.flashed, live=seen.live
                )
            ]
            if self._flashed_image is None:
                image = self._confirmed_flashed_image(layout, seen, [])
                self._flashed_image = None if image is None else sha256_hex(image)
            described["flashed_image_sha256"] = self._flashed_image
        except (RamTableRefusalError, FileNotFoundError) as exc:
            described["not_understood"] = str(exc)
        return described

    def _image_sent_as(self, live_id: str) -> str | None:
        """The library image last sent as this table, across daemon restarts."""
        found: str | None = None
        for line in TailIndex().read_new(self._ledger).lines:
            row = json.loads(line)
            if row.get("event") == "applied" and row.get("table_id") == live_id:
                found = row.get("image_sha256")
        return found

    # -- reading -------------------------------------------------------------

    def start_read(self) -> dict[str, Any]:
        """Ask the ECM what it runs. Writes nothing; allowed in any state."""
        vehicle = self._vehicle()
        self._start("read", lambda: self._read(vehicle))
        return self.state()

    def _read(self, vehicle: VehicleTables) -> dict[str, Any]:
        live = self._read_tables(vehicle).live
        return {"outcome": "read", "detail": f"the ECM runs {table_id(live)}"}

    def _read_tables(
        self, vehicle: VehicleTables, *, by: Actor = "operator", since: str | None = None
    ) -> SeenTables:
        """``since`` is when the ECM stopped, if it did: what it runs now, it has run since."""
        try:
            held: EcmRead = vehicle.converse(lambda ecm: ecm.read())
        except RamTableRefusalError as exc:
            self._other_receiver = exc.reason == "other_receiver"
            raise
        self._other_receiver = False
        live, flashed = held.live, held.flashed
        seen = SeenTables(
            flashed=flashed,
            live=live,
            restart_reloads=held.restart_reloads,
            lean_inputs=held.lean_inputs,
            read_at=_now(),
        )
        with self._lock:
            self._seen = seen
            self._flashed_image = None
        self._note("read", live, flashed, self._image_sent_as(table_id(live)), by=by, at=since)
        approved = self.approved
        if approved is not None and approved.table == flashed:  # it was flashed: nothing to reload
            self._note("kept", live, flashed, approved.image_sha256)
        return seen

    # -- after the ECM stopped -------------------------------------------------

    def ecm_stopped(self, at: str) -> None:
        """What was read no longer stands: a restart loads the flashed table."""
        with self._lock:
            self._seen = None
        self._other_receiver = False  # it may have been flashed
        self._note("stopped", None, None, None, by="canary", at=at)

    def read_unasked(self, since: str | None) -> SeenTables:
        """Ask the ECM what it runs without having been told to. Writes nothing."""
        try:
            vehicle = self._vehicle()
            if not vehicle.unasked:
                raise RamTableRefusalError(
                    "not_unasked", "reading this ECM's tables stops polling for about 15 s"
                )
            with self._claim("read"):
                return self._read_tables(vehicle, by="canary", since=since)
        except Exception:
            self.note_session()  # it may be long before the next try succeeds, if one does
            raise

    def reload(self) -> dict[str, Any]:
        """Send the approved change again to an ECM that restarted, byte for byte.

        The plan, the limits, the parked check and the read-back are the ones the
        operator's own change went through. Refused unless the ECM runs the flashed table
        the change was approved on.
        """
        with self._lock:
            seen, approved = self._seen, self._approved
        if approved is None:
            raise RamTableRefusalError("nothing_approved", "no change is approved")
        if seen is None:
            raise RamTableRefusalError("not_read", "the ECM's tables have not been read")
        if table_id(seen.flashed) != approved.flashed_id:
            raise RamTableRefusalError(
                "flashed_table_changed",
                f"{approved.table_id} was approved on {approved.flashed_id}, and the ECM now has "
                f"{table_id(seen.flashed)} in flash",
            )
        if seen.live != seen.flashed:
            raise RamTableRefusalError(
                "not_restarted", f"the ECM runs {table_id(seen.live)}, not its flashed table"
            )
        vehicle = self._vehicle()
        plan = _plan_from(seen, vehicle.layout, approved.table)
        started = _now()
        with self._claim("reload"):
            result = self._apply(vehicle, plan, approved.image_sha256, [], by="canary")
        last = {"operation": "reload", "started_at": started, "finished_at": _now(), **result}
        with self._lock:
            self._last = last
        return last

    def stop_reloading(self) -> dict[str, Any]:
        """Forget the approved change. What the ECM runs now is left as it is."""
        if self.approved is not None:
            self._note("forgotten", None, None, None)
        return self.state()

    def note_session(self) -> None:
        """Start each session's record with the table the ECM was running when it began, or
        with not knowing it. Only a session with no doubt about the flashed table has no
        record. Sends nothing."""
        session = self._session_dir()
        if session is None or session == self._noted_in:
            return
        with self._lock:
            seen, said, running = self._seen, self._said, self._running
        if seen is not None:
            image = self._image_sent_as(table_id(seen.live))
            self._note("running", seen.live, seen.flashed, image, by="canary", ledger=False)
        elif running is not None or said is None:
            return  # about to be known, or never a change
        elif said["event"] == "stopped":  # what that means depends on the ROM: the reader's
            self._note("stopped", None, None, None, by="canary", at=said["at"], ledger=False)
        elif said["table_id"] is None:
            self._note("running", None, None, None, by="canary", ledger=False)
        elif said["table_id"] != said["flashed_table_id"]:
            # A change from before this daemon started. The ECM may have restarted since.
            self._note("running", None, None, None, by="canary")

    # -- changing ------------------------------------------------------------

    def preview(self, image_sha256: str | None) -> dict[str, Any]:
        """What sending ``image_sha256`` would change; ``None`` is the flashed table."""
        plan, warnings = self._plan(image_sha256)
        return {
            **plan.summary(),
            "image_sha256": image_sha256,
            "changes": _cells(plan.cells),
            "warnings": warnings,
        }

    def _plan(self, image_sha256: str | None) -> tuple[TableChangePlan, list[str]]:
        with self._lock:
            seen = self._seen
        if seen is None:
            raise RamTableRefusalError(
                "not_read",
                "the ECM's tables have not been read since CANary started or last failed",
            )
        layout = self._vehicle().layout
        warnings: list[str] = []
        target = seen.flashed
        if image_sha256 is not None:
            flashed_image = self._confirmed_flashed_image(layout, seen, warnings)
            target = table_from_image(
                layout=layout, image=self._image_for(image_sha256), flashed_image=flashed_image
            )
        return _plan_from(seen, layout, target), warnings

    def _confirmed_flashed_image(
        self, layout: TableLayout, seen: SeenTables, warnings: list[str]
    ) -> bytes | None:
        """The newest recorded flash that the ECM's own flashed table agrees with."""
        unchecked = (
            "Not checked: whether this image also changes something only a flash can carry "
            "(an injector constant, the torque cap). "
        )
        others: list[str] = []
        for name, image in self._flashed_images():
            if (
                read_calibration_id(image, layout.rom_map) in layout.calibration_ids
                and flashed_table(image, layout) == seen.flashed
            ):
                return image
            others.append(name)
        warnings.append(
            unchecked
            + (
                f"The last recorded flash is {others[0]}, but the ECM's flashed table is another."
                if others
                else "No recorded flash names an image in the ROM library."
            )
        )
        return None

    def start_apply(self, image_sha256: str | None, confirm_target_id: str) -> dict[str, Any]:
        """Send the change :meth:`preview` showed. ``confirm_target_id`` is its
        ``target_id``: what was looked at is what is sent."""
        plan, warnings = self._plan(image_sha256)
        if confirm_target_id != plan.target_id:
            raise RamTableRefusalError(
                "not_the_previewed_change",
                f"this would load {plan.target_id}, not the confirmed {confirm_target_id}; "
                "preview it again",
            )
        reason = parked_refusal(self._signals_after_polling())  # and before every request
        if reason is not None:
            raise RamTableRefusalError("not_parked", reason)
        vehicle = self._vehicle()
        self._start("apply", lambda: self._apply(vehicle, plan, image_sha256, warnings))
        return self.state()

    def _signals_after_polling(self) -> NonvolatileWriteSignals:
        """The signals, once the road speed is new enough to outlast a change.

        A turn on the ECM stops polling, CANary's own last conversation included, so during
        and right after one the speed is old or missing, which would refuse the change for
        nothing. Waiting in line would keep polling stopped, so this waits outside it.
        """
        tx_gate.wait_for_polling(tx_gate.TURN_WAIT_SECONDS)
        until = time.monotonic() + SPEED_WAIT_S
        while True:
            signals = self._signals()
            age = signals.vehicle_speed_freshness_seconds
            if age is not None and age <= MAX_SPEED_AGE_SECONDS / 2:
                return signals
            if time.monotonic() > until:
                held = tx_gate.wait_for_polling(0)
                if held is not None:
                    raise RamTableRefusalError("line_unavailable", held)
                return signals
            time.sleep(0.05)

    def _apply(
        self,
        vehicle: VehicleTables,
        plan: TableChangePlan,
        image_sha256: str | None,
        warnings: list[str],
        *,
        by: Actor = "operator",
    ) -> dict[str, Any]:
        with self._lock:
            before, self._seen = self._seen, None  # unknown until the read-back says otherwise
        assert before is not None  # _plan refused without one
        sending = False

        def send(ecm: EcmTables) -> TableChangeOutcome:
            nonlocal sending
            sending = True
            return ecm.change(plan, read_signals=self._signals, audit=self._audit)

        try:
            result = vehicle.converse(send, wait_seconds=CHANGE_TURN_WAIT_S)
        except RamTableRefusalError as exc:
            if not sending or exc.reason in ("not_parked", PAST_ECM_LIMITS):
                with self._lock:  # no running byte changed: what was read still stands
                    self._seen = before
            raise
        except Exception:
            if sending:  # what the ECM runs is not known, so neither is what was approved
                self._note("unknown", None, before.flashed, None, by=by)
            raise
        held = {"applied": plan.target, "restored": plan.live}.get(result.outcome)
        if held is not None:
            with self._lock:
                self._seen = replace(before, live=held, restart_reloads=True, read_at=_now())
        sent_as = image_sha256 if result.outcome == "applied" else None
        self._note(result.outcome, held, before.flashed, sent_as, by=by)
        return {**result.to_dict(), "image_sha256": image_sha256, "warnings": warnings}

    # -- plumbing ------------------------------------------------------------

    def _take(self, operation: Operation) -> None:
        with self._lock:
            if self._running is not None:
                raise RamTableRefusalError("busy", f"a RAM table {self._running} is running")
            self._running = operation

    @contextmanager
    def _claim(self, operation: Operation) -> Iterator[None]:
        self._take(operation)
        try:
            yield
        finally:
            with self._lock:
                self._running = None

    def _start(self, operation: Operation, work: Callable[[], dict[str, Any]]) -> None:
        self._take(operation)
        self._thread = threading.Thread(
            target=self._run, args=(operation, work), name=f"ram-tables-{operation}", daemon=True
        )
        self._thread.start()

    def _run(self, operation: Operation, work: Callable[[], dict[str, Any]]) -> None:
        started = _now()
        try:
            last = work()
        except RamTableRefusalError as exc:
            last = {"outcome": "refused", "reason": exc.reason, "detail": exc.detail}
        except Exception as exc:  # noqa: BLE001 - a thread's error is only ever seen here
            logger.exception("RAM table %s failed", operation)
            last = {"outcome": "failed", "detail": str(exc) or type(exc).__name__}
        last = {"operation": operation, "started_at": started, "finished_at": _now(), **last}
        with self._lock:
            self._last, self._running = last, None
        self._publish(f"ram_tables.{operation}", last["outcome"], last)

    def join(self, timeout: float | None = None) -> None:
        """Wait for the running operation (tests)."""
        if self._thread is not None:
            self._thread.join(timeout)

    def _note(
        self,
        event: str,
        live: bytes | None,
        flashed: bytes | None,
        image_sha256: str | None,
        *,
        by: Actor = "operator",
        at: str | None = None,
        ledger: bool = True,
    ) -> None:
        """Record that the ECM runs ``live`` from ``at`` on; ``None`` is not known. A row for
        the vehicle's ledger too is its last word from then on.

        In a session's record the newest row at or before a moment says what ran then.
        """
        noted_at = _now()
        row = {
            "at": at or noted_at,
            "noted_at": noted_at,
            "event": event,
            "by": by,
            "table_id": None if live is None else table_id(live),
            "flashed_table_id": None if flashed is None else table_id(flashed),
            "image_sha256": image_sha256,
            "table_hex": None if live is None else live.hex(),
        }
        if ledger and event != "forgotten":
            with self._lock:
                self._said = row
        session = self._session_dir()
        if session is not None:
            self._noted_in = session
        paths = [self._ledger] if ledger else []
        for path in (*paths, None if session is None else session / RAM_TABLES_LEDGER):
            if path is None:
                logger.warning("no live session to record the RAM table %s in", event)
                continue
            try:
                append_jsonl_line(path, row, sort_keys=False)
            except OSError:
                logger.exception("could not record the RAM table %s in %s", event, path)
        if by == "operator" and event != "read":
            # From the row and not the file, so a full disk cannot revive an older change.
            approved: ApprovedTables | None = None
            if event == "applied" and live and flashed and image_sha256:
                approved = ApprovedTables(live, table_id(flashed), image_sha256, str(row["at"]))
            with self._lock:
                self._approved = approved


def _plan_from(seen: SeenTables, layout: TableLayout, target: bytes) -> TableChangePlan:
    return plan_table_change(
        layout=layout,
        flashed=seen.flashed,
        live=seen.live,
        target=target,
        lean_inputs=seen.lean_inputs,
    )


def _cells(cells: Any) -> list[dict[str, Any]]:
    def one(cell: CellChange) -> dict[str, Any]:
        return {
            "table": cell.table,
            "row": cell.row,
            "col": cell.col,
            "flashed": cell.flashed,
            "live": cell.live,
            "target": cell.target,
            "live_value": cell.live_value,
            "target_value": cell.target_value,
            "unit": cell.unit,
        }

    return [one(cell) for cell in cells]


def _now() -> str:
    return datetime.now(UTC).isoformat()


__all__ = [
    "RAM_TABLES_LEDGER",
    "ApprovedTables",
    "EcmRead",
    "RamTableJob",
    "SeenTables",
    "VehicleTables",
    "approved_tables",
    "run_on_ecm",
]
