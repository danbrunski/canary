"""Read the ECM's EEPROM and keep the copy (W14.A3, C1, C2).

One read at a time, on a thread of its own, about 7 seconds. The chip is read twice and the
copy kept only if both reads agree. Then, back in the ECM's normal session, the values it
also answers in Mode 09 are asked for and compared. Those checks are stored with the copy:
a failed one says something about the copy, it does not refuse it.

It starts only with the key on and the engine off, and never while a capture, a flash, a
backup or another tester has the ECM (:mod:`src.control.ecm_read_guard`).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

import can
import yaml

from src.analysis.eeprom import (
    EepromRecipe,
    check_monitor_counters,
    check_stored_twice,
    check_vin,
    load_eeprom_recipe,
    stored_vin,
)
from src.collection.vin_read import VIN_INFO_TYPE
from src.control.ecm_read_guard import EcmReadGuard, VehicleReading, precondition
from src.control.eeprom_read import HOLDER, EepromLink, EepromReadError, eeprom_session
from src.control.eeprom_store import EepromStore
from src.vehicle.platforms import VehicleDataFile
from src.vehicle.vin import normalize_vin

log = logging.getLogger(__name__)

IN_USE_INFO_TYPE = 0x08
#: How often a read looks at the vehicle and the captures again.
RECHECK_SECONDS = 0.5
#: Listen this long for another tester on CAN before sending.
LISTEN_SECONDS = 0.5
#: On a daemon shutdown, how long to wait for the read to hand the ECM back.
SHUTDOWN_JOIN_SECONDS = 5.0

JobState = Literal["idle", "refused", "running", "done", "failed"]


class EepromReadRefusedError(RuntimeError):
    """The read did not start; the message names every reason."""


def _idle() -> dict[str, Any]:
    return {
        "state": "idle",
        "reason": None,
        "phase": None,
        "bytes": 0,
        "bytes_total": 0,
        "started_at": None,
        "ended_at": None,
        "copy_id": None,
    }


class EepromJob:
    """``recipe_file`` finds the vehicle's ``rom_eeprom.yaml`` or raises
    ``FileNotFoundError``; ``capture_active`` names a running capture; ``vehicle_vin`` is the
    profile's, only ever compared."""

    def __init__(
        self,
        *,
        recipe_file: Callable[[], VehicleDataFile],
        store: EepromStore,
        open_bus: Callable[[], can.BusABC],
        vehicle: Callable[[], VehicleReading],
        capture_active: Callable[[], str | None],
        ecu_calibration_id: Callable[[], str | None],
        vehicle_vin: Callable[[], str | None],
        obd_source: str = "canable",
        publish: Callable[[str, str, dict[str, Any]], None] = lambda _a, _r, _p: None,
        listen_seconds: float = LISTEN_SECONDS,
        recheck_seconds: float = RECHECK_SECONDS,
    ) -> None:
        self._recipe_file = recipe_file
        self.store = store
        self._open_bus = open_bus
        self._ecu_calibration_id = ecu_calibration_id
        self._vehicle_vin = vehicle_vin
        self._publish = publish
        self._listen_seconds = listen_seconds
        self._recheck_seconds = recheck_seconds
        self._guard = EcmReadGuard(
            holders=frozenset({HOLDER}),
            vehicle=vehicle,
            capture_active=capture_active,
            obd_source=obd_source,
            pause="the read pauses all polling for about 7 seconds",
        )
        self._lock = threading.Lock()
        self._state = _idle()
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()

    # -- what is known -------------------------------------------------------

    def recipe(self) -> EepromRecipe:
        """This vehicle's. ``FileNotFoundError`` when it has none."""
        return load_eeprom_recipe(self._recipe_file().path)

    def state(self) -> dict[str, Any]:
        with self._lock:
            state = dict(self._state)
        if state["state"] == "running":
            return state | {
                "preconditions": None,
                "can_start": False,
                "blocked_by": "an EEPROM read is running",
            }
        checks = self.preconditions()
        blocked = [c["detail"] for c in checks if not c["ok"]]
        return state | {
            "preconditions": checks,
            "can_start": not blocked,
            "blocked_by": "; ".join(blocked) or None,
        }

    def preconditions(self) -> list[dict[str, Any]]:
        problem, fine = None, ""
        try:
            source = self._recipe_file()
            fine = f"{source}: {load_eeprom_recipe(source.path).read.size:,} bytes"
        except FileNotFoundError as exc:
            problem = f"CANary does not know how to read this vehicle's EEPROM: {exc}"
        except (ValueError, yaml.YAMLError) as exc:
            problem = f"the EEPROM recipe or its platform is invalid: {exc}"
        return [precondition("recipe", problem, fine), *self._guard.preconditions()]

    def has_copy(self) -> bool | None:
        """Whether a copy that may be this ECM's is kept; ``None`` where none can be read."""
        try:
            self.recipe()
        except (FileNotFoundError, ValueError, yaml.YAMLError):
            return None
        return any(copy["this_vehicle"] is not False for copy in self.store.entries())

    # -- a read --------------------------------------------------------------

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._stopping.is_set():
                raise EepromReadRefusedError("the daemon is shutting down")
            if self._state["state"] == "running":
                raise EepromReadRefusedError("an EEPROM read is running")
            failed = [c["detail"] for c in self.preconditions() if not c["ok"]]
            if failed:
                reason = "; ".join(failed)
                self._state = {**_idle(), "state": "refused", "reason": reason}
                raise EepromReadRefusedError(reason)
            recipe = self.recipe()
            self._state = {
                **_idle(),
                "state": "running",
                "phase": "starting",
                "bytes_total": 2 * recipe.read.size,
                "started_at": _now().isoformat(),
            }
            self._thread = threading.Thread(
                target=self._run, args=(recipe,), name="eeprom-read", daemon=True
            )
            self._thread.start()
        return self.state()

    def start_after_backup(self) -> None:
        """The copy a ROM backup saves too, which its image does not hold. What stopped it is
        in :meth:`state`; where this vehicle's EEPROM can't be read there is nothing to say."""
        if self.has_copy() is None:
            return
        try:
            self.start()
        except EepromReadRefusedError as exc:
            log.warning("no EEPROM copy after the ROM backup: %s", exc)

    def wait(self, timeout: float | None = None) -> bool:
        """Wait for a running read. True when none is left."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return thread is None or not thread.is_alive()

    def shutdown(self, timeout: float = SHUTDOWN_JOIN_SECONDS) -> bool:
        """End a running read, so the ECM gets its normal session back."""
        self._stopping.set()
        return self.wait(timeout)

    def _update(self, **fields: Any) -> None:
        with self._lock:
            self._state.update(fields)

    def _run(self, recipe: EepromRecipe) -> None:
        started = time.monotonic()
        state: JobState = "failed"
        reason: str | None = None
        entry: dict[str, Any] | None = None
        try:
            data, checks = self._read(recipe, started)
            self._update(phase="storing")
            entry = self.store.add(
                data,
                read_at=_now(),
                about={
                    "calibration_id": self._ecu_calibration_id(),
                    "this_vehicle": self._is_this_vehicles(data, recipe),
                    "checks": checks,
                },
            )
            state = "done"
        except EepromReadError as exc:
            reason = str(exc)
        except Exception as exc:  # noqa: BLE001 - a thread's error is only ever seen here
            log.exception("the EEPROM read failed")
            reason = f"unexpected error: {type(exc).__name__}: {exc}"
        copy_id = None if entry is None else entry["id"]
        self._update(
            state=state, reason=reason, phase=None, ended_at=_now().isoformat(), copy_id=copy_id
        )
        summary = {"reason": reason, "copy_id": copy_id, "seconds": time.monotonic() - started}
        if entry is not None:
            summary["checks"] = {check["id"]: check["status"] for check in entry["checks"]}
        self._publish("eeprom.read", state, summary)

    def _read(self, recipe: EepromRecipe, started: float) -> tuple[bytes, list[dict[str, Any]]]:
        next_look = started

        def problem(foreign_can: int | None) -> str | None:
            nonlocal next_look
            if self._stopping.is_set():
                return "the daemon is shutting down"
            look = time.monotonic() >= next_look
            if look:
                next_look = time.monotonic() + self._recheck_seconds
            return self._guard.midread_problem(
                since=started, foreign_can=foreign_can, check_vehicle=look
            )

        with eeprom_session(
            recipe,
            open_bus=self._open_bus,
            problem=problem,
            listen_seconds=self._listen_seconds,
            wait=self._stopping.wait,
        ) as link:
            size = recipe.read.size
            self._update(phase="reading")
            first = link.read_chip(lambda done: self._update(bytes=done))
            self._update(phase="reading again")
            second = link.read_chip(lambda done: self._update(bytes=size + done))
            if first != second:
                at = [k for k in range(size) if first[k] != second[k]]
                raise EepromReadError(
                    f"the two reads differ in {len(at)} bytes, the first at 0x{at[0]:03X}; "
                    "nothing was kept"
                )
            self._update(phase="checking")
            return first, self._checks(link, first, recipe)

    @staticmethod
    def _checks(link: EepromLink, data: bytes, recipe: EepromRecipe) -> list[dict[str, Any]]:
        def ask(info_type: int) -> tuple[bytes | None, str]:
            if not normal:
                return None, "the ECM did not acknowledge its normal session, so it was not asked"
            return link.vehicle_information(info_type)

        normal = link.leave()
        return [
            check_stored_twice(data, recipe),
            check_monitor_counters(data, recipe, *ask(IN_USE_INFO_TYPE)),
            check_vin(data, recipe, *ask(VIN_INFO_TYPE)),
        ]

    def _is_this_vehicles(self, data: bytes, recipe: EepromRecipe) -> bool | None:
        """Whether the chip's VIN is the profile's; ``None`` when either is missing."""
        stored, own = stored_vin(data, recipe), normalize_vin(self._vehicle_vin() or "")
        return stored == own if stored and own else None


def _now() -> datetime:
    return datetime.now(UTC)


__all__ = ["EepromJob", "EepromReadRefusedError"]
