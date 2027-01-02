"""The key-off an ECM needs after a flash, before the engine is started (W12.E2).

The flasher restarts the ECM without a key-off, and the program then keeps RAM the flash
kernel left. On the truck's first flash (2027-01-01) the engine was started that way and
idled wrong: the throttle stuck at 4.3 %, idle timing down to -2 degrees. A key-off put it
right. Nothing refuses a start; the flash page says it until the ECM has been seen off.

One small file beside the flash records, so a daemon restart still says it.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from src.atomic_write import atomic_write_text
from src.features.bus_freshness import EcmHeard

log = logging.getLogger(__name__)

#: How long the ECM has to be silent to count. The one key-off known to cure it was about
#: 50 s, and the ECM talks on for some 4 s of that; nothing shorter has been tried.
SILENT_S = 45.0
TICK_S = 1.0

MESSAGE = (
    "Turn the key off for a minute before you start the engine. Without that, the first "
    "start after a flash can idle wrong."
)


class KeyOffOwed:
    """Set when a run restarted the ECM, cleared when the ECM has been silent long enough."""

    FILENAME = "key_off_owed.json"

    def __init__(
        self,
        directory: Path,
        *,
        ecm_heard: Callable[[], EcmHeard],
        replaying: Callable[[], bool],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._path = directory / self.FILENAME
        self._ecm_heard = ecm_heard
        self._replaying = replaying
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._since = self._stored()
        #: The ECM was heard after its restart. Silence before that may be an ECM that did
        #: not come back. A record from an earlier daemon is long past it.
        self._heard = self._since is not None
        self._last_at: datetime | None = None
        #: When the newest frame was first seen here, on a clock that cannot step.
        self._quiet_since: float | None = None
        self._ended = threading.Event()
        self._thread: threading.Thread | None = None

    def owed(self) -> dict[str, Any] | None:
        with self._lock:
            return None if self._since is None else {"since": self._since, "message": MESSAGE}

    def mark(self, at: str) -> None:
        """The ECM was restarted by the flasher at ``at``. Never raises."""
        with self._lock:
            self._since, self._heard, self._quiet_since = at, False, None
            try:
                atomic_write_text(self._path, json.dumps({"since": at}) + "\n", mkdir=True)
            except OSError:
                log.exception("the key-off owed after a flash is not saved for a daemon restart")

    def tick(self) -> None:
        with self._lock:
            if self._since is None:
                return
            if self._replaying():  # what the live source hears is a recording
                self._quiet_since = None
                return
            last_at, now = self._ecm_heard().last_at, self._monotonic()
            if self._quiet_since is None:
                self._last_at, self._quiet_since = last_at, now
            elif last_at != self._last_at:
                self._last_at, self._quiet_since, self._heard = last_at, now, True
            elif self._heard and now - self._quiet_since >= SILENT_S:
                log.info("the ECM has been off since the flash of %s", self._since)
                self._since = None
                self._path.unlink(missing_ok=True)

    def start(self) -> None:
        if self._thread is None:
            self._ended.clear()
            self._thread = threading.Thread(target=self._run, name="key-off-owed", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        self._ended.set()
        if thread is not None:
            thread.join(timeout=5.0)

    def _run(self) -> None:
        while not self._ended.wait(TICK_S):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - one bad tick must not end the watch
                log.exception("watching for the key-off after a flash failed")

    def _stored(self) -> str | None:
        try:
            return str(json.loads(self._path.read_text())["since"])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            return "unknown"  # the file is only there while one is owed


__all__ = ["MESSAGE", "SILENT_S", "KeyOffOwed"]
