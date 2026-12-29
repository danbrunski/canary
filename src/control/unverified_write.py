"""The record of a flash that has not verified, and what it holds (W10).

A daemon that stops in the middle of a flash leaves the RAM kernel running with
sectors half-written, and everything the next one needs to know is in one file.
Two things have to happen before that next daemon transmits:

* **Serve the right vehicle.** The record is stored per vehicle, and an ECM in
  the kernel answers no VIN request, so the start used to fall back to the
  ``vehicle:`` block's profile. On the bench (2026-12-29) that was the truck, and
  the bench ECU's owed repair was nowhere to be seen.
* **Keep the ECM.** OBD polling goes out on the id the kernel listens to. The
  kernel took it for the start of a message and answered nothing more.

:func:`profiles_with_unverified_write` answers the first for ``src.main`` and
:func:`hold_for_repair` does the second for ``run_daemon``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from src.atomic_write import atomic_write_text
from src.collection import tx_gate

log = logging.getLogger(__name__)

#: Held between a flash that failed part-way and the repair it needs. Not the
#: flash's own holder, which says a flash is *running* and so refuses every
#: restart and update. A daemon start takes it again (:func:`hold_for_repair`).
REPAIR_HOLDER: tx_gate.EcmSessionHolder = "ecu_repair"


class UnverifiedWrite:
    """The erase sectors a write put at risk and nothing has verified since.

    One small file beside the sidecars. Written before the first erase, so a
    daemon that dies mid-flash leaves it behind, which its sidecar (written at
    the end) cannot.
    """

    FILENAME = "unverified_write.json"

    def __init__(self, directory: Path) -> None:
        self._path = directory / self.FILENAME

    def at_risk(self) -> frozenset[int] | None:
        """The sectors, empty when none are; ``None`` if the file is there but
        cannot be read, which means *some* are and which is unknown."""
        try:
            raw = json.loads(self._path.read_text())
            return frozenset(int(index) for index in raw["sectors"])
        except FileNotFoundError:
            return frozenset()
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def target(self) -> str | None:
        """The sha256 of the image the unverified write was writing.

        What a repair must finish writing, so it is read from the record and
        never taken from the request. ``None`` when there is no record, or when
        it cannot be read -- the same corruption that loses the sector list
        loses this, and then the operator has to name the image.
        """
        try:
            raw = json.loads(self._path.read_text())
            recorded = raw["image_sha256"]
            return str(recorded) if recorded else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def repair_scope(self) -> frozenset[int] | None:
        """The erase sectors a repair may write; ``None`` for the whole flash.

        A repair finishes the write that failed, so it owns the sectors that
        write owned. A calibration flash owned two, and says nothing about the
        rest: a program sector that differs from the image differed before it
        ran, and rewriting it would be a conversion nobody asked for. A
        whole-image flash owned them all, and so does a record that cannot be
        read, where nothing narrower is known.
        """
        at_risk = self.at_risk()
        if at_risk is None or self._whole_flash():
            return None
        return at_risk

    def _whole_flash(self) -> bool:
        """Whether a write this record covers was making the whole flash the image."""
        try:
            return json.loads(self._path.read_text()).get("whole_flash") is True
        except (OSError, ValueError, AttributeError):
            return False

    def mark(
        self, sectors: tuple[int, ...], *, image_sha256: str, at: str, whole_flash: bool
    ) -> None:
        """Add ``sectors``. Raises if it cannot be written, before any erase."""
        known = self.at_risk()
        if known is None:
            return  # already says "unknown", which covers these too
        record = {
            "sectors": sorted(known | set(sectors)),
            "image_sha256": image_sha256,
            # Kept once set: a later calibration flash does not finish an
            # earlier whole-image one.
            "whole_flash": whole_flash or self._whole_flash(),
            "at": at,
        }
        atomic_write_text(self._path, json.dumps(record, indent=2) + "\n", mkdir=True)

    def verified(self, sectors: tuple[int, ...], *, whole_flash: bool) -> bool:
        """Clear what a verified write covers; whether nothing is left at risk.

        ``whole_flash`` is a write planned from a compare of the whole flash:
        every sector it did not write already equaled the image, so all of them
        are known good.
        """
        known = self.at_risk()
        if not whole_flash and (known is None or not known <= set(sectors)):
            return False
        self._path.unlink(missing_ok=True)
        return True


def profiles_with_unverified_write(flash_jobs_dir: Path) -> tuple[str, ...]:
    """The vehicle profiles with a flash that never verified, newest first.

    ``flash_jobs_dir`` is the *unscoped* ``daemon.flash_jobs_dir``: this is asked
    before the start knows which vehicle it is on.
    """
    found: list[tuple[float, str]] = []
    try:
        for path in flash_jobs_dir.glob(f"*/{UnverifiedWrite.FILENAME}"):
            found.append((path.stat().st_mtime, path.parent.name))
    except OSError as exc:
        log.warning("could not look for unverified flashes in %s: %s", flash_jobs_dir, exc)
    return tuple(slug for _, slug in sorted(found, reverse=True))


def hold_for_repair(flash_jobs_dir: Path) -> bool:
    """Keep the ECM for the repair when this vehicle has an unverified flash.

    Called before any collector exists. ``flash_jobs_dir`` is the active
    vehicle's own. An unreadable record counts: it says a write was not finished,
    only not which. Ends with the repair, or with the record being removed by
    hand and a restart (the ECM was reflashed with another tool, say).
    """
    record = UnverifiedWrite(flash_jobs_dir)
    if record.at_risk() == frozenset():
        return False
    tx_gate.claim_ecm_session(REPAIR_HOLDER)
    log.error(
        "an earlier ECU flash never verified, so this start leaves the ECM alone: no OBD "
        "polling until it is repaired. Do not cycle the key: the kernel that can finish the "
        "write may still be running. Finish it with `operation: repair` "
        "(POST /control/ecu/flash)",
        extra={
            "record": str(flash_jobs_dir / UnverifiedWrite.FILENAME),
            "image_sha256": record.target(),
        },
    )
    return True


__all__ = [
    "REPAIR_HOLDER",
    "UnverifiedWrite",
    "hold_for_repair",
    "profiles_with_unverified_write",
]
