"""One authorized ECU reflash, start to finish (W10 step C).

:mod:`src.control.ecu_flash` is the bus-facing half (links, plan, writer) and
:mod:`src.control.nonvolatile_write` owns the operator permission and the live
interlocks. This is what sequences them, and it is where the order is enforced.

**The vehicle is checked twice, because only once can the ECM be asked.** The
full engine-off and stationary check runs immediately before the kernel upload,
while the ECM still answers OBD; after it, the kernel answering is what shows the
engine is not running (:mod:`src.control.nonvolatile_write`).

**Everything read-only happens before permission is minted.** Loading and
checking the image, verifying the kernel against its pinned hash, the K-line
entry and upload, comparing the module's flash with the image and planning from
the result all run first. Only then is the authorization requested, so its
TTL covers the writes rather than a minute of bring-up, and a run that was
always going to be refused is refused before it touches a single flash cell.

**Nothing resets until the flash matches the image.** The writer compares each
block as it writes it, and this job compares again afterwards -- the whole
flash, when the whole flash was the target; a reset is sent only when all of
that passed. A failed write leaves the kernel
running and says so, because the kernel is what can re-flash it -- a reset onto
a half-written calibration is how an ECU becomes unrecoverable, and the bench
unit has no boot-mode recovery.

**A run that wrote nothing hands the ECM back.** The kernel replaces the ECM's
own program in RAM, so a refusal after the upload would otherwise leave it
answering nothing until the key was cycled. With flash untouched a restart is
safe, so every such ending sends one. Which of the two endings applies is read
from :class:`_Progress`, never from which exception happened to arrive.

**"Flash untouched" is a fact about the ECU, not about this run.** An earlier
run may have failed half-way and left the kernel up; a restart sent by a later
run that was itself refused would boot what the first one left. So the sectors
a write puts at risk are on disk (:class:`UnverifiedWrite`) from before the
first erase until they verify, across runs and daemon restarts, and no restart
is sent while any remain.

**A backup is advised, not taken.** Until 2026-12-29 a whole-image flash read
all 1 MiB out of the module first and refused without somewhere to keep it: 188
of the 337 s before its first erase over K-line. The operator's rule now is that
a backup of the ECU is made once, and a flash warns when the ROM library has
none and goes ahead (:meth:`EcuFlashJob.backup`). What that read also proved --
boot sectors equal, which sectors differ, an earlier write complete -- comes
from the kernel's CRC compare instead (:class:`src.control.ecu_flash.FlashCompare`).

Like :class:`src.control.rom_backup.RomBackupJob`, every daemon-facing thing is
injected, so the whole sequence runs against a fake ECU in tests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from src.analysis.rom_format import (
    IntentVerdict,
    classify_intent,
    classify_pointer,
    image_format,
)
from src.analysis.rom_image import checksum_verdict, read_calibration_id
from src.analysis.rom_map import RomMap
from src.atomic_write import atomic_write_text
from src.collection import tx_gate
from src.collection.kline.profile import KlineProfile
from src.config import EcuFlashConfig, NonvolatileWriteConfig
from src.control import ecu_flash as ef
from src.control.audit import ControlAuditLogger
from src.control.flash_wear import (
    FlashWearExhaustedError,
    FlashWearLedger,
    FlashWearUnreadableError,
)
from src.control.nonvolatile_write import (
    AuthorizationRefusedError,
    KernelWindow,
    NonvolatileWriteGuard,
    NonvolatileWriteRequest,
    NonvolatileWriteSignals,
    PreEntryEvidence,
    check_operator_confirmation,
    execute_authorized_blocks,
)
from src.control.rom_backup import VehicleReading
from src.control.rom_flash_recipe import FlashRecipe
from src.control.unverified_write import REPAIR_HOLDER, UnverifiedWrite
from src.jsonable import jsonable
from src.vehicle.tune_revisions import TuneRevision

log = logging.getLogger(__name__)

#: The ECM session holder a flash transmits as.
HOLDER: tx_gate.TurnHolder = "ecu_flash"
#: A calibration flash with its checks and the restart, for ``/status`` only.
EXPECTED_SECONDS = 60.0
#: Tries before a kernel that does not answer counts as silent. A refusal
#: between blocks leaves the ECU half-written, so one lost reply must not be one.
KERNEL_ANSWER_ATTEMPTS = 3

#: Which plan a request asks for. Separate operations, not settings of one:
#: ``active_calibration`` writes whichever region the ECM currently reads;
#: ``whole_image`` makes the flash equal the image and writes erase sectors the
#: other cannot reach; ``repair`` finishes a write an earlier run left
#: unverified, toward the image that run was writing. None is ever reached from
#: a request for another: each is asked for in its own words or not at all.
FlashOperation = Literal["active_calibration", "whole_image", "repair"]

#: Start refusals a repair does not take, because the module it repairs is the
#: reason they fail. A half-erased ECM reports no calibration id, so requiring
#: one would refuse every repair precisely when one is needed.
REPAIR_IGNORES_PRECONDITIONS = frozenset(
    {"calibration", "vehicle_state", "write_gate", "flash_wear"}
)


class FlashRefusedError(RuntimeError):
    """The flash did not start, and nothing was written."""


@dataclass(frozen=True)
class FlashOutcome:
    """What one run did, for the sidecar and the operator."""

    ok: bool
    detail: str
    blocks: tuple[int, ...] = ()
    verified: tuple[int, ...] = ()
    reset: bool = False
    #: True while a kernel is still running because a write did not verify.
    kernel_left_running: bool = False


@dataclass
class _Progress:
    """How far one run got: the facts its ending is decided from.

    Kept outside the exceptions on purpose. Which advice the operator gets
    ("restart it" or "do not restart it") depends on whether flash was touched,
    and until 2026-12-29 that was inferred from the exception type: a K-line
    timeout is not a :class:`~src.control.ecu_flash.KernelFlashError`, so one
    that landed between an erase and its program was reported as a run that had
    written nothing.
    """

    #: The run's turn on the ECM, from the last look at the vehicle to the ending.
    turn: tx_gate.Turn | None = None
    blocks: tuple[int, ...] = ()
    verified: tuple[int, ...] = ()
    #: When the vehicle was last seen engine-off and stationary (UTC, ISO).
    engine_off_checked_at: str | None = None
    #: The K-line entry began, so the ECM may have left its own program.
    entry_started: bool = False
    #: The block writer was entered: flash may no longer be what it was.
    write_attempted: bool = False
    #: The ECM was sent its restart.
    reset: bool = False
    #: Sectors are at risk (:class:`UnverifiedWrite`), from this run or an
    #: earlier one. Nothing restarts the ECM while this is set.
    at_risk: bool = False
    #: Erases the wear ledger could not count, and why (the last cause).
    uncounted_erases: int = 0
    uncounted_cause: str = ""

    @property
    def kernel_left_running(self) -> bool:
        """Flash is not known good, so nothing may restart the ECM."""
        return self.at_risk


#: What the operator must do when a write began and was not verified.
KERNEL_LEFT_RUNNING_ADVICE = (
    "The kernel is LEFT RUNNING on purpose: it is what can re-flash this block, and a reset "
    "now could boot a half-written calibration. Finish the write with `operation: repair` "
    "(POST /control/ecu/flash) before resetting or removing power."
)


def _now_iso(wall: float) -> str:
    return datetime.fromtimestamp(wall, UTC).isoformat()


def _left_alone_note(sectors: tuple[int, ...]) -> str:
    if not sectors:
        return ""
    return (
        f"; erase sectors {sectors} also differ from the image, but the flash that failed was "
        "not writing them, so they were left alone"
    )


def _idle_state() -> dict[str, Any]:
    return {"status": "idle", "detail": "no flash has run", "started_at": None, "finished_at": None}


class _AttemptWatcher:
    """Wraps the block writer to record whether a write was ever attempted.

    ``execute_authorized_blocks`` re-checks the interlocks before the first
    block and between blocks; a refusal there has not touched flash, while a
    failure inside the writer has. The two need opposite advice, so the
    difference is recorded rather than inferred.
    """

    def __init__(
        self,
        inner: ef.FlashWriter,
        progress: _Progress,
        mark_at_risk: Callable[[], None],
        record_erase: Callable[[int], None] | None = None,
    ) -> None:
        self._inner = inner
        self._progress = progress
        self._mark_at_risk = mark_at_risk
        self._record_erase = record_erase

    def __call__(self, authorization: object, position: int, block: ef.FlashSector) -> None:
        if not self._progress.write_attempted:
            # On disk before the first erase. If it cannot be written, this
            # raises with flash untouched and the run is an ordinary refusal.
            self._mark_at_risk()
        self._progress.at_risk = True
        self._progress.write_attempted = True
        # ``block.index`` is the erase-sector number; ``position`` is only where
        # this block sits in the plan. Counting the position would have charged
        # the wear of sector 15 to sector 0 -- which is what it did until a test
        # on the patched (15 then 8) plan caught it.
        #
        # Counted before the call, not after: an erase that was issued and then
        # failed still spent the cycle, and a ledger that undercounts wear is
        # the direction that ends in a dead module.
        if self._record_erase is not None:
            try:
                self._record_erase(block.index)
            except Exception as exc:  # noqa: BLE001 - see below
                # Not a reason to stop: earlier blocks may already be written,
                # and a flash that stops half way is worse than a miscount. The
                # outcome says so, and an unreadable ledger refuses the next one.
                log.exception("erase of sector %d was not counted", block.index)
                self._progress.uncounted_erases += 1
                self._progress.uncounted_cause = f"{type(exc).__name__}: {exc}"
        self._inner(authorization, position, block)


class EcuFlashJob:
    """One reflash at a time, on a worker thread."""

    def __init__(
        self,
        *,
        recipe: Callable[[], FlashRecipe],
        rom_map: Callable[[], RomMap],
        kline_profile: Callable[[], KlineProfile],
        map_for_image: Callable[[bytes], RomMap | None],
        image_for: Callable[[str], bytes],
        flash_config: EcuFlashConfig,
        policy: NonvolatileWriteConfig,
        audit: ControlAuditLogger,
        bring_up: Callable[[str, bytes], ef.KernelLink],
        signals: Callable[[], NonvolatileWriteSignals],
        vehicle: Callable[[], VehicleReading],
        capture_active: Callable[[], str | None],
        ecu_calibration_id: Callable[[], str | None],
        forget_calibration: Callable[[], None],
        sidecar_dir: Path,
        backup_for: Callable[[str, str | None], Mapping[str, Any] | None] | None = None,
        eeprom_copy: Callable[[], bool | None] = lambda: None,
        store_image: Callable[[bytes], str] | None = None,
        wear: FlashWearLedger | None = None,
        record_revision: Callable[[TuneRevision], str] | None = None,
        image_name: Callable[[str], str] = lambda sha: sha[:12],
        publish: Callable[[str, str, dict[str, Any]], None] | None = None,
        ecm_restarted: Callable[[str], None] = lambda at: None,
        read_kernel: Callable[[Path], bytes] = lambda p: p.read_bytes(),
        now: Callable[[], float] = time.time,
    ) -> None:
        self._recipe = recipe
        self._rom_map = rom_map
        #: The K-line facts the bootloader entry needs, whichever transport the
        #: flash itself uses.
        self._kline_profile = kline_profile
        #: The map that describes an *image*, or ``None`` when no map does. A
        #: repair needs it: ``rom_map`` follows the calibration id the module
        #: reports, and the module being repaired reports none.
        self._map_for_image = map_for_image
        self._image_for = image_for
        self._flash_config = flash_config
        self._audit = audit
        self._bring_up = bring_up
        self._signals = signals
        self._vehicle = vehicle
        self._capture_active = capture_active
        self._ecu_calibration_id = ecu_calibration_id
        #: Drops the id above, which the ECU reported before it was rewritten.
        self._forget_calibration = forget_calibration
        self._sidecar_dir = sidecar_dir
        self._unverified_write = UnverifiedWrite(sidecar_dir)
        #: The library's backup for a calibration id, leaving out one image (the
        #: one about to be written). Only ever warns: see :meth:`backup`.
        self._backup_for = backup_for
        #: Whether a copy of this ECM's EEPROM is kept, which no ROM image holds; ``None``
        #: where one can't be read. Only ever warns, like the above.
        self._eeprom_copy = eeprom_copy
        #: Keeps the module's flash and returns its sha256. Used by one repair
        #: (:meth:`_repair_plan`): the one whose record of the failed write is
        #: unreadable.
        self._store_image = store_image
        self._wear = wear
        #: Appends to the tune history and returns the name it used.
        self._record_revision = record_revision
        #: What to call a flash nobody named.
        self._image_name = image_name
        #: Records an event in the audit log *and* sends it to listeners, so an
        #: event goes here or to ``audit``, never both.
        self._publish = publish
        #: Told when a run that left its own program is over and the ECM is free to run.
        self._ecm_restarted = ecm_restarted
        self._read_kernel = read_kernel
        self._now = now
        self._guard = NonvolatileWriteGuard(policy=policy, audit=audit)
        self._lock = threading.Lock()
        self._state: dict[str, Any] = _idle_state()
        self._thread: threading.Thread | None = None
        self._phase_since = 0.0

    # -- public ------------------------------------------------------------

    def repair_owed(self) -> dict[str, Any] | None:
        """What a failed write left to finish, or ``None``.

        Everything a repair request has to name comes from here: without it the
        operator would have to read the image's sha256 off the daemon's disk.
        """
        at_risk = self._unverified_write.at_risk()
        if at_risk == frozenset():
            return None
        return {
            "image_sha256": self._unverified_write.target(),
            "sectors": None if at_risk is None else sorted(at_risk),
            "whole_flash": self._unverified_write.repair_scope() is None,
        }

    def backup(self, image_sha256: str | None = None) -> dict[str, Any]:
        """Whether the ROM library holds a way back: ``{sha256, warnings}``.

        ``warnings`` is for the operator to read before flashing, and nothing
        more: no answer here refuses a flash, a failed lookup's included
        (operator, 2026-12-29). ``image_sha256`` is what is about to be written,
        which cannot be the way back from itself.
        """

        def without(problem: str) -> dict[str, Any]:
            return {
                "sha256": None,
                "warnings": [
                    f"{problem}. If you may want to go back, back up the ECU first "
                    "(POST /control/rom/backup) or add its image to the ROM library. "
                    "This does not stop the flash."
                ],
            }

        try:
            ecu = self._ecu_calibration_id()
            if ecu is None:
                return without(
                    "the ECU has not reported a calibration id, so whether the ROM library has "
                    "a backup of it is unknown"
                )
            found = None if self._backup_for is None else self._backup_for(ecu, image_sha256)
        except Exception as exc:  # noqa: BLE001 - a warning, never a refusal
            return without(f"whether the ROM library has a backup of this ECU is unknown: {exc}")
        if found is None:
            return without(f"the ROM library has no intact backup of an ECU reporting {ecu}")
        return {**found, "warnings": []}

    def eeprom_copy(self) -> bool | None:
        try:
            return self._eeprom_copy()
        except Exception:  # noqa: BLE001 - it could only have warned
            log.exception("could not check for a copy of the ECM's EEPROM")
            return None

    def warnings(self, backup: Mapping[str, Any]) -> list[str]:
        """What the operator reads before a flash. None of it refuses one."""
        found = list(backup["warnings"])
        if self.eeprom_copy() is False:
            found.append(
                "there is no copy of this ECM's EEPROM, which a ROM backup does not hold. If "
                "you may want one, read it first (POST /control/ecu/eeprom/read). This does "
                "not stop the flash."
            )
        return found

    def running(self) -> bool:
        thread = self._thread
        with self._lock:
            return self._state.get("status") == "running" or (
                thread is not None and thread.is_alive()
            )

    def state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def preconditions(self) -> list[dict[str, Any]]:
        """Every start precondition, each ``{id, ok, detail}``; all are evaluated.

        These are the flash's *own* conditions, plus ``write_gate``: what the
        engine-off, stationary and battery interlocks of
        :mod:`src.control.nonvolatile_write` would refuse right now. The gate
        checks them itself before the kernel upload and again during the write;
        the row is there so a refusal is read before one is provoked.
        """
        checks: list[dict[str, Any]] = []

        def check(name: str, problem: str | None, fine: str) -> None:
            checks.append({"id": name, "ok": problem is None, "detail": problem or fine})

        check("flash", "a flash is already running" if self.running() else None, "no flash running")

        config = self._flash_config
        if not config.available:
            check(
                "kernel",
                "config.ecu_flash names no kernel, so this install cannot flash",
                "",
            )
        else:
            check("kernel", self._kernel_problem(), f"{config.kernel_path} matches its pinned hash")

        try:
            recipe = self._recipe()
        except Exception as exc:  # noqa: BLE001 - reported as a refusal, never a 500
            recipe = None
            check("recipe", f"no usable flash recipe for this vehicle: {exc}", "")
        if recipe is not None:
            if config.transport not in recipe.transports:
                check(
                    "transport",
                    f"config.ecu_flash.transport is {config.transport!r}, which this vehicle's "
                    f"rom_flash.yaml does not allow (it allows {', '.join(recipe.transports)})",
                    "",
                )
            else:
                check("transport", None, f"{config.transport} (allowed by the recipe)")

        # The entry reads this file only once a flash is under way: on 2026-12-29
        # every row passed and the run then failed because it did not exist.
        try:
            ecm = self._kline_profile().ecm_address
        except Exception as exc:  # noqa: BLE001 - reported as a refusal, never a 500
            check("kline", f"the entry has no usable K-line facts for this vehicle: {exc}", "")
        else:
            check("kline", None, f"K-line facts loaded (ECM 0x{ecm:02X})")

        try:
            rom_map = self._rom_map()
            check(
                "calibration",
                self._calibration_problem(rom_map),
                f"the ROM map describes this ECU ({', '.join(rom_map.calibration_ids)})",
            )
            check(
                "rom_map",
                None
                if rom_map.map_selector is not None
                else "the rom_map declares no map_selector, so which calibration the ECM reads "
                "is unknown",
                "the map selector is declared",
            )
        except Exception as exc:  # noqa: BLE001
            check("rom_map", f"the ROM map is missing or invalid: {exc}", "")

        try:
            reading: VehicleReading | None = self._vehicle()
        except Exception as exc:  # noqa: BLE001
            reading = None
            check("vehicle_state", f"vehicle state could not be read: {exc}", "")
        if reading is not None:
            problem = None
            if reading.state != "ignition_only":
                rpm = "" if reading.rpm is None else f", rpm {reading.rpm:.0f}"
                problem = (
                    f"vehicle_state is {reading.state}{rpm}; a write needs key on, engine off "
                    "(ignition_only)"
                )
            check("vehicle_state", problem, "ignition_only (key on, engine off)")

        try:
            gate_problem = self._guard.pre_entry_problem(self._signals)
        except Exception as exc:  # noqa: BLE001 - a row, never a 500
            gate_problem = f"the write interlocks could not be read: {exc}"
        check(
            "write_gate",
            gate_problem,
            "engine off, stationary and battery all pass the write interlocks",
        )

        if self._wear is not None:
            # Which sectors a flash erases is not known until the live map
            # selector is read, so this row reports what the ledger already
            # knows and the plan's own sectors are checked in `_sequence`. An
            # exhausted sector here is still a refusal: every calibration flash
            # erases the block holding the checksum words, so a worn-out sector
            # on record is almost certainly in any plan.
            unreadable: str | None = None
            sectors: list[dict[str, Any]] = []
            try:
                sectors = self._wear.snapshot()["sectors"]
            except FlashWearUnreadableError as exc:
                unreadable = str(exc)
            spent = [s for s in sectors if s["exhausted"]]
            worn = [s for s in sectors if s["worn"] and not s["exhausted"]]
            if unreadable is not None:
                check("flash_wear", unreadable, "")
            elif spent:
                check(
                    "flash_wear",
                    "erase budget reached on "
                    + ", ".join(f"sector {s['index']} ({s['total']}/{s['budget']})" for s in spent),
                    "",
                )
            else:
                fine = "no erase cycles recorded yet"
                if worn:
                    fine = "worn but usable: " + ", ".join(
                        f"sector {s['index']} ({s['total']}/{s['budget']})" for s in worn
                    )
                elif sectors:
                    fine = ", ".join(
                        f"sector {s['index']} {s['total']}/{s['budget']}" for s in sectors
                    )
                check("flash_wear", None, fine)

        gate = tx_gate.snapshot()
        check(
            "passive",
            f"passive mode is armed (source {gate['source']})" if gate["enabled"] else None,
            "passive mode is off",
        )
        others = sorted(h for h in gate["ecm_session_claims"] if h not in (HOLDER, REPAIR_HOLDER))
        check(
            "ecm_session",
            f"the ECM session is held by {', '.join(others)}" if others else None,
            "the ECM session is free",
        )
        try:
            capture = self._capture_active()
        except Exception as exc:  # noqa: BLE001
            capture = f"capture state could not be read: {exc}"
        check("capture", capture, "no capture active")
        return checks

    def start(
        self,
        *,
        image_sha256: str,
        operator_confirmed_image_sha256: str,
        operator_confirmed_ecu: str,
        operation: FlashOperation = "active_calibration",
        stationary_attested_by: str = "",
        revision: str | None = None,
        notes: str = "",
        rehearsal: bool = False,
    ) -> dict[str, Any]:
        """Begin a flash, or raise :class:`FlashRefusedError` naming every cause.

        The ``operator_confirmed_*`` values are the operator restating, from the
        file and the ECU in front of them, what they mean to write and where --
        :mod:`src.control.nonvolatile_write` refuses unless they match exactly.
        They are never derived here from the other arguments, because then the
        confirmation would be this code agreeing with itself.

        ``operation`` says which plan to make, and the two are different
        operations rather than two settings of one:

        - ``active_calibration`` writes whichever region the ECM currently
          reads. The routine tuning flash, and the default, because it is the
          one that cannot change which program runs.
        - ``whole_image`` makes the module's flash equal the image, writing
          only the erase sectors that differ from it. This is how an UpRev
          tune goes onto the stock bench ECM, how that ECM goes back to stock,
          and how the truck would take a format of our own and return to UpRev.

        - ``repair`` finishes a write an earlier run left unverified, toward
          the image that run recorded. It exists because the alternative to a
          half-written module is not "no write" but "a module nothing can
          reach": see :meth:`_repair_plan`.

        A ``whole_image`` flash is never reached from a request for a
        calibration flash: it writes sectors the other one cannot, so it is
        asked for in its own words or not at all.

        ``stationary_attested_by`` is the operator stating, in their own words,
        that the vehicle is stationary with the key on. Only a repair may use
        it, and only while the module cannot answer OBD; the guard refuses it
        anywhere else.

        ``rehearsal`` runs the same request up to the first erase and stops: the
        entry, the kernel upload, the compare, the plan and every check the
        permission makes, then the restart. No permission is
        granted and no writer is built, so it cannot write. It ends in a restart,
        so it is refused while an earlier write is unverified, and for a repair.
        """
        refusals = [c for c in self.preconditions() if not c["ok"]]
        if operation == "repair":
            # A repair's evidence is checked by ``attest_before_entry``, which
            # these rows cannot stand in for: they all read the module being
            # repaired. Dropping them here is why the operation can run at all.
            refusals = [c for c in refusals if c["id"] not in REPAIR_IGNORES_PRECONDITIONS]
            if not stationary_attested_by.strip():
                refusals.append(
                    {
                        "id": "stationary_attested",
                        "ok": False,
                        "detail": "a repair needs the operator to state that the vehicle is "
                        "stationary with the key on; nothing can measure it while the module "
                        "is in the kernel",
                    }
                )
            if self._unverified_write.at_risk() == frozenset():
                refusals.append(
                    {
                        "id": "unverified_write",
                        "ok": False,
                        "detail": "no write is unverified, so there is nothing to repair. A "
                        "flash that writes something new is asked for as itself",
                    }
                )
        elif stationary_attested_by.strip():
            raise FlashRefusedError(
                "stationary_attested_by is only accepted by a repair; an ordinary write needs "
                "the module to answer OBD and show the vehicle is stationary"
            )
        if rehearsal and (operation == "repair" or self._unverified_write.at_risk() != frozenset()):
            refusals.append(
                {
                    "id": "rehearsal",
                    "ok": False,
                    "detail": "a rehearsal ends by restarting the ECM, which must not happen "
                    "while an earlier write is unverified; finish that with a repair first",
                }
            )
        if refusals:
            raise FlashRefusedError("; ".join(f"{c['id']}: {c['detail']}" for c in refusals))
        # A repair finishes a write that already replaced what a backup holds.
        backup: dict[str, Any] = {"sha256": None}
        warnings: list[str] = []
        if operation != "repair":
            backup = self.backup(image_sha256)
            warnings = self.warnings(backup)
        with self._lock:
            if self._state.get("status") == "running":
                raise FlashRefusedError("a flash is already running")
            self._phase_since = self._now()
            self._state = {
                "status": "running",
                "detail": "bringing the kernel up",
                "started_at": _now_iso(self._now()),
                "finished_at": None,
                "image_sha256": image_sha256,
                "phase": "bringup",
                "rehearsal": rehearsal,
                "backup_sha256": backup["sha256"],
                "warnings": warnings,
            }
        thread = threading.Thread(
            target=self._run,
            args=(
                image_sha256,
                operator_confirmed_image_sha256,
                operator_confirmed_ecu,
                operation,
                stationary_attested_by,
                revision,
                notes,
                rehearsal,
            ),
            name="ecu-flash",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return self.state()

    def wait(self, timeout: float | None = None) -> bool:
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    # -- internals ---------------------------------------------------------

    def _calibration_problem(self, rom_map: RomMap) -> str | None:
        """Why this ROM map does not describe the ECU on the bus, or ``None``.

        A map's table offsets, checksum range and map-slot base are facts about
        one *program*. Flashing through a map that does not describe the module
        in front of you writes the right bytes to the wrong places.

        This is not about the calibration *changing* -- that is what a flash is
        for, and the new revision is expected to differ. It is about the map
        being for a different ECU entirely: the bench ECM (1ZS02C) keeps its
        fuel targets in the block-8 cal copy, while the truck (1ZS44A00000)
        keeps them in a block-15 map slot, so the same map cannot be right for
        both. An ECU whose id the map does not list needs its own map, not a
        flash against this one.
        """
        try:
            live = self._ecu_calibration_id()
        except Exception as exc:  # noqa: BLE001
            return f"the ECU's calibration id could not be read: {exc}"
        if live is None:
            return (
                "the ECU has not reported a calibration id, so whether this ROM map describes "
                "it is unknown. Read it (service 0x21 local identifier 0x10) before flashing."
            )
        if live not in rom_map.calibration_ids:
            return (
                f"the ECU reports calibration {live!r}, which this ROM map does not describe "
                f"(it describes {', '.join(rom_map.calibration_ids)}). A map's table offsets, "
                "checksum range and map-slot base are facts about one program, so flashing "
                "through this map would write the right bytes to the wrong places. This ECU "
                "needs its own rom_map."
            )
        return None

    def _kernel_problem(self) -> str | None:
        """Why the configured kernel cannot be trusted, or ``None``.

        Checked before anything is sent, and again before the upload: a kernel
        that does not match its pinned sha256 is never run on an ECU.
        """
        config = self._flash_config
        if config.kernel_path is None or config.kernel_sha256 is None:
            return "config.ecu_flash names no kernel"
        try:
            data = self._read_kernel(config.kernel_path)
        except OSError as exc:
            return f"the kernel at {config.kernel_path} could not be read: {exc}"
        if not data:
            return f"the kernel at {config.kernel_path} is empty"
        actual = hashlib.sha256(data).hexdigest()
        if actual != config.kernel_sha256:
            return (
                f"the kernel at {config.kernel_path} is sha256 {actual}, not the pinned "
                f"{config.kernel_sha256}"
            )
        return None

    def _kernel_bytes(self) -> bytes:
        problem = self._kernel_problem()
        if problem is not None:
            raise FlashRefusedError(problem)
        assert self._flash_config.kernel_path is not None
        return self._read_kernel(self._flash_config.kernel_path)

    def _update(self, **fields: Any) -> None:
        """Change the state; a new ``phase`` charges the time since the last one
        to the phase that ended (``phase_seconds``)."""
        with self._lock:
            ending = self._state.get("phase")
            if ending is not None and fields.get("phase", ending) != ending:
                now = self._now()
                spent = dict(self._state.get("phase_seconds") or {})
                spent[ending] = round(spent.get(ending, 0.0) + now - self._phase_since, 1)
                self._state["phase_seconds"] = spent
                self._phase_since = now
            self._state.update(fields)

    def _emit(self, action: str, result: str, payload: dict[str, Any]) -> None:
        """Record one event, once.

        A failure here is logged, not raised: raised from :meth:`_run`'s ending it
        would leave the job "running" and the ECM claimed for good. The records
        that must exist before an erase are the guard's and the unverified-write
        marker, and those do raise.
        """
        try:
            if self._publish is not None:
                self._publish(action, result, payload)
            else:
                self._audit.record(action=action, result=result, payload=payload)
        except Exception:  # noqa: BLE001 - see above
            log.exception("could not record %s: %s", action, result)

    def _run(
        self,
        image_sha256: str,
        confirmed_sha: str,
        confirmed_ecu: str,
        operation: FlashOperation,
        stationary_attested_by: str,
        revision: str | None,
        notes: str,
        rehearsal: bool,
    ) -> None:
        started = self._now()
        progress = _Progress(at_risk=self._unverified_write.at_risk() != frozenset())
        outcome = FlashOutcome(False, "did not start")
        try:
            outcome = self._sequence(
                image_sha256,
                confirmed_sha,
                confirmed_ecu,
                operation,
                stationary_attested_by,
                revision,
                notes,
                progress,
                rehearsal=rehearsal,
            )
        except (
            FlashRefusedError,
            AuthorizationRefusedError,
            FlashWearExhaustedError,
            FlashWearUnreadableError,
            ef.KernelFlashError,
        ) as exc:
            outcome = self._stopped(progress, f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 - the sidecar must record any ending
            outcome = self._stopped(progress, f"unexpected {type(exc).__name__}: {exc}")
        finally:
            if progress.uncounted_erases:
                outcome = replace(
                    outcome,
                    detail=f"{outcome.detail}; {progress.uncounted_erases} erase(s) could not be "
                    f"counted ({progress.uncounted_cause})",
                )
            if progress.write_attempted:
                # Before polling can resume, so the next id is one read from what
                # is there now. The bench kept the replaced program's id after its
                # first flash (2026-12-29), and the next flash's map and
                # ``confirm_ecu`` both come from it.
                self._forget_calibration()
            if not progress.at_risk:
                tx_gate.end_repair()
                if progress.entry_started:  # a rehearsal and a refusal after entry too
                    self._ecm_restarted(_now_iso(self._now()))
            elif progress.entry_started:
                # Keep the ECM. Sectors are unverified, so the module is in the
                # kernel or holds a half-written calibration: OBD polling would
                # get nothing from it and would be talking over the repair that
                # is now owed. Claimed before the turn is let go, so there is no
                # gap to poll in. A run refused before entry changed nothing on
                # the module, so it neither takes the hold nor says it did.
                tx_gate.keep_for_repair()
                self._emit(
                    "ecu_flash.ecm_session_held",
                    "ok",
                    {
                        "reason": "sectors are unverified; a repair is owed",
                        "image_sha256": image_sha256,
                    },
                )
            if progress.turn is not None:
                progress.turn.release()
            self._finish(
                outcome, image_sha256, started, progress.engine_off_checked_at, rehearsal=rehearsal
            )

    def _take_the_ecm(
        self, progress: _Progress, *, stationary_attested_by: str = ""
    ) -> PreEntryEvidence:
        """Take the ECM, then the last full look at the vehicle.

        In that order and back to back. The turn stops CANary's own OBD
        polling, so the readings the gate needs fresh start to age from here;
        anything slow (the image, its checksums, the kernel's hash) is done
        before it.
        """
        try:
            # Never expires: a flash that hangs must not have polling start under it. It
            # does not queue either: whoever has the ECM came after the preconditions.
            progress.turn = tx_gate.take_turn(
                HOLDER,
                why="flashing the ECU",
                expected_seconds=EXPECTED_SECONDS,
                ttl_seconds=None,
                queue=False,
            )
        except tx_gate.EcmBusyError as exc:
            raise FlashRefusedError(str(exc)) from exc
        evidence = (
            self._guard.attest_before_entry(
                self._signals, stationary_attested_by=stationary_attested_by
            )
            if stationary_attested_by
            else self._guard.check_before_entry(self._signals)
        )
        progress.engine_off_checked_at = _now_iso(self._now())
        self._update(engine_off_checked_at=progress.engine_off_checked_at)
        return evidence

    @staticmethod
    def _kernel_answers(link: ef.KernelLink) -> bool:
        return any(ef.kernel_present(link) for _ in range(KERNEL_ANSWER_ATTEMPTS))

    @staticmethod
    def _restart(link: ef.KernelLink) -> bool:
        """Send the ECM its restart; ``False`` if the link could not carry it.

        Never raises. Both callers have something more important to report: the
        error that ended the run, or a flash that has already verified. A
        missing *answer* is normal and is ``reset_ecu``'s business; this covers
        the bus itself failing (python-can's errors are neither of the types
        ``reset_ecu`` expects).
        """
        try:
            ef.reset_ecu(link)
        except Exception:  # noqa: BLE001 - see above
            return False
        return True

    @staticmethod
    def _stopped(progress: _Progress, cause: str) -> FlashOutcome:
        """The outcome of a run an exception ended, from how far it got."""
        if progress.kernel_left_running and not progress.write_attempted:
            detail = (
                f"{cause}. This run wrote nothing, but an earlier flash was never verified, so "
                f"the ECM was not restarted. {KERNEL_LEFT_RUNNING_ADVICE}"
            )
        elif progress.kernel_left_running:
            detail = f"{cause}. {KERNEL_LEFT_RUNNING_ADVICE}"
        elif progress.write_attempted:
            detail = (
                f"{cause}. Every block had already been written and verified; if the ECM does "
                "not answer, cycle the key."
            )
        elif not progress.entry_started:
            detail = cause
        elif progress.reset:
            detail = (
                f"{cause}. Nothing was written, and the ECM was told to restart its own program; "
                "if it does not answer, cycle the key."
            )
        else:
            detail = f"{cause}. Nothing was written; if the ECM does not answer, cycle the key."
        return FlashOutcome(
            False,
            detail,
            blocks=progress.blocks,
            verified=progress.verified,
            reset=progress.reset,
            kernel_left_running=progress.kernel_left_running,
        )

    def _finish(
        self,
        outcome: FlashOutcome,
        image_sha256: str,
        started: float,
        engine_off_checked_at: str | None,
        *,
        rehearsal: bool,
    ) -> None:
        self._update(phase="done")
        state = self.state()
        finished = self._now()
        record = {
            "ok": outcome.ok,
            # A rehearsal's ``blocks`` are what a flash would write.
            "rehearsal": rehearsal,
            "detail": outcome.detail,
            "image_sha256": image_sha256,
            "blocks": list(outcome.blocks),
            "verified": list(outcome.verified),
            "reset": outcome.reset,
            "kernel_left_running": outcome.kernel_left_running,
            "engine_off_checked_at": engine_off_checked_at,
            "started_at": _now_iso(started),
            "finished_at": _now_iso(finished),
            "seconds": round(finished - started, 1),
            "phase_seconds": state.get("phase_seconds", {}),
            "backup_sha256": state.get("backup_sha256"),
            "warnings": state.get("warnings", []),
        }
        self._update(
            status="ok" if outcome.ok else "failed",
            detail=outcome.detail,
            finished_at=record["finished_at"],
            kernel_left_running=outcome.kernel_left_running,
            blocks=list(outcome.blocks),
            verified=list(outcome.verified),
        )
        self._write_sidecar(record, started)
        self._emit("ecu_flash.finish", "ok" if outcome.ok else "failed", record)

    def _write_sidecar(self, record: Mapping[str, Any], started: float) -> None:
        stamp = datetime.fromtimestamp(started, UTC).strftime("%Y%m%dT%H%M%SZ")
        path = self._sidecar_dir / f"flash-{stamp}.json"
        try:
            atomic_write_text(path, json.dumps(jsonable(dict(record)), indent=2) + "\n", mkdir=True)
        except OSError:
            # A sidecar that cannot be written must not change what happened on
            # the ECU; the audit log already carries the same record.
            pass

    def _repair_target(self, requested: str) -> str:
        """The image a repair must finish writing: the record's, not the request's.

        The marker names the image the failed write was writing, so a repair
        has a target without anyone choosing one. The request must still agree
        with it -- a repair toward some *other* image is a conversion wearing a
        repair's permissions, and would write sectors the failed run never
        touched.

        When the marker cannot be read, the sector list is lost too and so is
        this, and then the operator has to name the image. That path is open on
        purpose: a corrupt marker is exactly the case where a module is most
        likely to be stuck. It is not a lax path, though -- the image is still
        fetched from the library, still has to match its own sha, and still
        faces every checksum, layout and protected-sector refusal.
        """
        recorded = self._unverified_write.target()
        if recorded is None:
            if not requested:
                raise FlashRefusedError(
                    "the unverified-write marker does not say which image was being written, so "
                    "a repair has to be told which image to finish writing"
                )
            return requested
        if requested and requested != recorded:
            raise FlashRefusedError(
                f"the unverified write was writing {recorded}, but this request names "
                f"{requested}. A repair finishes the write that failed; writing a different "
                "image is a flash of its own, asked for as itself"
            )
        return recorded

    def _repair_map(self, image: bytes, *, named_by_hand: bool) -> RomMap:
        """The map to repair through: the one that describes the image.

        An image named by hand, because the record of the failed write is
        unreadable, has to be described by some map. The recorded one passed
        the ordinary checks when its write began, so it falls back to the map
        that write would have used rather than being refused part-written.
        """
        described = self._map_for_image(image)
        if described is not None:
            return described
        if named_by_hand:
            raise FlashRefusedError(
                "no ROM map on this install describes this image's calibration, so whether it "
                "belongs on this ECU is unknown. The record of the failed write is unreadable "
                "too, so nothing else vouches for it; refusing before any erase"
            )
        return self._rom_map()

    def _repair_plan(
        self,
        link: ef.KernelLink,
        compare: ef.FlashCompare,
        recipe: FlashRecipe,
        rom_map: RomMap,
        image: bytes,
        *,
        named_by_hand: bool,
    ) -> tuple[list[ef.FlashSector], IntentVerdict, tuple[int, ...], str | None]:
        """Compare the whole flash and plan what the failed write did not finish.

        The third value is the erase sectors that also differ from the image
        but were never the failed write's (:meth:`UnverifiedWrite.repair_scope`).
        They are left alone and named in the outcome. The fourth is the sha256 of
        the stored return image, when one was kept.

        The compare covers everything, not only the sectors the marker lists:
        when the marker is unreadable there is no list at all, and when there is
        one the operator should still hear what lies outside it.

        The module's flash is read out and kept only when the record is
        unreadable. Then the plan is the whole flash toward an image a person
        named, so it can replace program sectors the failed write never touched.
        Otherwise the plan stays inside sectors that were already given up.

        An unclassified *module* is expected rather than refused: a write that
        died in the sector holding the map selector leaves exactly that, and
        writing a known image over it is the repair. An unclassified *image* is
        refused, as it is everywhere else.
        """
        self._update(phase="plan", detail="comparing the flash with the image")
        intent = self._intent(link, rom_map, image)
        if not intent.image.known:
            raise FlashRefusedError(intent.detail)
        difference = ef.flash_difference(rom_map=rom_map, image=image, holds=compare.holds)
        self._update(phase="plan", detail=f"{intent.intent}: {intent.detail}")
        scope = self._unverified_write.repair_scope()
        left_alone = () if scope is None else tuple(sorted(difference.sectors - scope))
        if difference.equal if scope is None else not difference.sectors & scope:
            # Nothing the failed run wrote is wrong: it wrote all of it and
            # only failed to prove so. This compare is that proof.
            self._update(phase="plan", detail="the failed write had written all of it")
            return [], intent, left_alone, None
        plan = ef.plan_image_equality(
            rom_map=rom_map,
            image=image,
            difference=difference,
            protected=recipe.protect.erase_sectors,
            only=scope,
        )
        return_sha = self._keep_return_image(link, rom_map) if named_by_hand else None
        return plan, intent, left_alone, return_sha

    @staticmethod
    def _intent(link: ef.KernelLink, rom_map: RomMap, image: bytes) -> IntentVerdict:
        """What writing ``image`` would be, from the module's own selector word."""
        target = image_format(image, rom_map)
        selector = rom_map.map_selector
        assert selector is not None  # image_format refuses a map without one
        pointer = ef.read_pointer_be32(link, selector.offset)
        return classify_intent(
            ecu=classify_pointer(pointer, selector, source="kernel"), image=target
        )

    def _keep_return_image(self, link: ef.KernelLink, rom_map: RomMap) -> str:
        """Read the module's flash out and store it; its sha256. Refuses if it cannot."""
        if self._store_image is None:
            raise FlashRefusedError(
                "nothing records what the failed write owned, so this repair first keeps the "
                "module's flash as the way back, and this job was built without a ROM library "
                "to store it in"
            )
        size = rom_map.image_size
        self._update(phase="read", detail=f"reading all {size:,} bytes out as the way back")
        current = ef.read_region(link, 0, size)
        return_sha = hashlib.sha256(current).hexdigest()
        try:
            stored = self._store_image(current)
        except Exception as exc:  # noqa: BLE001 - a refusal, never a half-done conversion
            raise FlashRefusedError(
                f"the module's current flash could not be stored as the way back ({exc}), so "
                "this write would not be reversible; refusing before any erase"
            ) from exc
        if stored != return_sha:
            raise FlashRefusedError(
                f"the return image stored as {stored}, not {return_sha}: the way back is not "
                "the bytes that were read"
            )
        return return_sha

    def _whole_image_plan(
        self,
        link: ef.KernelLink,
        compare: ef.FlashCompare,
        recipe: FlashRecipe,
        rom_map: RomMap,
        image: bytes,
        progress: _Progress,
    ) -> tuple[list[ef.FlashSector], IntentVerdict]:
        """Compare the module's whole flash with the image, and plan the difference.

        Live, every sector: a stored backup says what the module held once, and
        a plan made from it would write the wrong sectors if anything had
        changed since -- or miss that the image differs in boot.
        """
        self._update(phase="plan", detail="comparing the flash with the image")
        intent = self._intent(link, rom_map, image)
        self._update(phase="plan", detail=f"{intent.intent}: {intent.detail}")
        # An unclassified state never gets a write, with one exception: a write
        # that died in the sector holding the selector leaves the ECU reading as
        # unclassified, and writing a known image over it is the repair.
        repairing = progress.at_risk and intent.image.known
        if intent.intent == "unclassified" and not repairing:
            raise FlashRefusedError(intent.detail)
        difference = ef.flash_difference(rom_map=rom_map, image=image, holds=compare.holds)
        if progress.at_risk and difference.equal:
            # An earlier run wrote all of it and only failed to verify it. This
            # compare is that proof, so the ECM may have its restart; the plan
            # below still refuses, because there is nothing left to write.
            progress.at_risk = not self._unverified_write.verified((), whole_flash=True)
        plan = ef.plan_image_equality(
            rom_map=rom_map,
            image=image,
            difference=difference,
            protected=recipe.protect.erase_sectors,
        )
        return plan, intent

    def _sequence(
        self,
        image_sha256: str,
        confirmed_sha: str,
        confirmed_ecu: str,
        operation: FlashOperation,
        stationary_attested_by: str,
        revision: str | None,
        notes: str,
        progress: _Progress,
        *,
        rehearsal: bool,
    ) -> FlashOutcome:
        repairing = operation == "repair"
        recipe = self._recipe()
        named_by_hand = self._unverified_write.target() is None
        if repairing:
            image_sha256 = self._repair_target(image_sha256)
        image = self._image_for(image_sha256)
        actual = hashlib.sha256(image).hexdigest()
        if actual != image_sha256:
            raise FlashRefusedError(
                f"the library returned an image whose sha256 is {actual}, not {image_sha256}"
            )
        if repairing:
            rom_map = self._repair_map(image, named_by_hand=named_by_hand)
        else:
            rom_map = self._rom_map()
            problem = self._calibration_problem(rom_map)
            if problem is not None:
                raise FlashRefusedError(problem)
        if repairing:
            # The module cannot be asked: a half-erased calibration reports no
            # id, and that is the state a repair exists for. So the identity
            # confirmed is the one the image carries -- what the module *will*
            # hold once the repair finishes -- and it is read from the bytes
            # rather than from the request, so the confirmation is still of
            # something this code did not choose.
            live_ecu = read_calibration_id(image, rom_map)
            if live_ecu is None:
                raise FlashRefusedError(
                    "this image carries no calibration id at the offset the ROM map declares, so "
                    "a repair toward it has nothing for the operator to confirm the target by"
                )
        else:
            # What the module itself reports, so the operator's ``confirm_ecu``
            # is compared against the ECU and never against itself.
            live_ecu = self._ecu_calibration_id()
            if live_ecu is None:
                raise FlashRefusedError("the ECU's calibration id is no longer known")
        checksum = checksum_verdict(image, rom_map.checksums)
        if not checksum["ok"]:
            raise FlashRefusedError(
                f"the image's own checksum words do not hold ({checksum['reason']}), so the ECM "
                "would be left with a calibration that fails its self-check"
            )
        # Everything the request alone can get wrong is asked before the entry.
        # The plan and the permission check it again, but by then the kernel is up.
        check_operator_confirmation(
            image_sha256=image_sha256,
            confirmed_image_sha256=confirmed_sha,
            ecu=live_ecu,
            confirmed_ecu=confirmed_ecu,
        )
        if operation != "active_calibration":
            layout = image_format(image, rom_map)
            if not layout.known:
                raise FlashRefusedError(
                    "the image reads a selector that is no layout this map knows "
                    f"({layout.known_values}), so what writing it would change is unknown"
                )
        kernel_bytes = self._kernel_bytes()

        # --- read-only, before any permission exists -----------------------
        evidence = self._take_the_ecm(progress, stationary_attested_by=stationary_attested_by)
        self._update(phase="bringup", detail="K-line entry and kernel upload")
        progress.entry_started = True
        link = self._bring_up(self._flash_config.transport, kernel_bytes)
        try:
            left_alone: tuple[int, ...] = ()
            return_sha: str | None = None
            intent: IntentVerdict | None = None
            compare = ef.FlashCompare(link, prove_at=rom_map.checksums.sum_offset)
            if repairing:
                plan, intent, left_alone, return_sha = self._repair_plan(
                    link, compare, recipe, rom_map, image, named_by_hand=named_by_hand
                )
                if not plan:
                    # Every sector the failed write owned already equals the
                    # image, so the only thing left is the record saying
                    # otherwise -- and the tune history, which that run never
                    # got as far as.
                    progress.at_risk = not self._unverified_write.verified((), whole_flash=True)
                    progress.reset = self._restart(link)
                    self._record(image_sha256, live_ecu, live_ecu, revision, notes, counted=True)
                    return FlashOutcome(
                        True,
                        "every sector the failed write owned already equals the image: it had "
                        "written all of them and only failed to verify them. Nothing was erased"
                        + _left_alone_note(left_alone)
                        + (
                            ""
                            if progress.reset
                            else "; the restart could not be sent, so cycle the key"
                        ),
                        reset=progress.reset,
                    )
            elif operation == "whole_image":
                plan, intent = self._whole_image_plan(
                    link, compare, recipe, rom_map, image, progress
                )
            else:
                self._update(phase="plan", detail="resolving the live calibration")
                plan = ef.resolve_flash_plan(link, rom_map=rom_map, image=image)
            blocks = progress.blocks = tuple(sector.index for sector in plan)
            self._update(blocks=list(blocks))
            noted = self.state()
            self._emit(
                "ecu_flash.preflight",
                "ok",
                {
                    "image_sha256": image_sha256,
                    "blocks": list(blocks),
                    "transport": link.kind,
                    "operation": operation,
                    "rehearsal": rehearsal,
                    "intent": None if intent is None else intent.as_dict(),
                    "return_image_sha256": return_sha,
                    "backup_sha256": noted.get("backup_sha256"),
                    "warnings": noted.get("warnings", []),
                    "left_alone": list(left_alone),
                },
            )

            # The erase-cycle budget is checked here, with the plan known and
            # before any permission exists: an exhausted sector is a refusal,
            # never a flash that stops half way.
            overrun: list[int] = []
            if self._wear is not None:
                if repairing:
                    # A worn sector is a risk; a module left half-written is a
                    # certainty, and refusing here would make an exhausted
                    # sector permanent (operator decision, 2026-12-29). The
                    # overrun is recorded and named in the outcome instead, and
                    # only for the sectors this repair actually needs.
                    # A ledger that cannot be read is the same choice: the
                    # erases below go uncounted, and the outcome says so.
                    try:
                        overrun = self._wear.exhausted(list(blocks))
                    except FlashWearUnreadableError as exc:
                        log.warning("repairing without a wear count: %s", exc)
                    if overrun:
                        self._emit(
                            "ecu_flash.wear_overrun",
                            "ok",
                            {"blocks": overrun, "operation": operation},
                        )
                        self._update(
                            phase="plan",
                            detail=f"blocks {tuple(overrun)} are past their erase budget; "
                            "repairing anyway",
                        )
                else:
                    self._wear.check(list(blocks))

            # --- the authorized window ------------------------------------
            request = NonvolatileWriteRequest(
                image_sha256=image_sha256,
                ecu=live_ecu,
                operator_confirmed_image_sha256=confirmed_sha,
                operator_confirmed_ecu=confirmed_ecu,
                read_signals=self._signals,
                kernel_window=KernelWindow(
                    evidence=evidence, kernel_answers=lambda: self._kernel_answers(link)
                ),
                repair=repairing,
            )
            if rehearsal:
                age = self._guard.rehearse(request)
                progress.reset = self._restart(link)
                restart = "" if progress.reset else "; the restart could not be sent, cycle the key"
                return FlashOutcome(
                    True,
                    "rehearsal: every step before the first erase passed and nothing was written. "
                    f"A flash would write blocks {blocks}, starting {age:.0f} s after the "
                    f"engine-off check{restart}",
                    blocks=blocks,
                    reset=progress.reset,
                )
            authorization = self._guard.authorize(request)

            self._update(phase="write", detail=f"erasing and programming blocks {blocks}")
            # Wrapped so any failure from here knows whether a write was actually
            # attempted. ``execute_authorized_blocks`` re-checks the interlocks
            # before the first block and between blocks, and a refusal there has
            # touched nothing -- which needs the opposite advice to "a write began
            # and its result is unknown".
            writer = _AttemptWatcher(
                ef.FlashWriter(
                    link, rom_map=rom_map, page_size=recipe.target.page_size, compare=compare
                ),
                progress,
                lambda: self._unverified_write.mark(
                    blocks,
                    image_sha256=image_sha256,
                    at=_now_iso(self._now()),
                    whole_flash=operation == "whole_image",
                ),
                None
                if self._wear is None
                else (lambda index: self._wear.record_erase(index, image_sha256=image_sha256)),  # type: ignore[union-attr]
            )
            try:
                execute_authorized_blocks(
                    authorization,
                    image_sha256=image_sha256,
                    ecu=live_ecu,
                    blocks=plan,
                    write_block=writer,
                )
            except Exception as exc:  # noqa: BLE001 - see below
                # Every type, not only the flasher's own: a K-line timeout, a
                # CAN send error or a ledger that cannot be written, once a
                # write was attempted, all leave the same unknown calibration.
                if not progress.write_attempted:
                    raise  # nothing was written: the ordinary refusal path
                return self._unverified(
                    image_sha256, blocks, f"{type(exc).__name__} while writing: {exc}"
                )

            # --- the whole of what was promised, once more -----------------
            # Every sector, not only the written ones, when the promise was that
            # the flash equals the image.
            whole = operation == "whole_image"
            self._update(phase="verify", detail="comparing the flash with the image")
            try:
                left = ef.flash_difference(
                    rom_map=rom_map,
                    image=image,
                    holds=compare.holds,
                    only=None if whole else blocks,
                )
            except Exception as exc:  # noqa: BLE001 - unread is unverified, whatever the cause
                return self._unverified(
                    image_sha256,
                    blocks,
                    f"blocks {blocks} could not be verified after writing "
                    f"({type(exc).__name__}: {exc})",
                )
            progress.verified = tuple(i for i in blocks if i not in left.sectors)
            if not left.equal:
                return self._unverified(
                    image_sha256,
                    blocks,
                    f"erase sectors {tuple(sorted(left.sectors))} do not match the image after "
                    "writing",
                    verified=progress.verified,
                )

            # The flash matches. The ECM may be restarted only if that also
            # covers whatever an earlier failed run left behind. A repair clears
            # it too: it planned from a compare of the whole flash, so every
            # sector on the record was either written just now or already equal
            # to the image.
            progress.at_risk = not self._unverified_write.verified(
                blocks, whole_flash=operation in ("whole_image", "repair")
            )
            if progress.at_risk:
                return self._unverified(
                    image_sha256,
                    blocks,
                    f"blocks {blocks} verified, but an earlier flash left other sectors unverified",
                    verified=progress.verified,
                )
            progress.reset = self._restart(link)
            self._record(
                image_sha256,
                live_ecu,
                read_calibration_id(image, rom_map),
                revision,
                notes,
                counted=not progress.uncounted_erases,
            )
            return FlashOutcome(
                True,
                f"blocks {blocks} written; "
                + ("the whole flash matches" if whole else "they match")
                + " the image"
                + (
                    ""
                    if return_sha is None
                    else f"; the flash it replaced is in the library as {return_sha}"
                )
                + (
                    ""
                    if not overrun
                    else f"; blocks {tuple(overrun)} were erased past their budget to finish "
                    "a repair, and the ledger records it"
                )
                + _left_alone_note(left_alone)
                + ("" if progress.reset else "; the restart could not be sent, so cycle the key"),
                blocks=blocks,
                verified=progress.verified,
                reset=progress.reset,
            )
        finally:
            if not (progress.write_attempted or progress.at_risk or progress.reset):
                # Refused, or failed, with flash untouched: give the ECM its own
                # program back rather than leave it in the kernel.
                progress.reset = self._restart(link)
            link.close()

    def _unverified(
        self,
        image_sha256: str,
        blocks: tuple[int, ...],
        cause: str,
        verified: tuple[int, ...] = (),
    ) -> FlashOutcome:
        """A write was attempted and the calibration is not known good.

        The kernel is deliberately left running: it is the only thing that can
        re-flash the block, and a reset now could boot a half-written
        calibration, which is unrecoverable on a unit with no boot-mode
        recovery. The operator re-flashes a known image through the running
        kernel, and only then resets.
        """
        detail = f"{cause}. {KERNEL_LEFT_RUNNING_ADVICE}"
        self._emit(
            "ecu_flash.verify",
            "failed",
            {
                "image_sha256": image_sha256,
                "blocks": list(blocks),
                "verified": list(verified),
                "cause": cause,
                "kernel_left_running": True,
            },
        )
        return FlashOutcome(
            False, detail, blocks=blocks, verified=verified, kernel_left_running=True
        )

    def _record(
        self,
        image_sha256: str,
        ecu: str,
        calibration_id: str | None,
        revision: str | None,
        notes: str,
        *,
        counted: bool,
    ) -> None:
        """Record the new calibration in the revision history, named or not: the newest
        entry is what every later log is taken to have run.

        ``calibration_id`` is the written image's own. The id the daemon holds
        was read before the flash, so after a conversion it names the program
        that was just replaced.

        ``counted`` is whether the wear ledger saw this flash's erases. When it
        did not, the ledger is not told about the revision either, so the next
        start counts the flash from the history.
        """
        if self._record_revision is None:
            return
        try:
            revision = revision or self._image_name(image_sha256)
            recorded = self._record_revision(
                TuneRevision(
                    revision=revision,
                    calibration_id=calibration_id,
                    flashed_at=datetime.fromtimestamp(self._now(), UTC),
                    flashed_at_precision="exact",
                    image_sha256=image_sha256,
                    notes=notes,
                )
            )
            if self._wear is not None and counted:
                self._wear.note_revision(recorded)
        except Exception as exc:  # noqa: BLE001 - the flash itself succeeded
            self._emit(
                "ecu_flash.record",
                "failed",
                {"image_sha256": image_sha256, "ecu": ecu, "revision": revision, "error": str(exc)},
            )


def flash_attempts(sidecar_dir: Path) -> list[dict[str, Any]]:
    """The records of past attempts in ``sidecar_dir``, newest first."""
    attempts: list[dict[str, Any]] = []
    for path in sorted(sidecar_dir.glob("flash-*.json"), reverse=True):
        try:
            attempts.append(json.loads(path.read_text()))
        except (OSError, ValueError):
            attempts.append({"ok": False, "detail": f"unreadable sidecar {path.name}"})
    return attempts


__all__ = [
    "HOLDER",
    "REPAIR_HOLDER",
    "EcuFlashJob",
    "FlashOutcome",
    "FlashRefusedError",
    "UnverifiedWrite",
    "flash_attempts",
]
