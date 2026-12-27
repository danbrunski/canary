"""Charge-air (TMAP) read tools (M02.4)."""

from __future__ import annotations

from typing import Any

from src.mcp_server.client import DaemonClient

#: The daemon reads whole sessions in a child; a pooled request outlasts the
#: client's 5 s default by far.
ANALYSIS_TIMEOUT_SECONDS = 180.0


async def get_charge_air_scale(client: DaemonClient) -> dict[str, Any]:
    """The charge-air (TMAP) sensor's volts-to-kPa line that applies now, and
    the vehicle profile's own beside it. ``status`` is ``provisional`` (a
    guess: quote pressures with ``slope_range_kpa_per_v`` when it is given),
    ``manufacturer`` (the maker's curve for this exact part, not checked under
    boost) or ``calibrated`` (checked against a reference under boost).
    ``temperature_status`` says the same of the charge temperature curve. 404
    when the vehicle's profile has no charge-air sensor."""
    return await client.get_json("/control/charge-air/scale")


async def get_charge_air(
    client: DaemonClient,
    *,
    session_ids: list[str],
    min_throttle: float = 50.0,
    include_points: bool = False,
) -> dict[str, Any]:
    """Boost and charge temperature after the intercooler for stored sessions,
    with the current scale applied at read time (a later calibration re-scales
    every past session). Per session: whether it can answer and why not,
    ambient pressure, throttle pulls with peak rpm and peak boost (kPa above
    ambient), and the gate counts. The points themselves (rpm, volts, ratio,
    ohms, absolute kPa, boost, pressure ratio, charge and inlet degC, MAF,
    throttle, timing; up to 10 a second) come only with ``include_points``,
    because a long drive holds thousands; otherwise ``n_points`` counts them.
    ``min_throttle`` (percent, default 50) keeps points at or above it and 2 s
    either side of each pull; 0 keeps every point. Refused
    (``analysis_deferred``) while the daemon is capturing."""
    body = await client.get_json(
        "/control/analysis/charge-air",
        params={"session": session_ids, "min_throttle": min_throttle},
        timeout=ANALYSIS_TIMEOUT_SECONDS,
    )
    if not include_points:
        for session in body.get("sessions", []):
            session["n_points"] = len(session.pop("points", []))
    return body


__all__ = ["get_charge_air", "get_charge_air_scale"]
