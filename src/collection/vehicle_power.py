"""Is there a vehicle on the OBD port? The HAT's 12 V sense answers.

The CANary-HAT reads the protected ``+12V`` rail at the OBD connector
(``hardware.supply_voltage``, :mod:`src.collection.supply_voltage_collector`).
Pin 16 is the battery, live with the key out, so:

- ``vehicle``: a battery is there (>= :data:`VEHICLE_MIN_VOLTS`). The bus may
  be asleep, but there is something to talk to.
- ``bench``: nothing is there (<= :data:`BENCH_MAX_VOLTS`). The Pi runs from
  USB-C or the UPS with no vehicle connected, the normal desk setup. Nothing
  answers on CAN, and transmitting only fills the controller's queue (every
  minute the VIN probe ran into ``ENOBUFS`` and the OBD collector logged a
  reconnect, 2026-10-05), so the OBD collector waits instead.
- ``unknown``: no fresh reading (no 12 V sense configured, or it stopped), or
  a reading between the two that explains nothing. Callers behave as they
  did before this module existed.

The supply collector notes every reading here; the vehicle-state classifier
uses the same thresholds (:mod:`src.vehicle_state`).
"""

from __future__ import annotations

import threading
import time
from typing import Literal

#: A battery on the port: well under a flat battery's ~11.5 V and a crank
#: dip's ~9 V.
VEHICLE_MIN_VOLTS = 8.0
#: Nothing on the port: the divider reads ~0 V with the connector unplugged.
BENCH_MAX_VOLTS = 2.0
#: A reading older than this says nothing (the collector reads at 10 Hz).
FRESH_SECONDS = 10.0
#: No frame from another module for this long, on a live battery: the bus is
#: asleep. The Xterra's modules broadcast tens of frames a second whenever
#: the ignition is on, so a few seconds of silence is unambiguous there.
ASLEEP_SECONDS = 3.0

Connection = Literal["vehicle", "bench", "unknown"]


def classify_supply(volts: float | None) -> Connection:
    """What a (fresh) supply reading says about the port."""
    if volts is None:
        return "unknown"
    if volts >= VEHICLE_MIN_VOLTS:
        return "vehicle"
    if volts <= BENCH_MAX_VOLTS:
        return "bench"
    return "unknown"


def is_tester_request(arbitration_id: int) -> bool:
    """A diagnostic request a tester (CANary itself, or a scan tool) sends:
    the functional 0x7DF and the physical 0x7E0-0x7E7. Hearing one says
    nothing about whether the vehicle's modules are awake."""
    return arbitration_id == 0x7DF or 0x7E0 <= arbitration_id <= 0x7E7


def tells_a_module_is_awake(arbitration_id: int, *, is_error: bool) -> bool:
    """Whether a received frame shows that another module is talking.

    An error frame is this host's own controller reporting. It does so when
    *nobody* is there to acknowledge what it sends, so counting one would keep a
    sender going on a bus that has gone to sleep (H10.12)."""
    return not is_error and not is_tester_request(arbitration_id)


class VehiclePower:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._volts: float | None = None
        self._at: float | None = None
        self._expected = False
        self._bus_at: float | None = None

    def expect_readings(self) -> None:
        """A 12 V sense is configured: its first reading is worth waiting for
        (the OBD collector started 30 ms before it on 2026-10-05 and hit the
        empty bus once per restart)."""
        with self._lock:
            self._expected = True

    @property
    def expected(self) -> bool:
        with self._lock:
            return self._expected

    def note(self, volts: float, *, at: float | None = None) -> None:
        """The supply collector's latest reading (``at``: ``time.monotonic()``).
        One older than the latest is ignored (``hat_adc_process``'s backlog)."""
        at = time.monotonic() if at is None else at
        with self._lock:
            if self._at is None or at >= self._at:
                self._volts = volts
                self._at = at

    def latest(self, *, now: float | None = None) -> float | None:
        """The latest reading while fresh, else ``None``."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if self._at is None or now - self._at > FRESH_SECONDS:
                return None
            return self._volts

    def connection(self, *, now: float | None = None) -> Connection:
        """``vehicle`` while another module has been heard within
        :data:`ASLEEP_SECONDS`, whatever the 12 V sense reads; otherwise what
        the sense says.

        A module talking is a vehicle on the port. On 2026-11-08 the sense
        read 0.0 V (the HAT's 12 V input had gone) while the broadcast sniffer
        heard a running engine, and the OBD collector sat in its bench wait
        through the whole engine run: a capture with zero answers on every
        channel. The sense alone decides only when the bus is silent."""
        silent = self.bus_silent_for(now=now)
        if silent is not None and silent < ASLEEP_SECONDS:
            return "vehicle"
        return classify_supply(self.latest(now=now))

    def note_bus_frame(self, *, at: float | None = None) -> None:
        """A frame from another module was heard (the broadcast sniffer, per
        frame: a plain store, no lock).

        ``at`` is when, for a frame handled late (``can_receiver``'s backlog).
        It never takes the last one heard back: a frame from ten seconds ago is
        no evidence that the bus has been silent since."""
        if at is None:
            self._bus_at = time.monotonic()
        elif self._bus_at is None or at > self._bus_at:
            self._bus_at = at

    def heard_since(self, moment: float) -> bool:
        """Whether a module was heard after ``moment`` (``time.monotonic()``)."""
        heard = self._bus_at
        return heard is not None and heard > moment

    def bus_silent_for(self, *, now: float | None = None) -> float | None:
        """Seconds since another module was last heard; ``None`` if never."""
        heard = self._bus_at
        if heard is None:
            return None
        return (time.monotonic() if now is None else now) - heard

    def asleep(self, *, now: float | None = None) -> bool:
        """A battery on the port and nobody talking for :data:`ASLEEP_SECONDS`
        (or ever): the vehicle is parked and its bus is asleep."""
        if self.connection(now=now) != "vehicle":
            return False
        silent = self.bus_silent_for(now=now)
        return silent is None or silent >= ASLEEP_SECONDS

    def reset(self) -> None:
        with self._lock:
            self._volts = None
            self._at = None
            self._expected = False
            self._bus_at = None


#: The daemon's one reading, shared by the supply collector, the OBD
#: collector and anything else that asks.
VEHICLE_POWER = VehiclePower()


__all__ = [
    "ASLEEP_SECONDS",
    "BENCH_MAX_VOLTS",
    "FRESH_SECONDS",
    "VEHICLE_MIN_VOLTS",
    "VEHICLE_POWER",
    "Connection",
    "VehiclePower",
    "classify_supply",
    "is_tester_request",
    "tells_a_module_is_awake",
]
