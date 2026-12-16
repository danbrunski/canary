"""Write tool: set a saved ROM Editor simulation run's label and note (W09.7).

The one mutable part of a saved run (``src.control.sim_runs``): the run, its
request and its response are immutable. Audit-logged like the other writes so
an agent's relabel is distinguishable from the operator's.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from src.mcp_server.audit import MCPAuditLogger
from src.mcp_server.client import DaemonClient
from src.mcp_server.write_tools._shared import audited_post


async def set_sim_run_annotation(
    client: DaemonClient,
    audit: MCPAuditLogger,
    *,
    run_id: str,
    label: str | None,
    note: str | None,
) -> dict[str, Any]:
    """Set (replace) a saved simulation run's label and note.

    Mirrors ``POST /control/rom/sim/runs/{run_id}/annotation``. Both are
    required and replace what was there: pass ``null`` or blank to clear one,
    and re-state the other to keep it (read it first with ``get_sim_run``).
    ``label`` is at most 200 characters, ``note`` at most 4,000 (422 names
    which). Changes nothing else: the run, its request and its stored response
    are immutable. 404 for an unknown ``run_id`` (``list_sim_runs``).
    """
    return await audited_post(
        client,
        audit,
        tool="set_sim_run_annotation",
        path=f"/control/rom/sim/runs/{quote(run_id, safe='')}/annotation",
        body={"label": label, "note": note},
        audit_payload={"run_id": run_id, "label": label, "note": note},
    )


__all__ = ["set_sim_run_annotation"]
