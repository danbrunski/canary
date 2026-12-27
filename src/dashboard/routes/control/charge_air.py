"""``/control/charge-air/scale``: the charge-air sensor's pressure line (M02.2).

``GET`` answers the line that applies now and the profile's beside it. ``PUT``
saves an override under the daemon's state directory, ``DELETE`` returns to the
profile's; both answer with the ``GET`` body. A vehicle with no
``charge_air_sensor.yaml`` answers 404 saying so.

The analysis that applies the line is ``GET /control/analysis/charge-air``, with
the other whole-session reads in :mod:`src.dashboard.routes.workbench`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import Field

from src.config import CanaryConfig
from src.dashboard.app_context import AppContext
from src.strict_model import StrictModel
from src.vehicle.charge_air import (
    ChargeAirOverrideError,
    ChargeAirScaleError,
    ChargeAirSensor,
    MeasuredPoint,
    Status,
    build_override,
    current_scale,
    delete_override,
    load_charge_air_sensor,
    save_override,
)


class ChargeAirScaleRequest(StrictModel):
    """A typed line (``slope_kpa_per_v`` and ``offset_kpa``) or measured
    ``points`` to fit one to."""

    slope_kpa_per_v: float | None = None
    offset_kpa: float | None = None
    points: list[MeasuredPoint] | None = Field(default=None, max_length=200)
    status: Status
    note: str | None = Field(default=None, max_length=500)


def _sensor(config: CanaryConfig) -> ChargeAirSensor:
    try:
        return load_charge_air_sensor(config)
    except FileNotFoundError as exc:
        reason = f"this vehicle's profile has no charge-air sensor: {exc}"
        raise HTTPException(
            404, {"error": "no_charge_air_sensor", "reason": reason, "message": reason}
        ) from exc
    except ValueError as exc:
        raise HTTPException(409, {"error": "sensor_file_invalid", "message": str(exc)}) from exc


def effective_scale(config: CanaryConfig) -> dict[str, Any]:
    """The ``GET`` body, or the route's refusal (404 without a sensor file,
    409 for a stored override that cannot be read)."""
    _sensor(config)
    try:
        return current_scale(config)
    except ChargeAirOverrideError as exc:
        raise HTTPException(409, {"error": "override_unreadable", "message": str(exc)}) from exc


def build_router(ctx: AppContext) -> APIRouter:
    router = ctx.router()
    config = ctx.config

    @router.get("/control/charge-air/scale")
    def get_charge_air_scale() -> dict[str, Any]:
        """The pressure line that applies now, and the profile's own."""
        return effective_scale(config)

    @router.put("/control/charge-air/scale")
    def put_charge_air_scale(request: ChargeAirScaleRequest) -> dict[str, Any]:
        """Save a pressure line over the profile's. It is applied when data is
        read, so it re-scales every past recording too."""
        sensor = _sensor(config)
        try:
            override = build_override(
                sensor,
                status=request.status,
                updated_at=datetime.now(UTC),
                slope_kpa_per_v=request.slope_kpa_per_v,
                offset_kpa=request.offset_kpa,
                points=request.points,
                note=request.note,
            )
        except ChargeAirScaleError as exc:
            raise HTTPException(422, {"error": "scale_refused", "message": str(exc)}) from exc
        save_override(config.daemon.charge_air_override, override)
        ctx.publish_control_event("charge_air.scale", "ok", override.model_dump(mode="json"))
        return effective_scale(config)

    @router.delete("/control/charge-air/scale")
    def delete_charge_air_scale() -> dict[str, Any]:
        """Back to the profile's line."""
        _sensor(config)
        removed = delete_override(config.daemon.charge_air_override)
        ctx.publish_control_event("charge_air.scale_revert", "ok", {"removed": removed})
        return effective_scale(config)

    return router


__all__ = ["ChargeAirScaleRequest", "build_router", "effective_scale"]
