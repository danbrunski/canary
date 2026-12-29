"""When the daemon stopped, read back from what it stored (H10.4).

A stalled daemon stores nothing, so a channel recorded at an even, fast rate
shows each stall as a hole. A stalled *Pi* would leave the same hole; the CAN
rows tell them apart, because the kernel stamps each frame as it arrives. Frames
stamped inside a hole mean the Pi was running and only the daemon had stopped.

The CAN rows show a second thing: how long the bus was silent in the store.
Frames wait in the socket's buffer through a stall and are lost once it is full,
so a silence is frames that were never recorded (H10.3).

The definitions are the ones behind the 2026-12-29 baseline (268 stalls in 4.3
hours of captures), so a count made after a change compares with it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import numpy.typing as npt

from src.preprocessing.loader import read_session

Stamps = npt.NDArray[np.float64]

#: The HAT's first analog port, stored every 10 ms.
DEFAULT_CHANNEL = "PORT_V1_VOLTAGE"
#: A hole this long is a stall. The channel's own spacing reaches ~20 ms.
STALL_SECONDS = 0.060
#: Holes closer together than this are one stall: a record or two gets out
#: while the daemon catches up.
MERGE_SECONDS = 0.100
#: A hole this long is counted apart. It is a reader that restarted or a session
#: that paused as often as it is a stall.
LONG_HOLE_SECONDS = 1.0
#: No stored CAN frame for this long: several ids arrive every 10 ms.
CAN_SILENCE_SECONDS = 0.020
#: The widest usual spacing a channel can have and still show a 60 ms hole.
MAX_SPACING_SECONDS = 0.020
MIN_SAMPLES = 100
#: How far a collection may lie from a stall and still be its cause: the
#: stall's edges are only known to a sample either side.
MATCH_SLACK_SECONDS = 0.050


class StallsRefusedError(ValueError):
    """The session cannot show a stall, which is not the same as having none."""


@dataclass(frozen=True)
class Stall:
    """One stop, from the last sample before it to the first after (epoch seconds)."""

    start: float
    end: float

    @property
    def ms(self) -> float:
        return (self.end - self.start) * 1000.0


@dataclass(frozen=True)
class StallReport:
    session: str
    channel: str
    span_seconds: float
    stalls: tuple[Stall, ...]
    #: Holes of :data:`LONG_HOLE_SECONDS` or more, not counted as stalls.
    long_holes: int
    #: Total and count of the silences in the stored bus; ``None`` when the
    #: session has no CAN rows, which says nothing about lost frames.
    can_silent_seconds: float | None
    can_silences: int | None

    @property
    def per_hour(self) -> float:
        return len(self.stalls) / (self.span_seconds / 3600.0)

    def longer_than(self, ms: float) -> int:
        return sum(stall.ms > ms for stall in self.stalls)


@dataclass(frozen=True)
class PauseMatch:
    """Stalls set beside the garbage collector's own record of its long pauses."""

    explained: tuple[Stall, ...]
    unexplained: tuple[Stall, ...]
    #: Stalls before the oldest pause given: ``/status`` keeps a limited list,
    #: so nothing can be said about these.
    before_the_record: int


def find_stalls(stamps: Stamps) -> tuple[tuple[Stall, ...], int]:
    """The stalls in one evenly recorded channel's sorted ``stamps`` (epoch
    seconds), and how many holes were too long to call one."""
    gaps = np.diff(stamps)
    found: list[Stall] = []
    for index in np.flatnonzero((gaps > STALL_SECONDS) & (gaps < LONG_HOLE_SECONDS)):
        start, end = float(stamps[index]), float(stamps[index + 1])
        if found and start - found[-1].end < MERGE_SECONDS:
            found[-1] = Stall(found[-1].start, end)
        else:
            found.append(Stall(start, end))
    return tuple(found), int(np.count_nonzero(gaps >= LONG_HOLE_SECONDS))


def can_silence(stamps: Stamps) -> tuple[float, int]:
    """Seconds with no stored CAN frame, and how many times that happened."""
    gaps = np.diff(stamps)
    silent = gaps[(gaps > CAN_SILENCE_SECONDS) & (gaps < LONG_HOLE_SECONDS)]
    return float(silent.sum()), int(silent.size)


def measure(session_dir: Path, *, channel: str = DEFAULT_CHANNEL) -> StallReport:
    """Every stall in one stored session.

    Refuses a session that has too little of ``channel``, or has it too slowly
    to show a stall: "0 stalls" there would be an answer about nothing.
    """
    frame = read_session(
        session_dir,
        filters=[[("channel", "==", channel)], [("source", "==", "can")]],
        columns=[],
    )
    seconds = frame["timestamp"].astype("int64").to_numpy() / _units_per_second(frame)
    is_can = (frame["source"] == "can").to_numpy()
    stamps = np.sort(seconds[~is_can])
    if stamps.size < MIN_SAMPLES:
        raise StallsRefusedError(
            f"{session_dir.name}: {stamps.size} samples of {channel}, needs {MIN_SAMPLES}"
        )
    spacing = float(np.median(np.diff(stamps)))
    if spacing > MAX_SPACING_SECONDS:
        raise StallsRefusedError(
            f"{session_dir.name}: {channel} is stored every {spacing * 1000:.0f} ms, too slowly to "
            f"show a stall (needs {MAX_SPACING_SECONDS * 1000:.0f} ms or faster)"
        )
    stalls, long_holes = find_stalls(stamps)
    bus = np.sort(seconds[is_can])
    silent, silences = can_silence(bus) if bus.size else (None, None)
    return StallReport(
        session=session_dir.name,
        channel=channel,
        span_seconds=float(stamps[-1] - stamps[0]),
        stalls=stalls,
        long_holes=long_holes,
        can_silent_seconds=silent,
        can_silences=silences,
    )


def _units_per_second(frame: Any) -> float:
    unit = getattr(frame["timestamp"].dtype, "unit", "ns")
    return {"s": 1.0, "ms": 1e3, "us": 1e6, "ns": 1e9}[unit]


def match_pauses(stalls: Sequence[Stall], pauses: Iterable[Mapping[str, Any]]) -> PauseMatch:
    """Which ``stalls`` a garbage collection explains.

    ``pauses`` is ``/status``'s ``gc.long_pauses``: ``at`` (ISO time the pass
    began) and ``ms``.
    """
    spans = sorted(
        (begin, begin + float(pause["ms"]) / 1000.0)
        for pause in pauses
        for begin in [datetime.fromisoformat(str(pause["at"])).timestamp()]
    )
    if not spans:
        return PauseMatch((), (), len(stalls))
    covered = [stall for stall in stalls if stall.end + MATCH_SLACK_SECONDS >= spans[0][0]]
    explained = [
        stall
        for stall in covered
        if any(
            begin <= stall.end + MATCH_SLACK_SECONDS and end >= stall.start - MATCH_SLACK_SECONDS
            for begin, end in spans
        )
    ]
    return PauseMatch(
        explained=tuple(explained),
        unexplained=tuple(stall for stall in covered if stall not in explained),
        before_the_record=len(stalls) - len(covered),
    )


__all__ = [
    "DEFAULT_CHANNEL",
    "PauseMatch",
    "Stall",
    "StallReport",
    "StallsRefusedError",
    "can_silence",
    "find_stalls",
    "match_pauses",
    "measure",
]
