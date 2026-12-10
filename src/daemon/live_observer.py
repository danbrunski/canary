"""What the live observers share (R29.11).

Plausibility, sensor committees, lambda delivery, the twin and the proposals
each used to carry their own copy of the same skeleton: a last-tick cost, a
count of records the collector-side hook failed to take, a guarded hook on
:attr:`LiveFeatureSource.record_observers`, a ``cost`` block and a
``tick_live`` of their own shape that ``LiveInferencePipeline._snapshot``
called five different ways, each in its own ``try / except``. This module is
that skeleton, once:

* :class:`LiveObserver`, the one call the tick makes (``tick_live(components,
  tick)``), and :class:`ObserverTick`, what it is handed;
* :class:`TickVehicleState`, so the tick classifies the vehicle state at most
  once however many of its steps ask for it;
* :class:`TickCost`, the last and worst tick of one observer;
* :func:`guarded_record_observer`, the hook that must never cost a record.

**Not a base class.** Cadence differs: the twin and the proposals hand work to
a worker thread and return, lambda delivery and plausibility run inline. Each
observer keeps its own ``tick`` and its own ``/status`` block; only the
skeleton moved.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

if TYPE_CHECKING:
    from src.daemon.components import DaemonComponents
    from src.telemetry import TelemetryRecord
    from src.vehicle_state import VehicleState


class TickVehicleState:
    """The tick's vehicle state, classified at most once.

    The classifier (:func:`src.daemon.inference._live_vehicle_state`) is cheap
    but not free, and the tick used to call it from three places, each guarded
    by "if nothing has yet". :meth:`get` classifies on the first ask and
    returns the same state after; :attr:`known` never classifies, so an
    observer that must be told *nothing classified it* (the twin, on a tick
    with no row and no idle-shutdown watch) can be.
    """

    def __init__(self, classify: Callable[[], VehicleState]) -> None:
        self._classify = classify
        self._state: VehicleState | None = None

    def get(self) -> VehicleState:
        if self._state is None:
            self._state = self._classify()
        return self._state

    @property
    def known(self) -> VehicleState | None:
        """The state, if something already asked for it this tick."""
        return self._state


@dataclass(frozen=True)
class ObserverTick:
    """Everything the live observers are handed for one tick.

    ``operating_point`` is the feature source's newest raw-channel row (the one
    the tick just built, or the last one when it built none), ``operating_mode``
    the row's mode. ``vehicle_state`` is read through :class:`TickVehicleState`.
    """

    now: datetime
    operating_mode: str | None
    operating_point: dict[str, Any] | None
    vehicle_state: TickVehicleState


class LiveObserver(Protocol):
    """One live observer: called once per inference tick on the event loop.

    ``label`` names it in the log line when its tick fails. An observer that
    reads :attr:`ObserverTick.vehicle_state` sets ``needs_vehicle_state``: the
    pipeline runs it after the tick's scoring gate has classified the state,
    the others before it. The call order inside each of the two groups is the
    order the pipeline built them in.

    A failing observer never stops the next one: the pipeline guards each call
    (best-effort, the same stance as every other broadcast in the loop).
    """

    label: ClassVar[str]
    needs_vehicle_state: ClassVar[bool]

    def tick_live(self, components: DaemonComponents, tick: ObserverTick) -> None: ...


@dataclass
class TickCost:
    """How long one observer's tick took: the last, and the worst since start.

    Held in seconds; ``last_ms`` / ``max_ms`` are the milliseconds ``/status``
    reports, unrounded (each observer rounds where it composes its block, so a
    block's keys stay its own).
    """

    last_seconds: float = 0.0
    max_seconds: float = 0.0

    def record(self, seconds: float) -> float:
        """Take one tick's duration; returns it for the stage recorder."""
        self.last_seconds = seconds
        self.max_seconds = max(self.max_seconds, seconds)
        return seconds

    @property
    def last_ms(self) -> float:
        return self.last_seconds * 1000.0

    @property
    def max_ms(self) -> float:
        return self.max_seconds * 1000.0


def guarded_record_observer(
    observe: Callable[[TelemetryRecord], None],
    *,
    on_failure: Callable[[], None],
    log: logging.Logger,
    message: str,
) -> Callable[[TelemetryRecord], None]:
    """``observe`` for :attr:`LiveFeatureSource.record_observers`: it runs on
    the collector's path for every record, so it may never raise into it. A
    failure is counted through ``on_failure`` and logged under ``message``."""

    def guarded(record: TelemetryRecord) -> None:
        try:
            observe(record)
        except Exception:  # noqa: BLE001 — an observer must never cost a record
            on_failure()
            log.exception(message)

    return guarded


__all__ = [
    "LiveObserver",
    "ObserverTick",
    "TickCost",
    "TickVehicleState",
    "guarded_record_observer",
]
