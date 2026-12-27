"""Charge-air (TMAP) scale write tools (M02.4)."""

from __future__ import annotations

from typing import Any

from src.mcp_server.audit import MCPAuditLogger
from src.mcp_server.client import DaemonClient
from src.mcp_server.write_tools._shared import audited_delete, audited_put

_PATH = "/control/charge-air/scale"


async def set_charge_air_scale(
    client: DaemonClient,
    audit: MCPAuditLogger,
    *,
    status: str,
    slope_kpa_per_v: float | None = None,
    offset_kpa: float | None = None,
    points: list[dict[str, float]] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Save a charge-air pressure line over the vehicle profile's. Give either
    ``slope_kpa_per_v`` with ``offset_kpa`` (absolute kPa = slope x sensor
    volts + offset), or two or more measured ``points``
    (``{"volts", "kpa"}``, absolute pressure, at different volts) for a
    least-squares line. ``status`` is ``provisional`` (a guess),
    ``manufacturer`` (the maker's curve for this exact part, not checked under
    boost) or ``calibrated`` (only for a line checked against a reference under
    boost). It re-scales every past recording too.
    ``revert_charge_air_scale`` goes back to the profile's."""
    body: dict[str, Any] = {"status": status, "note": note}
    for key, value in (
        ("slope_kpa_per_v", slope_kpa_per_v),
        ("offset_kpa", offset_kpa),
        ("points", points),
    ):
        if value is not None:
            body[key] = value
    return await audited_put(client, audit, tool="set_charge_air_scale", path=_PATH, body=body)


async def revert_charge_air_scale(client: DaemonClient, audit: MCPAuditLogger) -> dict[str, Any]:
    """Remove the saved charge-air scale override: the vehicle profile's line
    applies again."""
    return await audited_delete(client, audit, tool="revert_charge_air_scale", path=_PATH)


__all__ = ["revert_charge_air_scale", "set_charge_air_scale"]
