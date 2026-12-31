"""Read and change the ECM's RAM tables from the MCP surface (W11, W12).

Volatile: an ECM restart loads the flashed table again, so this needs none of a
flash's permission. The operator still approves each change (their plan,
2026-12-29): show them the preview, and send only what they said yes to.
"""

from __future__ import annotations

from typing import Any

from src.mcp_server.audit import MCPAuditLogger
from src.mcp_server.client import DaemonClient
from src.mcp_server.write_tools._shared import audited_post


async def read_ram_tables(client: DaemonClient, audit: MCPAuditLogger) -> dict[str, Any]:
    """Ask the ECM which tables it runs, and which a restart would load. Writes nothing.

    Starts the read and returns; poll ``get_ram_tables`` until ``running`` is
    ``null``. CAN polling pauses for about a second with CANary's own ROM in the
    ECM, and about 15 with UpRev's patch. Run it before the first change and
    after every ECM restart: a restart puts the flashed table back.
    """
    return await audited_post(
        client, audit, tool="read_ram_tables", path="/control/ecu/ram-tables/read", body={}
    )


#: The daemon first waits for another turn on the ECM (10 s) and a fresh road speed (3 s).
_SEND_TIMEOUT_S = 20.0


async def set_ram_tables(
    client: DaemonClient,
    audit: MCPAuditLogger,
    *,
    image_sha256: str | None,
    confirm_target_id: str,
) -> dict[str, Any]:
    """Load a library image's tables into the ECM's RAM. **Volatile, not a flash.**

    Only after the operator approved this change from ``preview_ram_tables``;
    ``confirm_target_id`` is that preview's ``target_id``. ``image_sha256=None``
    goes back to the flashed table. The vehicle must be parked, idling or with
    the key on and the engine off.

    Starts the change and returns; poll ``get_ram_tables``. ``applied`` means the
    whole table was read back and matches. ``restored`` means it failed and the
    earlier table is back. ``unknown`` means neither could be confirmed: tell the
    operator not to drive and quote ``last.detail``.

    With CANary's own ROM an applied change is loaded again by itself after an ECM
    restart, until ``image_sha256=None`` or ``stop_ram_table_reload``.
    """
    return await audited_post(
        client,
        audit,
        tool="set_ram_tables",
        path="/control/ecu/ram-tables",
        body={"image_sha256": image_sha256, "confirm_target_id": confirm_target_id},
        timeout=_SEND_TIMEOUT_S,
    )


async def stop_ram_table_reload(client: DaemonClient, audit: MCPAuditLogger) -> dict[str, Any]:
    """Stop CANary loading the approved change again after an ECM restart.

    What the ECM runs now is left as it is; use ``set_ram_tables`` with
    ``image_sha256=None`` to go back to the flashed table, which also stops it.
    Sends nothing to the ECM.
    """
    return await audited_post(
        client,
        audit,
        tool="stop_ram_table_reload",
        path="/control/ecu/ram-tables/stop-reloading",
        body={},
    )


__all__ = ["read_ram_tables", "set_ram_tables", "stop_ram_table_reload"]
