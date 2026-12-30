"""An update that waits until the vehicle is parked.

``POST /control/update`` refuses while a capture records, and an armed
autostart records from the first engine start to key-off. So whoever pushed a
flash record had to be there in the gap between two drives, and on 2026-12-29
nobody was: the truck drove a day on ``ZS44A-20261228-2`` while the Pi still
called it ``ZS44A-20261227-3``.

A queued update is one small file beside the daemon's other control state, so it
outlives restarts and power-offs. The daemon files the ordinary request once the
ECM has been silent for :data:`PARKED_SECONDS` and nothing else refuses it. It
stays queued until a run it filed got as far as changing something: parking is
also when the Pi loses the truck's Starlink, and a run that found no internet has
updated nothing. A run that updated, or tried and rolled back, ends it; the
ordinary update status reports how.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.atomic_write import atomic_write_text
from src.control.updater import (
    DEFAULT_UPDATE_PATHS,
    UpdatePaths,
    in_progress,
    new_request,
    parse_iso,
    read_status,
    refusal,
    utc_iso,
    write_request,
)
from src.vehicle_state import ECM_SILENT_STATES

if TYPE_CHECKING:
    from src.config import CanaryConfig

log = logging.getLogger(__name__)

QUEUED_UPDATE_FILENAME = "queued_update.json"
#: How long the ECM must have been silent. Past a gas stop and the trip-end digest,
#: which a restart would cut off, and well inside the 30 minutes after which the
#: power board switches the Pi off.
PARKED_SECONDS = 600.0
#: Between two tries, when the last one started nothing (no internet).
RETRY_SECONDS = 300.0
#: Runner outcomes that left the checkout as it was, so the update is still owed.
NOTHING_STARTED = frozenset({"refused", "fetch_failed"})
TICK_SECONDS = 5.0


def queued_update_path(config: CanaryConfig) -> Path:
    """Beside the armed autostart rule and the trip odometer."""
    return config.daemon.trip_state.parent / QUEUED_UPDATE_FILENAME


def queue_update(path: Path, *, full: bool = False, now: float | None = None) -> dict[str, Any]:
    """Queue one update; queueing again replaces it."""
    queued: dict[str, Any] = {
        "queued_at": utc_iso(time.time() if now is None else now),
        "full": full,
        # The last request filed for it, and when; null until the first.
        "request_id": None,
        "filed_at": None,
    }
    _write(path, queued)
    return queued


def _write(path: Path, queued: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(queued, sort_keys=True) + "\n", mkdir=True)


def cancel_queued_update(path: Path) -> bool:
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def read_queued_update(path: Path) -> dict[str, Any] | None:
    """The queued update, or ``None``. An unreadable file is reported in the log and
    counts as none: an update nobody can describe is not started."""
    try:
        queued = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.error("queued update %s is unreadable: %s", path, exc)
        return None
    if not isinstance(queued, dict) or type(queued.get("full")) is not bool:
        log.error("queued update %s is not one this version wrote", path)
        return None
    return queued


class QueuedUpdateRunner:
    """Files the queued update once the vehicle is parked. ``vehicle_state`` returns
    the live verdict's name; ``None`` (no live source) never counts as parked."""

    def __init__(
        self,
        path: Path,
        vehicle_state: Callable[[], str | None],
        *,
        update_paths: UpdatePaths = DEFAULT_UPDATE_PATHS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = path
        self._vehicle_state = vehicle_state
        self._update_paths = update_paths
        self._clock = clock
        self._silent_since: float | None = None
        self._waiting_on: str | None = None

    def _owed(self) -> dict[str, Any] | None:
        """The queued update if a request for it may be filed now. Drops one whose
        last run finished, which is how the daemon that run restarted learns of it."""
        queued = read_queued_update(self.path)
        if queued is None or queued.get("request_id") is None:
            return queued
        status = read_status(self._update_paths.status)
        if status.get("request_id") == queued["request_id"]:
            if in_progress(status):
                return None
            if status.get("outcome") not in NOTHING_STARTED:
                cancel_queued_update(self.path)
                log.warning("queued update finished: %s", status.get("message"))
                return None
        filed = parse_iso(queued.get("filed_at")) or 0.0
        return queued if time.time() - filed >= RETRY_SECONDS else None

    def tick(self) -> bool:
        """Whether the update was filed this tick."""
        queued = self._owed()
        if self._vehicle_state() not in ECM_SILENT_STATES:
            self._silent_since = None
            return False
        now = self._clock()
        if self._silent_since is None:
            self._silent_since = now
        if queued is None or now - self._silent_since < PARKED_SECONDS:
            return False
        refused = refusal(self._update_paths, "update", time.time())
        if refused is not None:
            if refused[1] != self._waiting_on:
                self._waiting_on = refused[1]
                log.warning("queued update is waiting: %s", refused[1])
            return False
        request = new_request("update", full=queued["full"])
        # Noted first: the daemon this very update restarts must find its id, or
        # it would file the same update again.
        _write(
            self.path, queued | {"request_id": request.request_id, "filed_at": utc_iso(time.time())}
        )
        write_request(request, self._update_paths.request)
        self._waiting_on = None
        log.warning("parked: filed the update queued at %s", queued.get("queued_at"))
        return True

    async def run(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - the next tick tries again
                log.exception("queued update tick failed")
            try:
                await asyncio.wait_for(stop_event.wait(), TICK_SECONDS)
            except TimeoutError:
                continue


__all__ = [
    "PARKED_SECONDS",
    "QueuedUpdateRunner",
    "cancel_queued_update",
    "queue_update",
    "queued_update_path",
    "read_queued_update",
]
