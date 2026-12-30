"""A session's ``ram_tables.jsonl`` as the daemon writes it, for tables that are one byte."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from src.storage.ram_table_record import RAM_TABLE_RECORD

#: The flashed tables' byte, and the id a row gives tables of byte ``n``: ``ram-n``.
FLASHED_BYTE = "01"


def write_ram_record(session: Path, *rows: tuple[str, datetime, str | None]) -> Path:
    """``(event, at, byte)`` rows; a byte of ``None`` is not known."""
    lines = [
        {
            "at": at.isoformat(),
            "event": event,
            "table_id": None if byte is None else f"ram-{byte}",
            "flashed_table_id": f"ram-{FLASHED_BYTE}",
            "table_hex": byte,
        }
        for event, at, byte in rows
    ]
    session.mkdir(parents=True, exist_ok=True)
    (session / RAM_TABLE_RECORD).write_text("".join(json.dumps(line) + "\n" for line in lines))
    return session


__all__ = ["FLASHED_BYTE", "write_ram_record"]
