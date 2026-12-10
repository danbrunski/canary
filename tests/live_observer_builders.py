"""One :class:`~src.daemon.live_observer.ObserverTick` for a test that calls
an observer's ``tick_live`` directly (R29.11)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from src.daemon.live_observer import ObserverTick, TickVehicleState
from src.vehicle_state import VehicleState

DEFAULT_NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)


def observer_tick(
    now: datetime = DEFAULT_NOW,
    *,
    mode: str | None = None,
    point: dict[str, Any] | None = None,
    state: str | None = None,
) -> ObserverTick:
    """The tick an observer is handed.

    ``state`` is the vehicle state the tick has already classified (the gate
    does that before the observers that read it); ``None`` is a tick on which
    nothing asked, so ``TickVehicleState.known`` is ``None`` and only a ``get``
    would classify it as ``"no_data"``.
    """
    vehicle = TickVehicleState(
        lambda: cast(VehicleState, SimpleNamespace(state="no_data" if state is None else state))
    )
    if state is not None:
        vehicle.get()
    return ObserverTick(now=now, operating_mode=mode, operating_point=point, vehicle_state=vehicle)
