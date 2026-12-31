"""Back up the ECU's flash into the ROM library, read-only (W08.7).

The read recipe is vehicle data (``rom_backup.yaml``, the profile's own or its
platform's: :func:`src.vehicle.platforms.vehicle_data_file`): the request and
response ids, the DiagnosticSessionControl sequence (sub-functions sent once,
before each read, and after the read), the address range and block size, and
the pacing, with the capture that established them as provenance. The image is
the recipe's range; a ROM map is not needed to read one, since a backup is how
a vehicle without a map gets the image to build one from. This module holds no
vehicle constants. It sends only DiagnosticSessionControl
(0x10) and ReadMemoryByAddress (0x23), through
:meth:`src.collection.can_obd_client.CanObdClient.query_raw`, whose probe-only
allowlist cannot build a write.

**Refusals**, checked at start and re-checked during the read, each naming its
cause: ``vehicle_state`` other than ``ignition_only`` (a programming-type
session with the engine running is not something to find out about); no fresh
broadcast engine speed to watch while OBD polling is paused; passive armed;
another tester heard recently (K-line ``foreign_tester``, a ``foreign`` claim,
or a frame on the request ids on CAN during the read); the ECM session held by
anything else; a capture window or profile capture active (the read pauses all
polling for ~10 minutes, the reason ``scripts/restart_canary.sh`` refuses
too); another backup running. An engine start mid-read aborts it.

**A key-off mid-read.** While the job holds the ECM, ``vehicle_state`` reads
``passive``, so the re-check cannot see the key turned off. The ECM's own
broadcast frames can: the recipe's ``ecm_broadcast_ids`` are filtered onto
the read's bus, and a block that fails on silence says whether they went
quiet too ("the ECM went silent (key off?)"), were still arriving (powered,
not answering), or were never heard.

**Bus ownership.** The job takes a turn on the ECM
(:func:`src.collection.tx_gate.take_turn`, holder ``rom_backup``), so
the OBD loop pauses Mode 01, Mode 22 and RAM polling exactly as it does for a
foreign tester, and asks everything in that turn. Every exit path — success,
failure, cancel, an unexpected exception — sends the recipe's exit sequence
(when a session was entered), closes its bus, releases its private-traffic
hold and ends the turn, in a ``finally``. The turn carries a TTL renewed
every block, so a wedged reader cannot hold the ECM past it. Afterwards the
job waits (bounded) for an OBD observation newer than the release, as the
evidence that normal polling resumed.

**Layout** (R29.13). This module is the job: its lifecycle, the start
preconditions and the mid-read re-check, which it shares with the EEPROM read
(:mod:`src.control.ecm_read_guard`). The recipe schema is
:mod:`src.control.rom_backup_recipe`, the wire protocol (one
:class:`~src.control.rom_backup_wire.MemoryReader` per read, owning its
counters) :mod:`src.control.rom_backup_wire`, and the post-processing that
needs no bus :mod:`src.control.rom_backup_store`. Every name this module
exported before the split is still importable from here.

**Telemetry.** The read's frames are excluded from raw capture while it runs
(:mod:`src.collection.private_traffic`); one start event and one end event,
with the summary, go to the control-event log.

**Integrity.** The finished image must pass the vehicle's checksums, carry the
calibration ID the ECM reports, and match a re-read of blocks spread across
the image. A check that ran and disagreed keeps the image, marked unverified
with the reason, and the job ends ``failed``. A check with nothing to check
against (no ROM map describes the image, so no checksums; the ECM never
reported its calibration ID) also keeps it unverified with the reason, but the
job ends ``done``: that is absence of evidence, not evidence against the read.
Without a map the calibration ID is looked for in the image as the ASCII the
ECM reports. An unverified image is never stored as good.

**Size.** The recipe's ``extent`` names vector tables the image's own program
holds (:mod:`src.analysis.rom_extent`). Once the read has their bytes it reads
them, offline, and stops with the reason when one points past the range: the
flash is larger than the recipe says, and the rest could only produce a short
image. The finished image is read again with its call targets; ``larger`` is a
failure, and without a map ``no_sign`` is still unchecked (a sign, not proof).
Nothing is ever read beyond the recipe's range.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import can
import yaml

from src.analysis.rom_map import RomMap
from src.collection import private_traffic, tx_gate
from src.collection.can_obd_client import CanObdClient
from src.control.ecm_read_guard import (
    FOREIGN_TESTER_QUIET_SECONDS,
    EcmReadGuard,
    VehicleReading,
    precondition,
)
from src.control.rom_backup_recipe import (
    ROM_BACKUP_FILE,
    BackupRecipe,
    load_backup_recipe,
    recipe_extent,
)
from src.control.rom_backup_store import BackupStateName, store_image
from src.control.rom_backup_wire import (
    FORMAT_HOLDER,
    HOLDER,
    TURN_TTL_SECONDS,
    MemoryReader,
    ReadAbortedError,
    ReadCancelledError,
    counters_summary,
)
from src.control.rom_library import RomLibrary
from src.vehicle.platforms import VehicleDataFile

log = logging.getLogger(__name__)

#: How often the read re-checks vehicle state and captures.
RECHECK_SECONDS = 0.5
#: What a backup takes, and one block of it, for whoever asks what the ECM is doing.
BACKUP_SECONDS = 600.0
SHORT_READ_SECONDS = 1.0
#: After taking the ECM, listen this long for another tester on CAN before sending.
PRE_READ_LISTEN_SECONDS = 0.5
#: How long a read waits for the daemon to learn the ECM's calibration ID. The read
#: stops the polling that asks for it, so one started right after the daemon would
#: finish with nothing to check the image against (bench ECM, 2026-12-30).
CALIBRATION_ID_WAIT_SECONDS = 60.0
#: How long to wait for polling to resume after the read.
POLLING_RESUME_TIMEOUT_SECONDS = 60.0
#: On daemon shutdown, how long to wait for a cancelled read to send its exit
#: sequence and release the ECM. Bounded: an in-flight attempt plus the exit.
SHUTDOWN_JOIN_SECONDS = 5.0


class BackupRefusedError(RuntimeError):
    """A start refused by a precondition; the message names every cause."""


def _now_iso(wall: float) -> str:
    return datetime.fromtimestamp(wall, UTC).isoformat()


def _idle_state() -> dict[str, Any]:
    return {
        "state": "idle",
        "reason": None,
        "phase": None,
        "blocks_done": 0,
        "blocks_total": 0,
        "bytes": 0,
        "bytes_total": 0,
        "elapsed_s": 0.0,
        "eta_s": None,
        "retries": 0,
        "requests": 0,
        "timeouts": 0,
        "send_errors": 0,
        "negative_responses": {},
        "started_at": None,
        "ended_at": None,
        #: True once the image is in the library; ``sha256`` is set only then.
        "stored": False,
        "sha256": None,
        "verified": None,
        "integrity": None,
        "revision_match": None,
        "polling_resumed_s": None,
        "polling_resume_note": None,
    }


class RomBackupJob:
    """One ECU backup at a time, run on a worker thread.

    Everything that touches the daemon is injected, so the job runs against a
    fake ECU on a virtual bus in tests:

    * ``recipe_file`` finds the recipe (profile, then platform), raising
      ``FileNotFoundError`` that names where it looked;
    * ``open_bus`` opens a bus handle of its own (SocketCAN serves several
      per interface, as ``/control/obd_request`` relies on);
    * ``vehicle`` returns a :class:`VehicleReading`;
    * ``capture_active`` names an active capture window or profile, or ``None``;
    * ``ecu_calibration_id`` is the id the ECM last reported, or ``None``;
    * ``publish`` records the start and end events;
    * ``when_done`` is called after an image was kept and polling is back.
    """

    def __init__(
        self,
        *,
        recipe_file: Callable[[], VehicleDataFile],
        library: RomLibrary,
        open_bus: Callable[[], can.BusABC],
        vehicle: Callable[[], VehicleReading],
        capture_active: Callable[[], str | None],
        ecu_calibration_id: Callable[[], str | None],
        obd_source: str = "canable",
        publish: Callable[[str, str, dict[str, Any]], None] | None = None,
        when_done: Callable[[], None] = lambda: None,
        id_wait_seconds: float = CALIBRATION_ID_WAIT_SECONDS,
        resume_timeout_seconds: float = POLLING_RESUME_TIMEOUT_SECONDS,
        pre_read_listen_seconds: float = PRE_READ_LISTEN_SECONDS,
        recheck_seconds: float = RECHECK_SECONDS,
    ) -> None:
        self._recipe_file = recipe_file
        self.library = library
        self._open_bus = open_bus
        self._vehicle = vehicle
        self._ecu_calibration_id = ecu_calibration_id
        #: Through ``self``, so a test that swaps ``_vehicle`` is heard.
        self._guard = EcmReadGuard(
            holders=frozenset({HOLDER, FORMAT_HOLDER}),
            vehicle=lambda: self._vehicle(),
            capture_active=capture_active,
            obd_source=obd_source,
            pause="the read pauses all polling for about 10 minutes",
        )
        self._publish = publish
        self._when_done = when_done
        self._id_wait = id_wait_seconds
        self._resume_timeout = resume_timeout_seconds
        self._listen_seconds = pre_read_listen_seconds
        self._recheck_seconds = recheck_seconds
        self._lock = threading.Lock()
        self._state: dict[str, Any] = _idle_state()
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._shutting_down = threading.Event()
        #: Clear while :meth:`read_memory` is on the bus.
        self._short_read_over = threading.Event()
        self._short_read_over.set()
        #: The running (or last) read's wire side: its frame tap and counters.
        self._reader: MemoryReader | None = None
        self._started_mono = 0.0
        #: Where the running read's recipe came from, for its records.
        self._recipe_source = ROM_BACKUP_FILE

    # -- public -------------------------------------------------------------

    def running(self) -> bool:
        """A read in progress (:meth:`read_memory` included), or a finished one
        still releasing and waiting for polling to resume. ``state`` turns
        ``running`` under the lock in :meth:`start`, before the worker exists,
        so two starts cannot race."""
        thread = self._thread
        return (
            self._state["state"] == "running"
            or (thread is not None and thread.is_alive())
            or not self._short_read_over.is_set()
        )

    def state(self) -> dict[str, Any]:
        """The job's state; while not running, the live preconditions too."""
        with self._lock:
            payload = dict(self._state)
            payload["negative_responses"] = dict(self._state["negative_responses"])
        if payload["state"] != "running":
            checks = self.preconditions()
            payload["preconditions"] = checks
            blocked = [c["detail"] for c in checks if not c["ok"]]
            payload["can_start"] = not blocked
            payload["blocked_by"] = "; ".join(blocked) or None
        else:
            payload["preconditions"] = None
            payload["can_start"] = False
            payload["blocked_by"] = "a backup is running"
        return payload

    def _definitions(self) -> tuple[BackupRecipe, VehicleDataFile, RomMap | None]:
        """The recipe, where it came from, and the vehicle's map if it has one.

        ``FileNotFoundError``: no recipe. ``ValueError``: an invalid recipe,
        platform or map; a broken map is refused, only a missing one is fine.
        So is a calibration two profiles' maps both name: the library will not
        store an image it cannot place, and without this that came out only
        after the ten-minute read, which was then lost.
        """
        source = self._recipe_file()
        rom_map = self.library.rom_map_or_none()
        self.library.map_for_calibration(self._reported_id())
        return load_backup_recipe(source.path, rom_map), source, rom_map

    def _reported_id(self) -> str | None:
        try:
            return self._ecu_calibration_id()
        except Exception:  # noqa: BLE001 - the integrity check reports it, with the image kept
            return None

    def preconditions(self) -> list[dict[str, Any]]:
        """Every start precondition, each ``{id, ok, detail}``; all are evaluated."""
        checks = [
            precondition(
                "backup",
                "another backup is running" if self.running() else None,
                "no backup running",
            )
        ]
        problem, fine = None, ""
        try:
            recipe, source, rom_map = self._definitions()
            unmapped = "" if rom_map is not None else "; no ROM map, so checksums go unchecked"
            fine = f"{source}: {len(recipe.read.blocks()):,} reads{unmapped}"
        except FileNotFoundError as exc:
            problem = f"no backup recipe for this vehicle: {exc}"
        except (ValueError, yaml.YAMLError) as exc:
            problem = f"the backup recipe, its platform or the ROM map is invalid: {exc}"
        checks.append(precondition("recipe", problem, fine))
        return checks + self._guard.preconditions()

    def start(self) -> dict[str, Any]:
        """Start the read, or raise :class:`BackupRefusedError` naming every cause."""
        with self._lock:
            if self._shutting_down.is_set():
                raise BackupRefusedError("the daemon is shutting down")
            if self.running():
                raise BackupRefusedError("another backup is running")
            checks = self.preconditions()
            failed = [c["detail"] for c in checks if not c["ok"]]
            if failed:
                reason = "; ".join(failed)
                self._state = {**_idle_state(), "state": "refused", "reason": reason}
                raise BackupRefusedError(reason)
            recipe, source, rom_map = self._definitions()
            self._recipe_source = str(source)
            blocks = recipe.read.blocks()
            wall = time.time()
            self._cancel.clear()
            self._reader = None
            self._state = {
                **_idle_state(),
                "state": "running",
                "phase": "starting",
                "blocks_total": len(blocks),
                "bytes_total": recipe.read.size,
                "started_at": _now_iso(wall),
            }
            worker = threading.Thread(
                target=self._run,
                args=(recipe, wall),
                name="rom-backup",
                daemon=True,
            )
            self._thread = worker
        self._emit(
            "rom_backup.start",
            "ok",
            {
                "blocks_total": len(blocks),
                "range": [f"0x{recipe.read.start:06X}", f"0x{recipe.read.end:06X}"],
                "block_size": recipe.read.block_size,
                "request_id": f"0x{recipe.request_id:03X}",
                "response_id": f"0x{recipe.response_id:03X}",
                "recipe": self._recipe_source,
                "rom_map": rom_map is not None,
            },
        )
        worker.start()
        return self.state()

    def read_memory(self, address: int, length: int) -> bytes:
        """``length`` bytes at ``address`` from the ECU, now; nothing is stored.

        The backup's own read, of one block: the same preconditions, the same
        recipe session, the same release on every exit path. It takes about a
        second, so it runs in the caller's thread and leaves the last backup's
        state alone. Raises :class:`BackupRefusedError` before anything is sent
        and :class:`~src.control.rom_backup_wire.ReadAbortedError` after.
        """
        with self._lock:
            if self._shutting_down.is_set():
                raise BackupRefusedError("the daemon is shutting down")
            failed = [c["detail"] for c in self.preconditions() if not c["ok"]]
            if failed:
                raise BackupRefusedError("; ".join(failed))
            recipe, _source, _map = self._definitions()
            last = address + length - 1
            if not (
                recipe.read.start <= address <= last <= recipe.read.end
                and length <= recipe.read.block_size
            ):
                raise BackupRefusedError(
                    f"{length} bytes at 0x{address:06X} are not one block of what the recipe "
                    f"reads (0x{recipe.read.start:06X}-0x{recipe.read.end:06X}, at most "
                    f"{recipe.read.block_size} at a time)"
                )
            self._cancel.clear()
            self._short_read_over.clear()

        def unreported(**_progress: Any) -> None:
            """The job state describes the last backup, not this."""

        try:
            reader = self._new_reader(recipe, unreported)
            with self._session(reader, unreported, FORMAT_HOLDER) as client:
                return reader.read_block(client, address, length)
        except ReadCancelledError as exc:
            raise ReadAbortedError(self._cancelled_by()) from exc
        finally:
            self._short_read_over.set()

    def cancel(self) -> dict[str, Any]:
        """Ask a running read to stop. ``BackupRefusedError`` when none runs."""
        with self._lock:
            reading = self._state["state"] == "running"
        if not reading:
            raise BackupRefusedError("no backup is running")
        self._cancel.set()
        return self.state()

    def shutdown(self, timeout: float = SHUTDOWN_JOIN_SECONDS) -> bool:
        """Daemon shutdown: cancel a running read and wait (bounded) for it to
        send the recipe's exit sequence, release the ECM and record its end
        event. The polling-resume wait is skipped: polling is ending too. No
        new read starts afterwards. True when no worker is left running."""
        self._shutting_down.set()
        self._cancel.set()
        return self.wait(timeout)

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for whatever is reading to finish. True when nothing is."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                return False
        return self._short_read_over.wait(timeout)

    # -- worker -------------------------------------------------------------

    def _update(self, **fields: Any) -> None:
        with self._lock:
            self._state.update(fields)

    def _emit(self, action: str, result: str, payload: dict[str, Any]) -> None:
        if self._publish is None:
            return
        try:
            self._publish(action, result, payload)
        except Exception:  # noqa: BLE001 - an event sink must not fail the read
            log.exception("could not publish %s", action)

    def _midread_problem(self, *, check_vehicle: bool) -> str | None:
        """Why the read must stop now, or ``None``; the reader asks before every
        block and retry. Raises :class:`ReadCancelledError` on a cancel."""
        if self._cancel.is_set():
            raise ReadCancelledError
        return self._guard.midread_problem(
            since=self._started_mono,
            foreign_can=None if self._reader is None else self._reader.foreign_can,
            check_vehicle=check_vehicle,
        )

    @contextmanager
    def _session(
        self, reader: MemoryReader, update: Callable[..., None], holder: tx_gate.TurnHolder
    ) -> Iterator[CanObdClient]:
        """The ECM held, its own bus open and the recipe's session entered.

        Everything that puts a read on the bus runs inside this, so there is one
        way in and one way out: whatever ends the body, the exit sequence goes
        out (when a session was entered), the bus closes, and the
        private-traffic hold and the turn are released.
        """
        recipe = reader.recipe
        bus: can.BusABC | None = None
        entered = False
        whole = holder == HOLDER
        try:
            turn = tx_gate.take_turn(
                holder,
                why="backing up the ECU" if whole else "reading a few bytes of the ECU's flash",
                expected_seconds=BACKUP_SECONDS if whole else SHORT_READ_SECONDS,
                ttl_seconds=TURN_TTL_SECONDS,
            )
        except tx_gate.EcmBusyError as exc:
            raise ReadAbortedError(str(exc)) from exc
        private_traffic.hold(holder, {recipe.request_id, recipe.response_id})
        try:
            try:
                bus = self._open_bus()
            except (OSError, can.CanError) as exc:
                raise ReadAbortedError(f"could not open the CAN bus: {exc}") from exc
            client = reader.attach(bus, turn)
            update(phase="listening")
            reader.listen(bus)
            problem = self._midread_problem(check_vehicle=True)
            if problem:
                raise ReadAbortedError(problem)
            update(phase="entering session")
            entered = True
            for sub in recipe.session.enter_once:
                reader.enter_session(client, sub)
            yield client
        finally:
            if bus is not None:
                if entered:
                    update(phase="exiting session")
                    reader.exit_session(bus)
                try:
                    bus.shutdown()
                except Exception:  # noqa: BLE001 - the release below must still run
                    log.exception("closing the ROM backup bus failed")
            reader.frames_excluded = private_traffic.release(holder)
            turn.release()

    def _new_reader(self, recipe: BackupRecipe, update: Callable[..., None]) -> MemoryReader:
        """The reader for a read starting now, which the mid-read checks watch."""
        self._started_mono = time.monotonic()
        self._reader = MemoryReader(
            recipe,
            midread_problem=self._midread_problem,
            update=update,
            cancel=self._cancel,
            listen_seconds=self._listen_seconds,
            recheck_seconds=self._recheck_seconds,
        )
        return self._reader

    def _cancelled_by(self) -> str:
        return (
            "cancelled: the daemon is shutting down"
            if self._shutting_down.is_set()
            else "cancelled by the operator"
        )

    def _await_calibration_id(self) -> str | None:
        """Wait, with polling still running, for the ID the image is checked against.

        An ECM that never reports one is read all the same. Returns why the read must
        not start: the ID that arrived is one the library cannot place, which
        :meth:`_definitions` could not know when the job started.
        """
        deadline = time.monotonic() + self._id_wait
        while not (reported := self._reported_id()) and time.monotonic() < deadline:
            self._update(phase="waiting for the ECM's calibration ID")
            if self._cancel.wait(0.5):
                return None  # the read itself ends as cancelled
        try:
            self.library.map_for_calibration(reported)
        except ValueError as exc:
            return str(exc)
        return None

    def _run(self, recipe: BackupRecipe, started_wall: float) -> None:
        refused = self._await_calibration_id()
        reader = self._new_reader(recipe, self._update)
        started = self._started_mono
        image: bytearray | None = None
        result: BackupStateName = "failed"
        reason: str | None = None
        reread_mismatches: list[str] | None = None
        try:
            if refused:
                raise ReadAbortedError(refused)
            with self._session(reader, self._update, HOLDER) as client:
                self._update(phase="reading")
                image = reader.read_all(client, started)
                if recipe.verify.reread_blocks:
                    self._update(phase="verifying")
                    reread_mismatches = reader.reread(client, image)
            result = "done"
        except ReadCancelledError:
            result = "cancelled"
            reason = self._cancelled_by()
            image = None
        except ReadAbortedError as exc:
            result, reason = "failed", str(exc)
            image = None
        except Exception as exc:  # noqa: BLE001 - the job must end, never stay "running"
            log.exception("ROM backup failed unexpectedly")
            result, reason = "failed", f"unexpected error: {type(exc).__name__}: {exc}"
            image = None
        released = time.monotonic()
        ended_wall = time.time()
        summary: dict[str, Any] = {
            "started_at": _now_iso(started_wall),
            "ended_at": _now_iso(ended_wall),
            "duration_s": round(released - started, 2),
            **counters_summary(reader.counters),
            "frames_excluded": reader.frames_excluded,
        }
        resumed: float | None = None
        note: str | None = None
        try:
            if result == "done" and image is not None:
                result, reason = self._store(bytes(image), recipe, summary, reread_mismatches or [])
        except Exception as exc:  # noqa: BLE001 - the job must end, never stay "running"
            log.exception("ROM backup: storing the image failed")
            result = "failed"
            reason = f"the read finished but storing it failed: {type(exc).__name__}: {exc}"
        finally:
            self._update(
                state=result,
                reason=reason,
                phase="waiting for polling to resume",
                ended_at=summary["ended_at"],
                elapsed_s=summary["duration_s"],
                eta_s=0.0 if result == "done" else None,
            )
            try:
                resumed, note = self._wait_for_polling(released)
            except Exception as exc:  # noqa: BLE001 - reported, never raised
                note = f"the polling-resume check failed: {type(exc).__name__}: {exc}"
            self._update(phase=None, polling_resumed_s=resumed, polling_resume_note=note)
            with self._lock:
                final = dict(self._state)
            self._emit(
                "rom_backup.end",
                result,
                {
                    **summary,
                    "state": result,
                    "reason": reason,
                    "stored": final["stored"],
                    "sha256": final["sha256"],
                    "verified": final["verified"],
                    "revision_match": final["revision_match"],
                    "blocks_done": final["blocks_done"],
                    "blocks_total": final["blocks_total"],
                    "polling_resumed_s": resumed,
                    "polling_resume_note": note,
                },
            )
        if final["stored"]:
            self._when_done()

    def _store(
        self,
        image: bytes,
        recipe: BackupRecipe,
        summary: dict[str, Any],
        reread_mismatches: list[str],
    ) -> tuple[BackupStateName, str | None]:
        """:func:`src.control.rom_backup_store.store_image`, with this job's
        library, recipe source, ECM calibration ID and state."""
        return store_image(
            image,
            recipe,
            summary,
            reread_mismatches,
            library=self.library,
            recipe_source=self._recipe_source,
            ecu_calibration_id=self._ecu_calibration_id,
            update=self._update,
        )

    def _wait_for_polling(self, released: float) -> tuple[float | None, str]:
        """Seconds until an OBD observation newer than the release, or why none came.

        A daemon shutdown ends the wait at once, on entry or part-way: the
        wait sleeps on the shutdown event, not ``time.sleep``, so a stop during
        the up-to-60 s wait still records ``rom_backup.end`` and does not burn
        the daemon's stop budget.
        """
        deadline = released + self._resume_timeout
        while True:
            if self._shutting_down.is_set():
                return None, "not checked: the daemon is shutting down"
            now = time.monotonic()
            try:
                reading = self._vehicle()
            except Exception as exc:  # noqa: BLE001 - reported, not raised
                return None, f"vehicle state could not be read: {exc}"
            age = reading.obd_freshness_seconds
            if age is not None and age < now - released:
                return round(now - released, 1), "an OBD reading arrived after the release"
            if now >= deadline:
                return None, (
                    f"no OBD reading within {self._resume_timeout:.0f} s of the release; check "
                    "/status obd_freshness_seconds"
                )
            self._shutting_down.wait(min(1.0, max(0.05, deadline - now)))


__all__ = [
    "FOREIGN_TESTER_QUIET_SECONDS",
    "HOLDER",
    "POLLING_RESUME_TIMEOUT_SECONDS",
    "ROM_BACKUP_FILE",
    "SHUTDOWN_JOIN_SECONDS",
    "BackupRecipe",
    "BackupRefusedError",
    "RomBackupJob",
    "VehicleReading",
    "load_backup_recipe",
    "recipe_extent",
]
