"""Which format the live ECU is in, from the MCP surface (W10).

Apart from :mod:`src.mcp_server.write_tools.flash` on purpose: that module
reaches exactly one route, the flash, and a test holds it to that. This one
transmits, so it is audited beside the write tools, and writes nothing.
"""

from __future__ import annotations

from typing import Any

from src.mcp_server.audit import MCPAuditLogger
from src.mcp_server.client import DaemonClient
from src.mcp_server.write_tools._shared import audited_post


async def read_ecu_format(client: DaemonClient, audit: MCPAuditLogger) -> dict[str, Any]:
    """Read which format the ECU on the bus is in. **Writes nothing.**

    ``format`` is ``stock``, ``patched`` (UpRev's program) or ``unrecognised``,
    from four bytes of the ECU's own flash (``pointer`` at ``offset``) read over
    ordinary diagnostics: no flash session and no kernel. Ask this before
    talking about a flash, since a whole-image flash between two formats changes
    which program the ECU runs. ``unrecognised`` means nothing here knows what
    the ECU is running; it is not a synonym for either.

    It pauses polling for about a second, so it needs what a ROM backup needs:
    key on, engine off, no capture running and no other tester. A 409 names
    every one that is missing, and nothing was sent.
    """
    return await audited_post(
        client, audit, tool="read_ecu_format", path="/control/ecu/format", body={}
    )


__all__ = ["read_ecu_format"]
