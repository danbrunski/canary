"""Read-side view of the ECM's RAM tables (W11)."""

from __future__ import annotations

from typing import Any

from src.mcp_server.client import DaemonClient


async def get_ram_tables(client: DaemonClient) -> dict[str, Any]:
    """What the ECM was last read to run, and how the last operation ended.

    ``tables`` is ``null`` until ``read_ram_tables`` has run. ``live_id`` is the
    table running, ``flashed_id`` the one an ECM restart loads, ``changes`` every
    cell between them, and ``image_sha256`` the library image last sent as the
    live table. ``running`` names an operation in progress; poll this until it is
    ``null`` and then read ``last``.

    ``reload`` is what happens after an ECM restart, which loads the flashed table:
    CANary sends the change the operator last approved again, once, if the vehicle has
    not moved. ``status`` ``not_reloaded`` or ``read_again`` means the approved change is
    not running; tell the operator, and quote ``detail``.

    ``last.outcome`` ``unknown`` means a change failed and what the ECM holds
    could not be confirmed: tell the operator at once, and quote ``last.detail``.

    ``other_receiver`` ``true`` means the ECM runs CANary's own ROM from another version
    of CANary: no table can be tried until that ROM is made again and flashed.
    """
    return await client.get_json("/control/ecu/ram-tables")


async def preview_ram_tables(client: DaemonClient, *, image_sha256: str | None) -> dict[str, Any]:
    """What sending this library image's tables to RAM would change. Sends nothing.

    ``image_sha256=None`` previews going back to the flashed table. ``target_id``
    is what ``set_ram_tables`` must be given back. Show the operator ``changes``
    and ``warnings`` before sending. A 409 names the cell and the limit, or
    the tables that together make high load too lean.
    """
    return await client.post_json("/control/ecu/ram-tables/preview", {"image_sha256": image_sha256})


__all__ = ["get_ram_tables", "preview_ram_tables"]
