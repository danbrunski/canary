"""Which images the ECM is known to have held.

It reports a calibration id, and every CANary ROM reports the same one, so an id does not
say which tune is in it. What was flashed and what was read out does.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from src.control.ecu_flash_job import flash_attempts
from src.control.rom_library import RomLibrary, RomNotFoundError
from src.timefmt import assume_utc


def flashed_shas(library: RomLibrary, flash_jobs_dir: Path) -> list[tuple[str, str]]:
    """``(name, sha256)``, newest first: the flash history's, which the operator keeps, the
    ones CANary wrote itself, and the ones CANary read out of the ECM."""
    recorded = [
        (
            datetime.fromisoformat(attempt["finished_at"]),
            f"{attempt['image_sha256'][:12]} (flashed by CANary)",
            attempt["image_sha256"],
        )
        for attempt in flash_attempts(flash_jobs_dir)
        if attempt["ok"] and not attempt.get("rehearsal")
    ]
    recorded += [
        (assume_utc(datetime.fromisoformat(at)), f"{sha256[:12]} (read from the ECM)", sha256)
        for at, sha256 in library.ecu_reads()
    ]
    registry = library.registry()
    revision = None if registry is None else registry.at(datetime.now(UTC))
    if revision is not None and revision.image_sha256 is not None:
        recorded.append((assume_utc(revision.flashed_at), revision.revision, revision.image_sha256))
    return [(name, sha256) for _, name, sha256 in sorted(recorded, reverse=True)]


def flashed_images(library: RomLibrary, flash_jobs_dir: Path) -> Iterator[tuple[str, bytes]]:
    """The ones the library has, as ``(name, image)``, newest first."""
    for name, sha256 in flashed_shas(library, flash_jobs_dir):
        try:
            yield name, library.image(sha256)
        except RomNotFoundError:
            continue


__all__ = ["flashed_images", "flashed_shas"]
