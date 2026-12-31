"""When CANary may hold the ECM for a read, and when it must stop.

A read that needs a diagnostic session (the flash backup, the EEPROM) stops all other
polling, so both ask the same questions before and during it: is the key on with the
engine off, would an engine start be seen, does anything else have the ECM, is a capture
running. :class:`EcmReadGuard` answers them, each with its reason in words.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src.collection import tx_gate
from src.vehicle_state import engine_running_evidence

#: A tester heard on K-line this recently refuses the start.
FOREIGN_TESTER_QUIET_SECONDS = 120.0


@dataclass(frozen=True)
class VehicleReading:
    """What a read needs from the vehicle-state derivation, adapted by the caller.

    ``broadcast_rpm`` is the only engine-start evidence while OBD polling is
    paused for the read: fresh broadcast engine speed, or ``None`` when it is
    absent or stale (``watch_unavailable`` then says why, when known).
    ``obd_freshness_seconds`` is the age of the newest OBD observation; a
    value younger than the time since release proves polling resumed.
    """

    state: str
    rpm: float | None = None
    broadcast_rpm: float | None = None
    obd_freshness_seconds: float | None = None
    watch_unavailable: str | None = None


def precondition(name: str, problem: str | None, fine: str) -> dict[str, Any]:
    """One start precondition as the jobs report it."""
    return {"id": name, "ok": problem is None, "detail": problem or fine}


class EcmReadGuard:
    """The checks for one job's reads.

    ``holders`` are the job's own turns on the ECM, which do not count against it. ``pause`` says
    what the read costs, for the refusal while a capture runs.
    """

    def __init__(
        self,
        *,
        holders: frozenset[tx_gate.EcmSessionHolder],
        vehicle: Callable[[], VehicleReading],
        capture_active: Callable[[], str | None],
        obd_source: str,
        pause: str,
    ) -> None:
        self._holders = holders
        self._vehicle = vehicle
        self._capture_active = capture_active
        self._obd_source = obd_source
        self._pause = pause

    def preconditions(self) -> list[dict[str, Any]]:
        """Every check before a start, each ``{id, ok, detail}``; all are evaluated."""
        checks = [
            precondition(
                "obd_source",
                None
                if self._obd_source != "elm327"
                else (
                    "collection.obd_source is elm327: its adapter polls the ECM on its own, and a "
                    "session claim does not pause it"
                ),
                f"collection.obd_source {self._obd_source}",
            )
        ]
        checks += self._vehicle_checks()
        checks += self._holder_checks()
        try:
            capture = self._capture_active()
        except Exception as exc:  # noqa: BLE001 - reported as a refusal
            capture = f"capture state could not be read: {exc}"
        checks.append(
            precondition(
                "capture",
                None if capture is None else f"{capture}; {self._pause}",
                "no capture active",
            )
        )
        return checks

    def _vehicle_checks(self) -> list[dict[str, Any]]:
        try:
            reading = self._vehicle()
        except Exception as exc:  # noqa: BLE001 - reported as a refusal, never a 500
            return [precondition("vehicle_state", f"vehicle state could not be read: {exc}", "")]
        # Not the verdict alone: the last polled 0 rpm stays "fresh" for ten seconds after
        # polling pauses, while the broadcast already reads 800.
        problem = engine_running_evidence(reading)
        if problem is None and reading.state != "ignition_only":
            rpm = "" if reading.rpm is None else f", rpm {reading.rpm:.0f}"
            problem = (
                f"vehicle_state is {reading.state}{rpm}; the read needs key on, engine off "
                "(ignition_only)"
            )
        watch = None
        if reading.broadcast_rpm is None:
            why = f" ({reading.watch_unavailable})" if reading.watch_unavailable else ""
            watch = (
                f"no fresh broadcast engine speed{why}: OBD polling pauses for the read, so an "
                "engine start could not be seen"
            )
        return [
            precondition("vehicle_state", problem, "ignition_only (key on, engine off)"),
            precondition("engine_watch", watch, "broadcast engine speed is fresh"),
        ]

    def _holder_checks(self) -> list[dict[str, Any]]:
        gate = tx_gate.snapshot()
        claims = gate["ecm_session_claims"]
        heard = gate.get("foreign_tester")
        foreign = None
        if "foreign" in claims:
            foreign = "another tester holds the ECM session (foreign claim)"
        elif heard is not None and heard["seconds_since_heard"] < FOREIGN_TESTER_QUIET_SECONDS:
            foreign = (
                f"another tester (K-line {heard['tester_address'] or '?'} -> "
                f"{heard['module_address'] or '?'}) was heard {heard['seconds_since_heard']:.0f} s "
                f"ago; wait until it has been quiet {FOREIGN_TESTER_QUIET_SECONDS:.0f} s"
            )
        # A short turn is not one: the read waits behind it (``tx_gate.take_turn``).
        others = [
            f"{holder} since {since}"
            for holder, since in tx_gate.not_short_holders().items()
            if holder != "foreign" and holder not in self._holders
        ]
        return [
            precondition(
                "passive",
                f"passive mode is armed (source {gate['source']})" if gate["enabled"] else None,
                "passive mode is off",
            ),
            precondition("foreign_tester", foreign, "no other tester heard recently"),
            precondition(
                "ecm_session",
                f"the ECM session is held by {', '.join(others)}" if others else None,
                "the ECM session is free",
            ),
        ]

    def midread_problem(
        self, *, since: float, foreign_can: int | None, check_vehicle: bool
    ) -> str | None:
        """Why a read that began at ``since`` (monotonic) must stop now, or ``None``.

        ``foreign_can`` is a request id the read's own bus heard someone else use.
        """
        if foreign_can is not None:
            return f"another tester transmitted on CAN (id 0x{foreign_can:03X}) during the read"
        gate = tx_gate.snapshot()
        if gate["enabled"]:
            return f"passive mode was armed during the read (source {gate['source']})"
        others = sorted(h for h in gate["ecm_session_claims"] if h not in self._holders)
        if others:
            return f"the ECM session was taken by {', '.join(others)} during the read"
        heard = gate.get("foreign_tester")
        if heard is not None and heard["seconds_since_heard"] < time.monotonic() - since:
            tester = heard["tester_address"] or "?"
            return f"another tester was heard on K-line ({tester}) during the read"
        return self._vehicle_problem() if check_vehicle else None

    def _vehicle_problem(self) -> str | None:
        capture = self._capture_active()
        if capture is not None:
            return f"{capture} (started during the read)"
        reading = self._vehicle()
        running = engine_running_evidence(reading)
        if running is not None:
            return f"the engine started during the read ({running})"
        if reading.state not in ("ignition_only", "passive"):
            return f"vehicle_state became {reading.state} during the read"
        if reading.broadcast_rpm is None:
            return (
                "lost the fresh broadcast engine speed during the read, so an engine start could "
                "not be seen"
            )
        return None


__all__ = ["FOREIGN_TESTER_QUIET_SECONDS", "EcmReadGuard", "VehicleReading", "precondition"]
