"""Read-side view of the ECU flash surface (W10).

Read this before ``start_ecu_flash``, and tell the operator what it reports:
it is the only way to see a refusal coming without provoking one, and it names
the erase cycles a flash would spend.
"""

from __future__ import annotations

from typing import Any

from src.mcp_server.client import DaemonClient


async def get_ecu_flash_status(client: DaemonClient) -> dict[str, Any]:
    """The flash job's state, every live precondition, and the wear ledger.

    ``preconditions`` is a list of ``{id, ok, detail}`` -- all of them, not just
    the first failure, so one call shows everything standing in the way. The one
    to read out loud is ``vehicle_state``: a flash needs ``ignition_only`` (key
    on, engine off, stationary), and ``engine_running`` refuses.

    ``status: unavailable`` means this install cannot flash at all, and
    ``detail`` says which of the two reasons it is: no kernel configured, or no
    bootloader-entry provider. Neither is a fault to work around.

    ``warnings`` refuse nothing, and the operator should hear them before a
    flash: the ROM library holding no intact backup of this ECU is the one there
    is. ``backup`` names the image to go back to otherwise.

    ``key_off_owed`` is set after a flash or a rehearsal until the ECM has been seen
    off: tell the operator its ``message`` before the engine is started.

    ``flash_wear`` reports erase cycles against the ~100-per-sector budget. A
    worn sector still flashes; an exhausted one refuses.
    """
    return await client.get_json("/control/ecu/flash")


async def get_ecu_flash_history(client: DaemonClient) -> dict[str, Any]:
    """Past flash attempts, newest first, from their sidecars.

    Each carries what was written, which blocks were verified, whether the ECM was
    reset, and -- the one that matters on a bad ending --
    ``kernel_left_running``, meaning a write was attempted and the calibration
    is of unknown state.
    """
    return await client.get_json("/control/ecu/flash/history")


__all__ = ["get_ecu_flash_history", "get_ecu_flash_status"]
