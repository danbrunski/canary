"""How long Python's garbage collector stops the daemon, and what prevents it (H10.1, H10.2).

A full collection walks every tracked object while holding the interpreter
lock, so every thread in the daemon waits for it. The live pipeline keeps about
400,000 objects, nearly all built once at startup. Python starts a full pass
whenever new survivors pass a quarter of the old ones, which on the truck is
about once a minute. The 2026-12-26 to 12-28 captures stopped for about 270 ms
at that spacing, in every source at once.

:class:`GcPauses` times every pass, so a stall in a drive can be matched to a
pass or shown not to be one. :func:`watch_gc_pauses` is the daemon's one task
for it: it waits for startup to finish, then collects once and *freezes* what
is left, so later passes do not walk the startup objects again.

A frozen object is still freed the moment nothing refers to it. Only a
reference cycle among frozen objects would leak, and startup builds those once.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import time
from collections.abc import Callable, MutableSequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from src.collection.reconnect import wait_for_stop_or_timeout

if TYPE_CHECKING:
    from src.startup import StartupTimeline

log = logging.getLogger(__name__)

#: A pass this long is a stall worth naming: H10's budget for a late reading.
LONG_PAUSE_MS = 20.0
#: How many long pauses are kept for ``/status``. The log has all of them.
RECENT_LONG_PAUSES = 64
#: From the end of startup to the freeze, so the first inference ticks have
#: built what they keep.
SETTLE_SECONDS = 5.0
#: How often the watcher looks at the startup stages, then at new long pauses.
CHECK_SECONDS = 1.0
REPORT_SECONDS = 10.0
#: Startup stages the freeze does not wait for: a parked truck or a desk
#: daemon may never store a record.
_NOT_BUILDING = frozenset({"first_record_stored"})


class Collector(Protocol):
    """The part of the :mod:`gc` module used here, so a test can stand in for it."""

    @property
    def callbacks(self) -> MutableSequence[Any]: ...

    def collect(self) -> int: ...

    def freeze(self) -> None: ...

    def unfreeze(self) -> None: ...

    def get_freeze_count(self) -> int: ...


@dataclass(frozen=True)
class LongPause:
    """One pass of at least :data:`LONG_PAUSE_MS`: when it began (epoch) and its length."""

    at: float
    ms: float
    generation: int

    def to_dict(self) -> dict[str, Any]:
        return {"at": _iso(self.at), "ms": round(self.ms, 1), "generation": self.generation}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


class GcPauses:
    """Times every collection in this process.

    The callback runs inside the collector, on whichever thread allocated the
    object that triggered it, possibly in the middle of a log write. So it only
    adds to counters: it never logs or takes a lock. The long pauses are a
    tuple replaced whole, because a collection can start while a reader is
    copying them.
    """

    def __init__(
        self,
        *,
        collector: Collector = gc,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._gc = collector
        self._clock = clock
        self._wall_clock = wall_clock
        self._pass_began: float | None = None
        self._passes: dict[int, dict[str, float]] = {}
        self._long: tuple[LongPause, ...] = ()
        self._long_total = 0
        self._frozen: dict[str, Any] | None = None
        self._longest_since_freeze = 0.0

    @property
    def timing(self) -> bool:
        return self._on_gc in self._gc.callbacks

    def start(self) -> None:
        """Time every pass from here on (idempotent)."""
        if not self.timing:
            self._gc.callbacks.append(self._on_gc)

    def stop(self) -> None:
        """Stop timing, and give frozen objects back to the collector."""
        if self.timing:
            self._gc.callbacks.remove(self._on_gc)
        if self._frozen is not None:
            self._gc.unfreeze()
            self._frozen = None

    def _on_gc(self, phase: str, info: dict[str, int]) -> None:
        if phase == "start":
            self._pass_began = self._clock()
            return
        if self._pass_began is None:
            return  # timing began part-way through this pass
        ms = (self._clock() - self._pass_began) * 1000.0
        self._pass_began = None
        generation = info["generation"]
        row = self._passes.setdefault(
            generation, {"count": 0, "total_ms": 0.0, "max_ms": 0.0, "last_ms": 0.0}
        )
        row["count"] += 1
        row["total_ms"] += ms
        row["max_ms"] = max(row["max_ms"], ms)
        row["last_ms"] = ms
        self._longest_since_freeze = max(self._longest_since_freeze, ms)
        if ms >= LONG_PAUSE_MS:
            pause = LongPause(at=self._wall_clock() - ms / 1000.0, ms=ms, generation=generation)
            self._long = (*self._long, pause)[-RECENT_LONG_PAUSES:]
            self._long_total += 1

    def freeze(self) -> None:
        """Collect once, then exempt every surviving object from later passes.

        This stops the daemon for one full pass, the last long one it should
        have. That pass is also the measurement: its length on the Pi is what
        each stall was costing if the collector caused them.
        """
        began = self._clock()
        self._gc.collect()
        collect_ms = (self._clock() - began) * 1000.0
        self._gc.freeze()
        self._longest_since_freeze = 0.0
        self._frozen = {
            "at": _iso(self._wall_clock()),
            "objects": self._gc.get_freeze_count(),
            "collect_ms": round(collect_ms, 1),
        }
        log.info("startup objects frozen: later collections skip them", extra=self._frozen)

    def long_pauses_after(self, seen: int) -> tuple[int, tuple[LongPause, ...]]:
        """The long pauses past the first ``seen``, and the count to pass next time."""
        total, pauses = self._long_total, self._long
        fresh = min(total - seen, len(pauses))
        return total, pauses[len(pauses) - fresh :]

    def snapshot(self) -> dict[str, Any]:
        """The ``gc`` block of ``GET /status``. ``frozen`` is ``null`` until the freeze."""
        frozen = self._frozen
        return {
            "timing": self.timing,
            "passes": {
                str(generation): {
                    "count": int(row["count"]),
                    **{name: round(row[name], 1) for name in ("total_ms", "max_ms", "last_ms")},
                }
                for generation, row in sorted(self._passes.copy().items())
            },
            "long_pause_ms": LONG_PAUSE_MS,
            "long_pauses_total": self._long_total,
            "long_pauses": [pause.to_dict() for pause in self._long],
            "frozen": (
                None
                if frozen is None
                else {**frozen, "longest_ms_since": round(self._longest_since_freeze, 1)}
            ),
        }


async def watch_gc_pauses(
    pauses: GcPauses,
    timeline: StartupTimeline,
    stop_event: asyncio.Event,
    *,
    check_seconds: float = CHECK_SECONDS,
    settle_seconds: float = SETTLE_SECONDS,
    report_seconds: float = REPORT_SECONDS,
) -> None:
    """Time collections, freeze once startup has finished, then log each long pause.

    Owns the timing from start to end, so a daemon that stops leaves the
    process as it found it (tests run many daemons in one process).
    """
    pauses.start()
    seen = 0
    try:
        while set(timeline.pending()) - _NOT_BUILDING:
            if await wait_for_stop_or_timeout(stop_event, check_seconds):
                return
        if await wait_for_stop_or_timeout(stop_event, settle_seconds):
            return
        pauses.freeze()
        while True:
            seen, fresh = pauses.long_pauses_after(seen)
            for pause in fresh:
                log.info(
                    "garbage collection stopped the daemon for %.0f ms",
                    pause.ms,
                    extra=pause.to_dict(),
                )
            if await wait_for_stop_or_timeout(stop_event, report_seconds):
                return
    finally:
        pauses.stop()


__all__ = [
    "LONG_PAUSE_MS",
    "RECENT_LONG_PAUSES",
    "GcPauses",
    "LongPause",
    "watch_gc_pauses",
]
