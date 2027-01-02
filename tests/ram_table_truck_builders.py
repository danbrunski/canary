"""The ECM, its bus, the key and CANary's RAM table job and keeper, on a test's own clock.

The ECM is the compiled receiver, so a restart really refills its tables. Point
``ram_table_job._now`` at :attr:`Truck.now` for a record that keeps the same time, and call
:func:`free_ecm` around each test: the ECM session claims are the process's own.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from src.analysis import ram_tables as rt
from src.collection import private_traffic, tx_gate
from src.control import ram_table_job as rj
from src.control.audit import ControlAuditLogger
from src.control.nonvolatile_write import NonvolatileWriteSignals
from src.control.ram_table_keeper import TICK_S, RamTableKeeper
from src.features.bus_freshness import BusFreshness
from src.telemetry import TelemetryRecord
from tests.ecu_flash_builders import signals
from tests.receiver_builders import (
    HOMES,
    LAYOUT,
    Ecm,
    ReceiverBus,
    base_image,
    flashed_window,
    named,
    patched,
    session,
)
from tests.waits import HANG_GUARD_SECONDS

IMAGE = patched(named(base_image()))
FLASHED = flashed_window(IMAGE)
ECM_ID, OTHER_ID = 0x23D, 0x354


def image_with(raise_by: int) -> bytes:
    """``IMAGE`` with one fuel target cell raised, at its flashed address."""
    image = bytearray(IMAGE)
    image[HOMES["fuel_targets"][0] + 5] += raise_by
    return bytes(image)


FIRST, SECOND = image_with(3), image_with(5)
LIBRARY = {"1" * 64: FIRST, "2" * 64: SECOND}
APPROVED = rt.flashed_table(FIRST, LAYOUT)


def free_ecm() -> None:
    tx_gate.reset_ecm_session_claims()
    tx_gate.set_passive(False, source="test")
    private_traffic.reset()


class Truck:
    """The ECM on its bus, the key, the driver, and CANary with its own clock."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        ecm: Ecm | None = None,
        library: Mapping[str, bytes] = LIBRARY,
        vehicle: Callable[[], rj.VehicleTables] | None = None,
    ) -> None:
        self.root, self.library = tmp_path, library
        #: What the daemon takes the ECM for; its own receiver's tables by default.
        self.vehicle = vehicle or (lambda: rj.over_can(LAYOUT, lambda _wait: session(self.bus)))
        self.now = datetime(2026, 12, 29, 20, tzinfo=UTC)
        self.bus = ReceiverBus(ecm or Ecm(IMAGE))
        self.on, self.speed, self.rpm = True, 0.0, 650.0
        self.speed_age = 0.2
        self.engine_starts = self.now
        self.replaying, self.unasked = False, True
        self.events: list[tuple[str, str, str]] = []
        self.session = "a"
        self.boot_canary()

    def boot_canary(self) -> None:
        self.heard = BusFreshness(frozenset({ECM_ID, OTHER_ID}), ecm_can_id=ECM_ID)
        self.job = rj.RamTableJob(
            vehicle=lambda: dataclasses.replace(self.vehicle(), unasked=self.unasked),
            image_for=self.library.__getitem__,
            flashed_images=lambda: [("on the ECM", self.bus.ecm.image)],
            signals=self.signals,
            audit=ControlAuditLogger(self.root / "audit.jsonl"),
            ledger=self.root / rj.RAM_TABLES_LEDGER,
            session_dir=lambda: self.root / self.session,
            publish=lambda *_: None,
        )
        self.keeper = RamTableKeeper(
            self.job,
            ecm_heard=lambda: self.heard.ecm,
            replaying=lambda: self.replaying,
            signals=self.signals,
            publish=lambda action, result, said: self.events.append(
                (action, result, said["message"])
            ),
            now=lambda: self.now,
            monotonic=lambda: self.now.timestamp(),
        )

    def signals(self) -> NonvolatileWriteSignals:
        rpm = self.rpm if self.now >= self.engine_starts else 0.0
        return dataclasses.replace(
            signals("engine_running" if rpm else "ignition_only", rpm),
            vehicle_speed_kph=self.speed,
            vehicle_speed_freshness_seconds=self.speed_age,
        )

    def frame(self, can_id: int) -> None:
        self.heard.observe(TelemetryRecord(self.now, "can", f"0x{can_id:X}", ""))

    def run(self, seconds: float) -> None:
        """Let time pass: frames every 0.1 s, and CANary's own tick."""
        for step in range(1, round(seconds * 10) + 1):
            self.now += timedelta(seconds=0.1)
            self.frame(OTHER_ID)  # another module, awake with the key off too
            if self.on:
                self.frame(ECM_ID)
            if step % round(TICK_S * 10) == 0:
                self.keeper.tick()

    def key_off(self, seconds: float) -> None:
        """Long enough for the ECM to stop. It starts again on its flashed tables, and the
        engine a second after it."""
        self.on = False
        self.run(seconds)
        self.bus.ecm.start()
        self.on, self.engine_starts = True, self.now + timedelta(seconds=1)

    def start_up_without_speed(self) -> None:
        """The engine starts before the first road speed is polled."""
        self.speed_age = 60.0
        self.run(2)
        self.speed_age = 0.2

    def lose_frames(self, seconds: float) -> None:
        """A stall long enough to overflow the socket: the ECM never stopped."""
        self.now += timedelta(seconds=seconds)

    def drive(self, seconds: float = 60.0) -> None:
        self.speed, self.rpm = 60.0, 2200.0
        self.run(seconds)
        self.speed, self.rpm = 0.0, 650.0

    def approve(self, sha256: str | None) -> dict[str, Any]:
        self.job.start_apply(sha256, self.job.preview(sha256)["target_id"])
        self.job.join(HANG_GUARD_SECONDS)
        return self.job.state()["last"]  # type: ignore[no-any-return]

    @property
    def status(self) -> str:
        return str(self.keeper.state()["status"])

    @property
    def requests(self) -> int:
        return len(self.bus.requests)

    def record(self, name: str | None = None) -> list[dict[str, Any]]:
        path = self.root / (name or self.session) / rj.RAM_TABLES_LEDGER
        return [json.loads(line) for line in path.read_text().splitlines()]

    def recorded_at(self, when: datetime) -> str | None:
        """The rule the record promises: the newest row at or before ``when``."""
        ran = [r for r in self.record() if datetime.fromisoformat(r["at"]) <= when]
        return ran[-1]["table_id"]  # type: ignore[no-any-return]
