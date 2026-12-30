"""Read the ECM's EEPROM from the MCP surface (W14). Audited because it transmits."""

from __future__ import annotations

from typing import Any

from src.mcp_server.audit import MCPAuditLogger
from src.mcp_server.client import DaemonClient
from src.mcp_server.write_tools._shared import audited_post


async def read_ecu_eeprom(client: DaemonClient, audit: MCPAuditLogger) -> dict[str, Any]:
    """Read the ECM's EEPROM and keep a copy. **Writes nothing to the ECM.**

    Takes about 7 seconds, in which CANary does not poll. Starts and returns; poll
    ``get_ecu_eeprom`` until ``read.state`` is not ``running``. Needs the key on and the
    engine off, no capture running and no other tester; a 409 names what is in the way and
    nothing was sent. The chip is read twice, and a copy is kept only if both reads agree.
    """
    return await audited_post(
        client, audit, tool="read_ecu_eeprom", path="/control/ecu/eeprom/read", body={}
    )


__all__ = ["read_ecu_eeprom"]
