"""Barometric pressure as of each voltage sample (B06.7)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.columns import SESSION_COLUMN, arrived_column
from src.signals.pairing import to_seconds
from src.signals.time_lookup import MISSING, previous_sample_indices

#: B06.7 — the voltage route's two barometric refusals, as row states and as
#: the stable prefixes of their reasons. ``baro_missing``: no barometric read at
#: or before the sample. ``baro_stale``: the newest one is older than the
#: declared ``baro_gain.max_age_s`` (or its age cannot be shown). Neither
#: falls back to gain 1: that is sea level, and the truck lives at ~80 kPa.
BARO_MISSING = "baro_missing"
BARO_STALE = "baro_stale"


@dataclass(frozen=True)
class BaroSamples:
    """Barometric pressure as of each voltage sample: the newest read at or
    before it, and how old that read is (B06.7).

    Built by its constructors, which never look ahead: ``kpa`` is the
    channel's reading as reported (the conversion applies its rounding),
    ``NaN`` where nothing was read at or before the sample; ``age_s`` is
    ``NaN`` where the age cannot be shown.
    """

    kpa: np.ndarray
    age_s: np.ndarray

    def __post_init__(self) -> None:
        if len(self.kpa) != len(self.age_s):
            raise ValueError("BaroSamples kpa and age_s must be the same length")

    def __len__(self) -> int:
        return len(self.kpa)

    @classmethod
    def unobserved(cls, n: int) -> BaroSamples:
        """No barometric read at all: every sample is ``baro_missing``."""
        return cls(np.full(n, np.nan), np.full(n, np.nan))

    @classmethod
    def as_of(
        cls, sample_times_s: np.ndarray, baro_times_s: np.ndarray, baro_kpa: np.ndarray
    ) -> BaroSamples:
        """Each sample's newest baro read at or before it (float seconds, one clock)."""
        samples = np.asarray(sample_times_s, dtype=float)
        times = np.asarray(baro_times_s, dtype=float)
        values = np.asarray(baro_kpa, dtype=float)
        keep = np.isfinite(times) & np.isfinite(values)
        times, values = times[keep], values[keep]
        if not len(times):
            return cls.unobserved(len(samples))
        order = np.argsort(times, kind="stable")
        times, values = times[order], values[order]
        # No age limit, and an instant that is not finite takes no read: an
        # infinite instant would otherwise reach the newest read on an infinite age.
        index = previous_sample_indices(times, samples, max_age_s=np.inf)
        found = (index != MISSING) & np.isfinite(samples)
        kpa = np.full(len(samples), np.nan)
        age = np.full(len(samples), np.nan)
        kpa[found] = values[index[found]]
        age[found] = samples[found] - times[index[found]]
        return cls(kpa, age)

    @classmethod
    def from_long(cls, sample_times_s: np.ndarray, baro: pd.DataFrame | None) -> BaroSamples:
        """:meth:`as_of` from a long frame (``timestamp``, ``value``)."""
        if baro is None or baro.empty:
            return cls.unobserved(len(sample_times_s))
        times = to_seconds(pd.to_datetime(baro["timestamp"], utc=True))
        values = pd.to_numeric(baro["value"], errors="coerce").to_numpy(dtype=float)
        return cls.as_of(sample_times_s, times, values)

    @classmethod
    def from_wide(cls, frame: pd.DataFrame, column: str) -> BaroSamples:
        """Per row of a wide (resampled or live) frame.

        The cell holds the bounded forward-fill; its age is the time since the
        row on which a read last *arrived* (``<column>__arrived``, A03.1), per
        session. A cell with no arrival before it in the frame, or a frame
        without the flag, has no provable age: ``baro_stale``, not a guess.
        """
        n = len(frame)
        if column not in frame or "timestamp" not in frame:
            return cls.unobserved(n)
        kpa = pd.to_numeric(frame[column], errors="coerce").to_numpy(dtype=float)
        flag = arrived_column(column)
        if flag not in frame:
            return cls(kpa, np.full(n, np.nan))
        times = to_seconds(pd.to_datetime(frame["timestamp"], utc=True))
        arrived = frame[flag].fillna(False).astype(bool).to_numpy() & np.isfinite(kpa)
        arrival = pd.Series(np.where(arrived, times, np.nan), index=frame.index)
        if SESSION_COLUMN in frame:
            last = arrival.groupby(frame[SESSION_COLUMN], sort=False).ffill()
        else:
            last = arrival.ffill()
        return cls(kpa, times - last.to_numpy(dtype=float))
