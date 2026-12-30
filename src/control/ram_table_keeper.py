"""What CANary does when the ECM restarts under a RAM table change (W11.C5, W12.C4).

A key-off of more than about four seconds loads the flashed tables again, so a stop for
fuel ends a tuning run without a word. This watches for it: the record gets the moment the
ECM stopped, the ECM is asked what it runs, and the change the operator last approved is
sent again (operator, 2026-12-29), within the limits they agreed to:

- only that change, byte for byte, and only onto the flashed tables it was approved on;
- only until the vehicle first moves after the restart. A red light is not parked. So the
  engine has to be seen stopped since the ECM came back. Without that, CANary may have
  started after the engine, or lost frames in a stall of its own that look like a restart,
  and nothing shows that the vehicle has not moved;
- every restart, reload and miss is announced;
- never again once the operator goes back to the flashed tables or says stop.

Only an ECM with CANary's own ROM is asked anything here (``VehicleTables.unasked``).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from src.analysis.ram_tables import RamTableRefusalError
from src.control.nonvolatile_write import NonvolatileWriteSignals
from src.control.ram_table_job import RamTableJob
from src.control.ram_table_writer import MAX_SPEED_AGE_SECONDS, parked_refusal
from src.features.bus_freshness import EcmHeard
from src.vehicle_state import RPM_RUNNING_THRESHOLD

log = logging.getLogger(__name__)

TICK_S = 0.5
#: No ECM frame for this long and the key is off. Longer than a stall of the daemon's own,
#: which the frames' stamps are not fooled by but this is.
QUIET_S = 2.0
#: Between tries at an ECM something else is using: this much more each time, up to the most.
RETRY_S = 2.0
MAX_RETRY_S = 30.0
#: Conversations that broke off, before CANary stops asking until the next restart.
MAX_FAILURES = 3

#: Refusals that end by themselves; nothing was sent.
_WAIT_FOR = frozenset({"line_unavailable", "no_calibration", "busy", "not_parked"})

Status = Literal["nothing_approved", "loaded", "ecm_off", "waiting", "not_reloaded", "read_again"]


class RamTableKeeper:
    """Ticked twice a second. Everything it sends goes through the job."""

    def __init__(
        self,
        job: RamTableJob,
        *,
        ecm_heard: Callable[[], EcmHeard],
        replaying: Callable[[], bool],
        signals: Callable[[], NonvolatileWriteSignals],
        publish: Callable[[str, str, dict[str, Any]], None],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._job = job
        self._ecm_heard = ecm_heard
        self._replaying = replaying
        self._signals = signals
        self._publish = publish
        self._now = now
        self._monotonic = monotonic
        #: Stops already dealt with; ``None`` before the ECM is first heard.
        self._stops: int | None = None
        self._awake = False
        #: Since the ECM came back: the engine was seen stopped, and the vehicle moving.
        self._engine_off = self._moved = False
        #: The last thing announced, for a page that was not listening: when, and what.
        self._news: tuple[float, dict[str, Any]] | None = None
        #: A reload broke off. What the ECM runs is still read, for the record.
        self._gave_up = False
        self._step: Literal["read", "reload"] | None = None
        self._stopped_at: str | None = None
        self._not_before = 0.0
        self._tries = self._failures = 0
        self._detail = ""
        self._ended = threading.Event()
        self._thread: threading.Thread | None = None

    # -- running ---------------------------------------------------------------

    def start(self) -> None:
        if self._thread is None:
            self._ended.clear()
            self._thread = threading.Thread(target=self._run, name="ram-table-keeper", daemon=True)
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
                log.exception("watching for an ECM restart failed")

    # -- what it knows ---------------------------------------------------------

    def state(self) -> dict[str, Any]:
        approved = self._job.approved
        status, detail = self._status()
        return {
            "status": status,
            "detail": detail,
            "approved_table_id": None if approved is None else approved.table_id,
            "approved_image_sha256": None if approved is None else approved.image_sha256,
            "approved_at": None if approved is None else approved.approved_at,
        }

    def news(self) -> dict[str, Any]:
        """For ``/status``, which needs no token: a driver on the wrong tables has to be
        told on whatever screen is in front of them."""
        status, detail = self._status()
        if self._news is None:
            return {"status": status, "detail": detail, "news": None}
        at, said = self._news
        return {
            "status": status,
            "detail": detail,
            "news": {**said, "age_seconds": round(self._monotonic() - at, 1)},
        }

    def _status(self) -> tuple[Status, str]:
        approved, seen = self._job.approved, self._job.seen
        if approved is None:
            return "nothing_approved", "after a restart the ECM stays on its flashed tables"
        if not self._awake:
            return "ecm_off", "the ECM is not talking; it starts on its flashed tables"
        if seen is not None and seen.live == approved.table:
            return "loaded", "the ECM runs the approved tables"
        if self._step is not None:
            return "waiting", self._detail or "asking the ECM what it runs"
        if seen is None:
            return "read_again", self._detail or "what the ECM runs is not known"
        return "not_reloaded", self._detail or "the ECM does not run the approved tables"

    @property
    def ecm_talking(self) -> bool:
        return self._awake

    # -- the tick --------------------------------------------------------------

    def tick(self) -> None:
        if self._replaying():  # what the live source hears is a recording
            self._awake, self._stops, self._step = False, None, None
            return
        heard = self._ecm_heard()
        if heard.last_at is None or (self._now() - heard.last_at).total_seconds() > QUIET_S:
            self._awake = False
            if self._stops is None:
                self._stops = heard.stops
                self._ask(None)
            return
        self._awake = True
        if self._stops is None:
            self._stops = heard.stops
            self._ask(None)
        elif heard.stops != self._stops:
            self._stops = heard.stops
            self._ask(heard.stopped_at)
        if self._step is None:
            self._job.note_session()
        else:
            self._try()

    def _ask(self, stopped_at: datetime | None) -> None:
        """Start over: what the ECM runs is not known any more."""
        self._stopped_at = None if stopped_at is None else stopped_at.isoformat()
        if self._stopped_at is not None:
            self._job.ecm_stopped(self._stopped_at)
        self._step, self._not_before = "read", 0.0
        self._engine_off = self._moved = self._gave_up = False
        self._tries = self._failures = 0
        self._detail = ""

    def _try(self) -> None:
        """One try at the step in hand. A step ends by succeeding, or in words."""
        approved, seen = self._job.approved, self._job.seen
        if self._step == "reload" and (
            approved is None or (seen is not None and seen.live == approved.table)
        ):
            self._step = None  # the operator went ahead, or back, themselves
            return
        signals = self._signals()
        speed, age = signals.vehicle_speed_kph, signals.vehicle_speed_freshness_seconds
        if speed and age is not None and age <= MAX_SPEED_AGE_SECONDS:
            self._moved = True
        state = signals.vehicle_state
        # The broadcast one first: it is 10 ms old, and a polled one can be from before.
        rpm = state.rpm if state.broadcast_rpm is None else state.broadcast_rpm
        if rpm is not None and rpm < RPM_RUNNING_THRESHOLD:
            self._engine_off = True
        if self._monotonic() < self._not_before:
            return
        try:
            if self._step == "read":
                self._read(signals)
            else:
                self._reload(signals)
        except RamTableRefusalError as exc:
            if exc.reason in _WAIT_FOR:
                self._wait(exc.detail)
            else:
                self._end(exc.detail)
        except Exception as exc:  # noqa: BLE001 - a conversation that broke off
            log.warning("asking the ECM about its tables failed", exc_info=True)
            self._failures += 1
            detail = str(exc) or type(exc).__name__
            if self._step == "reload":
                self._give_up(detail)
            elif self._failures >= MAX_FAILURES:
                self._end(detail)
            else:
                self._wait(detail)

    def _read(self, signals: NonvolatileWriteSignals) -> None:
        seen = self._job.read_unasked(self._stopped_at)
        approved = self._job.approved
        if self._gave_up or approved is None or seen.live == approved.table:
            self._step = None
            return
        if self._stopped_at is not None and seen.live == seen.flashed:
            self._announce(
                "ram_tables.restarted", "flashed", "The ECM restarted on its flashed tables."
            )
        self._step = "reload"
        self._reload(signals)

    def _reload(self, signals: NonvolatileWriteSignals) -> None:
        if self._moved:
            self._end("the vehicle moved before they could be")
            return
        if not self._engine_off:
            self._end("the engine was already running, so the vehicle may have moved")
            return
        if (reason := parked_refusal(signals)) is not None:
            self._wait(reason)
            return
        result = self._job.reload()
        if result["outcome"] == "applied":
            self._step = None
            self._announce("ram_tables.reload", "applied", "Your RAM tables are loaded again.")
        else:
            self._give_up(f"loading them ended {result['outcome']}: {result['detail']}")

    def _wait(self, detail: str) -> None:
        self._tries += 1
        delay = TICK_S if self._step == "reload" else min(RETRY_S * self._tries, MAX_RETRY_S)
        self._detail, self._not_before = detail, self._monotonic() + delay

    def _give_up(self, detail: str) -> None:
        """Say so, then only find out what the ECM is left running."""
        self._end(detail)
        self._stopped_at = None
        self._step, self._gave_up, self._failures = "read", True, 0

    def _end(self, detail: str) -> None:
        self._step, self._detail = None, detail
        if self._job.approved is not None and not self._gave_up:
            self._announce(
                "ram_tables.reload",
                "not_reloaded",
                f"Your RAM tables were not loaded again: {detail}.",
            )

    def _announce(self, action: str, result: str, message: str) -> None:
        log.warning("%s", message)
        said = {"at": self._now().isoformat(), "result": result, "message": message}
        self._news = (self._monotonic(), said)
        self._publish(action, result, {"message": message, **self.state()})


__all__ = ["QUIET_S", "TICK_S", "RamTableKeeper"]
