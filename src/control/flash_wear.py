"""The flash erase-cycle ledger (W10 step D).

The ECM's flash is rated **~100 erase/write cycles per sector**, and a worn
sector is terminal: boot-mode recovery writes the same silicon. Every
calibration flash erases two sectors whatever the edit touched -- the map slots
and the block holding the checksum words, which move every time -- so the
budget is spent per *flash*, not per byte.

That was a note in a memory file and a paragraph in a skunkworks doc, which is
exactly the shape of thing this project has learned to distrust: a measured
constraint recorded in prose is one nobody is stopped by. Here it is a ledger
the flash job reads before erasing and writes after, and a refusal at the
budget.

The count is a **lower bound**: flashes made before CANary existed, by UpRev or
at the factory, are not all recorded. :func:`seed_from_revisions` takes the tune
history as the starting point for exactly that reason, and the ledger says which
part of its count was seeded rather than observed.

**A ledger that cannot be read is not an empty one.** Until 2026-12-29 it read as
zero erases, so a damaged file quietly handed every sector its whole budget back,
and the next erase overwrote what was left of the real count. Now only a *missing*
file is empty. A damaged one raises :class:`FlashWearUnreadableError` and is never
written to, so an ordinary flash is refused until somebody deals with it. The two
callers that must carry on, a repair and a write already under way, say so
themselves.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.atomic_write import atomic_write_text

#: Fraction of the budget past which a sector is reported as worn but still
#: usable. Not a refusal: the operator decides whether a tune is worth a cycle.
WARN_FRACTION = 0.8


class FlashWearExhaustedError(RuntimeError):
    """A sector has reached its erase-cycle budget."""


class FlashWearUnreadableError(RuntimeError):
    """The ledger is there and cannot be read, so how worn the flash is is unknown."""

    def __init__(self, path: Path, cause: object) -> None:
        super().__init__(
            f"the erase-cycle ledger {path} cannot be read ({cause}), so how worn the ECU's "
            "flash is is unknown. Restore it from a copy, or move it aside to start counting "
            "again from the tune history"
        )
        self.path = path
        self.cause = str(cause)

    def __reduce__(self) -> tuple[object, ...]:
        return (type(self), (self.path, self.cause))


@dataclass(frozen=True)
class SectorWear:
    """What is known about one erase sector's history."""

    index: int
    #: Erases this ledger has actually recorded.
    observed: int
    #: Erases inferred from the tune history before the ledger existed.
    seeded: int
    budget: int | None

    @property
    def total(self) -> int:
        return self.observed + self.seeded

    @property
    def remaining(self) -> int | None:
        return None if self.budget is None else max(0, self.budget - self.total)

    @property
    def exhausted(self) -> bool:
        return self.budget is not None and self.total >= self.budget

    @property
    def worn(self) -> bool:
        return self.budget is not None and self.total >= WARN_FRACTION * self.budget

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "observed": self.observed,
            "seeded": self.seeded,
            "total": self.total,
            "budget": self.budget,
            "remaining": self.remaining,
            "worn": self.worn,
            "exhausted": self.exhausted,
        }


class FlashWearLedger:
    """Erase counts per sector, in one JSON file under the vehicle's state.

    Small, read before every flash and written after each erase, so it is a
    whole-file atomic write rather than an append log: a torn line in a ledger
    that gates a flash would be worse than a lost one.
    """

    def __init__(self, path: Path, *, budget: int | None = 100) -> None:
        self._path = path
        self._budget = budget

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> dict[str, Any]:
        """The whole record, empty when there is no file yet.

        Every reader and writer comes through here, so none of them can take a
        damaged file for an empty one: :class:`FlashWearUnreadableError`.
        """
        try:
            raw = json.loads(self._path.read_text())
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError) as exc:
            raise FlashWearUnreadableError(self._path, exc) from exc
        if not isinstance(raw, dict):
            raise FlashWearUnreadableError(self._path, "it does not hold a JSON object")
        state = {
            "observed": raw.get("observed", {}),
            "seeded": raw.get("seeded", {}),
            "events": raw.get("events", []),
            "revisions": raw.get("revisions", []),
        }
        for name in ("observed", "seeded"):
            counts = state[name]
            if not isinstance(counts, dict) or not all(
                key.isdigit() and type(count) is int and count >= 0 for key, count in counts.items()
            ):
                raise FlashWearUnreadableError(
                    self._path, f"{name!r} is not a count of erases for each sector"
                )
        for name in ("events", "revisions"):
            if not isinstance(state[name], list):
                raise FlashWearUnreadableError(self._path, f"{name!r} is not a list")
        return state

    def _save(self, state: dict[str, Any]) -> None:
        atomic_write_text(
            self._path, json.dumps(state, indent=2, sort_keys=True) + "\n", mkdir=True
        )

    def wear(self, index: int) -> SectorWear:
        state = self._load()
        return SectorWear(
            index=index,
            observed=state["observed"].get(str(index), 0),
            seeded=state["seeded"].get(str(index), 0),
            budget=self._budget,
        )

    def snapshot(self) -> dict[str, Any]:
        """Every sector the ledger knows about, plus the budget in force."""
        state = self._load()
        indexes = {int(k) for k in state["observed"]} | {int(k) for k in state["seeded"]}
        sectors = [self.wear(index).as_dict() for index in sorted(indexes)]
        return {
            "budget": self._budget,
            "warn_fraction": WARN_FRACTION,
            "sectors": sectors,
            "events": state["events"][-20:],
            "note": (
                "Counts are a lower bound: flashes made before this ledger existed are "
                "seeded from the tune history, which does not record every factory or "
                "UpRev flash."
            ),
        }

    def check(self, indexes: list[int]) -> None:
        """Refuse before erasing if any named sector is out of budget.

        Called by the flash job *before* the authorization is minted, so an
        exhausted sector is a refusal rather than a half-finished flash.
        """
        spent = [self.wear(index) for index in indexes]
        exhausted = [w for w in spent if w.exhausted]
        if exhausted:
            detail = "; ".join(
                f"sector {w.index} has been erased {w.total} times of a {w.budget} budget"
                for w in exhausted
            )
            raise FlashWearExhaustedError(
                f"{detail}. The flash is rated ~100 erase/write cycles per sector and a worn "
                "sector is terminal -- boot-mode recovery writes the same silicon. Raise "
                "ecu_flash.erase_cycle_budget deliberately, or set it to null to keep the "
                "ledger without refusing."
            )

    def exhausted(self, indexes: list[int]) -> list[int]:
        """Which of ``indexes`` are out of budget, instead of refusing them.

        For a repair, the one write whose refusal is worse than its risk: the
        module is already half-written, so declining to touch a worn sector
        makes that permanent rather than preventing anything (operator
        decision, 2026-12-29). The caller records the overrun and says so in
        the outcome. Every other write uses :meth:`check`.
        """
        return [index for index in indexes if self.wear(index).exhausted]

    def record_erase(self, index: int, *, image_sha256: str, when: datetime | None = None) -> None:
        """Count one erase of ``index``. Called after the erase, not before."""
        state = self._load()
        key = str(index)
        state["observed"][key] = state["observed"].get(key, 0) + 1
        state["events"].append(
            {
                "sector": index,
                "image_sha256": image_sha256,
                "at": (when or datetime.now(UTC)).isoformat(),
            }
        )
        state["events"] = state["events"][-200:]
        self._save(state)

    def note_revision(self, revision: str) -> None:
        """Remember that ``revision`` in the tune history is a flash whose
        erases this ledger counted itself, so the seed must not count it again."""
        state = self._load()
        if revision not in state["revisions"]:
            state["revisions"].append(revision)
            self._save(state)

    def noted_revisions(self) -> frozenset[str]:
        """The revisions :meth:`note_revision` recorded."""
        return frozenset(self._load()["revisions"])

    def seed_from_revisions(self, *, sectors: list[int], flashes: int) -> None:
        """Set the pre-ledger count for ``sectors`` from the tune history.

        ``flashes`` excludes :meth:`noted_revisions`: those erases are already
        in the observed count.

        Idempotent and non-decreasing: re-running it with a larger history
        raises the seed, and a smaller one leaves it alone, so a revision file
        that loses an entry cannot hand back erase cycles that were really
        spent.
        """
        state = self._load()
        changed = False
        for index in sectors:
            key = str(index)
            if state["seeded"].get(key, 0) < flashes:
                state["seeded"][key] = flashes
                changed = True
        if changed:
            self._save(state)


__all__ = [
    "WARN_FRACTION",
    "FlashWearExhaustedError",
    "FlashWearLedger",
    "FlashWearUnreadableError",
    "SectorWear",
]
