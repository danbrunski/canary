"""Read-side view of the kept copies of the ECM's EEPROM (W14)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from src.mcp_server.client import DaemonClient


async def get_ecu_eeprom(client: DaemonClient) -> dict[str, Any]:
    """The EEPROM read's state and the kept copies, newest first.

    ``read.state`` is ``idle``, ``running``, ``done``, ``failed`` or ``refused``, with
    ``reason``; ``read.can_start`` and ``read.blocked_by`` say whether one can start now.
    Each copy has ``id``, ``read_at``, ``calibration_id`` and its ``checks``: ``pass``,
    ``fail`` or ``not_asked``, each with ``detail``. The bytes are not here: they hold the
    VIN, and only ``GET /control/ecu/eeprom/{id}/download`` returns them.
    """
    return await client.get_json("/control/ecu/eeprom")


async def get_ecu_eeprom_copy(client: DaemonClient, *, copy_id: str) -> dict[str, Any]:
    """One copy in words: learned values, counters, distance, the fault recording.

    Every record says ``confirmed`` or ``inferred``, with its ``evidence``; quote an
    ``inferred`` one as such. ``unknown`` has the records nobody has identified, raw. A
    ``private`` record (the VIN, immobilizer data) is named without its value.
    """
    return await client.get_json(f"/control/ecu/eeprom/{quote(copy_id, safe='')}")


async def compare_ecu_eeprom_copies(client: DaemonClient, *, a: str, b: str) -> dict[str, Any]:
    """The records that differ between two copies, each with both values.

    ``a`` and ``b`` are copy ids; give the older one first. Use it after a flash, with a copy
    from before.
    """
    return await client.get_json("/control/ecu/eeprom/compare", params={"a": a, "b": b})


__all__ = ["compare_ecu_eeprom_copies", "get_ecu_eeprom", "get_ecu_eeprom_copy"]
