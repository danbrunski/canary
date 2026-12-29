"""Which layout is the ECU on the bus in? Four bytes, no flash session (W10).

:mod:`src.analysis.rom_format` classifies the word; this reads it from the live
ECM, with the backup's ordinary memory read. No kernel, no SecurityAccess, no
write path: asking what an ECU is should not take the machinery that rewrites it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from src.analysis.rom_format import FormatError, classify_pointer, selector_address
from src.control.rom_backup import BackupRefusedError
from src.control.rom_library import RomLibrary


def read_ecu_format(
    *,
    read_memory: Callable[[int, int], bytes],
    library: RomLibrary,
    ecu_calibration_id: Callable[[], str | None],
) -> dict[str, Any]:
    """The live ECU's format: ``stock``, ``patched`` or ``unrecognised``.

    ``read_memory`` is :meth:`src.control.rom_backup.RomBackupJob.read_memory`.
    The word's address comes from the map that names the calibration the ECU
    reports. Where no map does, this refuses (:class:`BackupRefusedError`): the
    active profile's address would read *some* four bytes of another program.
    """
    reported = (ecu_calibration_id() or "").strip()
    if not reported:
        raise BackupRefusedError(
            "the ECU has not reported a calibration id yet, so which ROM map gives the "
            "address to read is unknown"
        )
    try:
        match = library.map_for_calibration(reported)
        if match.rom_map is None or match.reason is not None:
            raise BackupRefusedError(
                f"no ROM map on this install describes calibration {reported}, so where its "
                "format is written is unknown"
            )
        address = selector_address(match.rom_map)
    except (FormatError, ValueError) as exc:
        raise BackupRefusedError(str(exc)) from exc
    selector = match.rom_map.map_selector
    assert selector is not None  # selector_address refuses a map without one
    word = read_memory(address, 4)
    verdict = classify_pointer(int.from_bytes(word, "big"), selector, source="ecu")
    return {
        **verdict.as_dict(),
        "summary": verdict.summary,
        "calibration_id": reported,
        "read_at": datetime.now(UTC).isoformat(),
    }


__all__ = ["read_ecu_format"]
