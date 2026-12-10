"""Stop detector — speed transitions from rolling to zero.

Counts stoplights / stop signs / parking arrivals. A stop is the
*event* of decelerating to zero; the subsequent dwell is an
``idle_period``. Useful drive-style indicator and good corpus marker
for braking-related faults.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.columns import TIMESTAMP_COLUMN
from src.storage.session_products import DetectedEvent, ModeSegment
from src.timefmt import format_timestamp

#: Speed threshold below which we call the vehicle "stopped" (kph).
_STOPPED_SPEED_KPH = 1.0

#: Minimum prior speed (kph) so we don't fire on every brief drift to zero
#: in stop-and-go. Operator wants meaningful stops, not vibration.
_MIN_PRE_STOP_SPEED_KPH = 8.0

#: Minimum time (s) the vehicle must hold zero speed for the transition to
#: register — drops out a one-tick zero-crossing during rough deceleration.
_MIN_STOP_DURATION_S = 2.0


def detect_stops(
    segmented: pd.DataFrame,
    mode_segments: list[ModeSegment],
) -> list[DetectedEvent]:
    """One event per ``rolling → stopped → held`` transition."""
    del mode_segments
    speed_col = "obd:SPEED"
    if speed_col not in segmented.columns or segmented.empty:
        return []
    speed = pd.to_numeric(segmented[speed_col], errors="coerce").ffill()
    timestamps = pd.to_datetime(segmented[TIMESTAMP_COLUMN], utc=True)
    is_stopped = (speed <= _STOPPED_SPEED_KPH).fillna(False).to_numpy(dtype=bool)
    values = speed.to_numpy(dtype=float, na_value=np.nan)

    events: list[DetectedEvent] = []
    # Every stopped run is [start, end) from one diff over the padded mask; a
    # run is walked once, never re-scanned from its first row.
    edges = np.diff(np.concatenate(([False], is_stopped, [False])).astype(np.int8))
    # Index of the newest row at or before each row whose speed is above the
    # pre-stop floor (-1: none yet), so a run's pre-stop speed is one lookup.
    rolling = np.where(values > _MIN_PRE_STOP_SPEED_KPH, np.arange(len(values)), -1)
    last_rolling = np.maximum.accumulate(rolling)
    for start, end in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1), strict=True):
        idx = int(start)
        run_end = int(end)
        # Pre-stop speed: the most recent above-threshold speed value we saw.
        # Skip the case where the session opens stopped (no prior motion).
        before = int(last_rolling[idx - 1]) if idx > 0 else -1
        if before < 0:
            continue
        pre_speed = float(values[before])
        duration = (timestamps.iloc[run_end - 1] - timestamps.iloc[idx]).total_seconds()
        if duration >= _MIN_STOP_DURATION_S:
            events.append(
                DetectedEvent(
                    timestamp=format_timestamp(timestamps.iloc[idx]),
                    kind="stop",
                    fields={
                        "pre_stop_speed_kph": round(float(pre_speed), 2),
                        "stopped_duration_seconds": round(float(duration), 2),
                    },
                )
            )
    return events
