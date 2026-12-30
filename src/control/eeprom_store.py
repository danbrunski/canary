"""The kept copies of one vehicle's ECM EEPROM (W14.A4).

``<daemon.eeprom_dir>/<id>.bin`` is the chip's bytes and ``<id>.json`` what was known when
they were read. The bytes hold the VIN and probably immobilizer data, so they are outside
the checkout and in no export. :meth:`EepromStore.data` is the only way to them; the JSON
and everything the store lists are free of them.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.analysis.rom_image import sha256_hex
from src.atomic_write import atomic_write_bytes, atomic_write_text

METADATA_VERSION = 1
_ID = re.compile(r"\d{8}T\d{6}Z")


class EepromCopyNotFoundError(KeyError):
    """No copy with that id."""

    def __str__(self) -> str:
        return f"no EEPROM copy {self.args[0]!r}"


class EepromCopyDamagedError(ValueError):
    """The stored bytes are not the ones that were read."""


class EepromStore:
    """Copies, named by when they were read (``20261229T214400Z``)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._lock = threading.Lock()

    def add(self, data: bytes, *, read_at: datetime, about: dict[str, Any]) -> dict[str, Any]:
        """Keep ``data``. ``about`` must not hold a value from it."""
        copy_id = read_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        entry = {
            "metadata_version": METADATA_VERSION,
            "id": copy_id,
            "read_at": read_at.isoformat(),
            "size": len(data),
            "sha256": sha256_hex(data),
            **about,
        }
        with self._lock:
            if self._path(copy_id, "json").exists():
                raise FileExistsError(f"there is already a copy {copy_id}")
            atomic_write_bytes(
                self._path(copy_id, "bin"), data, durable=True, mkdir=True, mode=0o600
            )
            # Last: a copy without its JSON is one that was never finished, and is not listed.
            text = json.dumps(entry, indent=2) + "\n"
            atomic_write_text(self._path(copy_id, "json"), text, durable=True)
        return entry

    def entries(self) -> list[dict[str, Any]]:
        """What is known about each copy, newest first."""
        found = sorted(self.root.glob("*.json"), reverse=True)
        return [json.loads(path.read_text()) for path in found if _ID.fullmatch(path.stem)]

    def entry(self, copy_id: str) -> dict[str, Any]:
        try:
            entry: dict[str, Any] = json.loads(self._path(copy_id, "json").read_text())
        except FileNotFoundError as exc:
            raise EepromCopyNotFoundError(copy_id) from exc
        return entry

    def data(self, copy_id: str) -> bytes:
        """The chip's bytes, checked against the hash taken when they were read."""
        entry = self.entry(copy_id)
        data = self._path(copy_id, "bin").read_bytes()
        if sha256_hex(data) != entry["sha256"]:
            raise EepromCopyDamagedError(f"EEPROM copy {copy_id} is damaged on disk")
        return data

    def _path(self, copy_id: str, suffix: str) -> Path:
        if not _ID.fullmatch(copy_id):
            raise EepromCopyNotFoundError(copy_id)
        return self.root / f"{copy_id}.{suffix}"


__all__ = ["EepromCopyDamagedError", "EepromCopyNotFoundError", "EepromStore"]
