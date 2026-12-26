"""Record what a CANary-PWR power board measures.

The board's registers are read by the root watcher (``scripts/pwr_supervisor.py``),
which publishes them once a second in the ``ups-shutdown`` heartbeat file; this
turns each new heartbeat into ``sensor:PWR_*`` records. Reading the file rather
than the board keeps one reader on its I2C address.

``PWR_BATTERY_VOLTAGE`` is the vehicle's battery at the OBD port, ahead of the
hold-up bank. The HAT's ``SUPPLY_VOLTAGE`` is behind it (PWR spec §P3), so only
this one shows a crank, as ``PWR_CRANK_*``: one record each per crank, stamped
when the crank ended.

External-sensor channels: they never train or score the anomaly detectors.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.collection.queueing import QueueDropCounter, put_nowait_or_drop
from src.collection.reconnect import wait_for_stop_or_timeout
from src.telemetry import SENSOR_SOURCE, TelemetryRecord

log = logging.getLogger(__name__)

PERIOD_S = 1.0

#: A heartbeat older than this is a stopped watcher's last word, not a reading.
STALE_AFTER_S = 10.0

#: On the first heartbeat a crank this recent belongs to this start: the Pi was
#: still booting while the engine cranked. An older one is a previous drive's.
FIRST_CRANK_MAX_AGE_S = 300.0

#: (heartbeat field, channel, unit)
LEVELS = (
    ("battery_volts", "PWR_BATTERY_VOLTAGE", "V"),
    ("pi_volts", "PWR_PI_VOLTAGE", "V"),
    ("pi_amps", "PWR_PI_CURRENT", "A"),
    ("bank_volts", "PWR_BANK_VOLTAGE", "V"),
)
#: (crank field, channel, unit)
CRANK = (
    ("rest_volts", "PWR_CRANK_REST_VOLTAGE", "V"),
    ("min_volts", "PWR_CRANK_MIN_VOLTAGE", "V"),
    ("seconds", "PWR_CRANK_SECONDS", "s"),
)


def read_heartbeat(path: Path) -> dict[str, Any] | None:
    try:
        parsed = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _record(stamp: float, channel: str, value: float, unit: str) -> TelemetryRecord:
    return TelemetryRecord.from_epoch(
        stamp, source=SENSOR_SOURCE, channel=channel, value=float(value), unit=unit
    )


@dataclass
class PwrRecords:
    """Heartbeats to records: each heartbeat once, each crank once."""

    _last_ts: float | None = field(default=None, init=False)
    _cranks: int | None = field(default=None, init=False)

    def take(self, heartbeat: dict[str, Any] | None, *, now: float) -> list[TelemetryRecord]:
        pwr = (heartbeat or {}).get("pwr")
        ts = (heartbeat or {}).get("ts")
        if not isinstance(pwr, dict) or not isinstance(ts, int | float):
            return []
        if ts == self._last_ts or now - ts > STALE_AFTER_S:
            return []
        self._last_ts = ts
        out = [
            _record(ts, channel, pwr[key], unit)
            for key, channel, unit in LEVELS
            if isinstance(pwr.get(key), int | float)
        ]
        supervisor = pwr.get("supervisor")
        if isinstance(supervisor, dict):
            out.extend(self._crank(supervisor, ts))
        return out

    def _crank(self, supervisor: dict[str, Any], ts: float) -> list[TelemetryRecord]:
        count = supervisor.get("crank_count")
        age = supervisor.get("crank_age_s")
        cranks = supervisor.get("cranks")
        if not isinstance(count, int):
            return []
        before, self._cranks = self._cranks, count
        if not cranks or not isinstance(age, int | float) or count == before:
            return []
        if before is None and age > FIRST_CRANK_MAX_AGE_S:
            return []
        return [_record(ts - age, channel, cranks[0][key], unit) for key, channel, unit in CRANK]


async def collect_pwr_board(
    path: Path,
    queue: asyncio.Queue[TelemetryRecord],
    stop_event: asyncio.Event,
    *,
    clock: Callable[[], float] = time.time,
    period_s: float = PERIOD_S,
) -> None:
    on_drop = QueueDropCounter("pwr_board")
    records = PwrRecords()
    started = False
    while not stop_event.is_set():
        taken = records.take(await asyncio.to_thread(read_heartbeat, path), now=clock())
        if taken and not started:
            log.info("CANary-PWR readings started", extra={"status_file": str(path)})
            started = True
        for record in taken:
            put_nowait_or_drop(queue, record, on_drop=on_drop)
        await wait_for_stop_or_timeout(stop_event, period_s)


__all__ = ["CRANK", "LEVELS", "PwrRecords", "collect_pwr_board", "read_heartbeat"]
