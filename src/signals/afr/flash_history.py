"""The flash history the target lookup reads (P02.16)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import numpy as np
import pandas as pd


class FlashHistory(Protocol):
    """A vehicle's flash history, as the target lookup reads it (P02.16).

    ``revisions_at`` maps a timestamp series to the name of the revision in
    force at each instant, ``None`` where none is recorded. The registry lives
    above this layer: :class:`src.vehicle.tune_revisions.TuneRevisionRegistry`
    implements it, and so does :class:`NoFlashHistory`.
    """

    def revisions_at(self, timestamps: pd.Series) -> pd.Series: ...


@dataclass(frozen=True)
class NoFlashHistory:
    """No flash history can be read, and why. Every row's revision is unknown."""

    reason: str

    def revisions_at(self, timestamps: pd.Series) -> pd.Series:
        return pd.Series([None] * len(timestamps), index=timestamps.index, dtype=object)


@dataclass(frozen=True)
class RecordedClockFlashHistory:
    """``base`` read at each row's *recorded* instant, for rows stamped on
    another clock (P02.16).

    A replay rebases every row to wall-clock at emit, so a replayed k106
    session would otherwise resolve to the revision flashed today. The live
    source records, per buffered row, how far its stamp is ahead of the
    instant the data was recorded (``shift_s``: emit epoch minus recorded
    epoch, from :data:`src.telemetry.REPLAY_SOURCE_AT_KEY`). A timestamp maps
    back through the shift of the newest row stamped at or before it (the
    first row's for an earlier one). Pickle-safe: the live tick carries it to
    the feature process.
    """

    base: FlashHistory
    #: Row stamps, epoch nanoseconds, non-decreasing.
    stamped_ns: tuple[int, ...]
    #: Per row, stamp minus recorded instant, in seconds.
    shift_s: tuple[float, ...]

    def __post_init__(self) -> None:
        if len(self.stamped_ns) != len(self.shift_s) or not self.stamped_ns:
            raise ValueError("stamped_ns and shift_s must be equal-length and non-empty")

    def revisions_at(self, timestamps: pd.Series) -> pd.Series:
        stamps = pd.to_datetime(timestamps, utc=True, errors="coerce")
        stamped = np.asarray(self.stamped_ns, dtype=np.int64)
        present = stamps.notna().to_numpy()
        values = stamps.dt.tz_convert(None).to_numpy(dtype="datetime64[ns]").astype(np.int64)
        # The newest row stamped at or before each instant (the first row's
        # shift for an earlier one).
        position = np.clip(np.searchsorted(stamped, values, side="right") - 1, 0, len(stamped) - 1)
        shift_ns = np.rint(np.asarray(self.shift_s, dtype=float)[position] * 1e9).astype(np.int64)
        recorded = pd.Series(pd.to_datetime(values - shift_ns, utc=True), index=timestamps.index)
        return self.base.revisions_at(recorded.where(present))
