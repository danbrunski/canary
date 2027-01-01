"""The process that builds live feature rows, and what happens when it fails (D03.75).

Building a row is ~100 ms of pandas a tick on a Pi 5, so a child process does it.
On 2027-01-01 one build passed its 3 s limit, the child was dropped for good, and the
daemon built every row itself, on its event loop, for the six hours that were left.
``/status`` did not show it. So now:

- a failed child is replaced, in the background, after a wait that doubles each time;
- until the new child is ready, rows are built in a thread and never on the event loop;
- :meth:`FeatureProcess.status` says whether the child is in use, and every failure.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Executor, Future, ProcessPoolExecutor
from typing import Any, Literal

from src.features.live import BuiltLiveTick, PreparedLiveTick, build_prepared_live_tick, warm_up

log = logging.getLogger(__name__)

#: A build slower than this many tick periods has failed (never under the minimum).
TIMEOUT_TICKS = 3.0
MIN_TIMEOUT_SECONDS = 2.0
#: The first build also pays for the child importing pandas.
STARTUP_TIMEOUT_SECONDS = 15.0
#: A replacement imports pandas while other rows are built here, so it may take longer.
WARM_UP_TIMEOUT_SECONDS = 60.0
#: The wait before a replacement, doubled for each failure in a row.
FIRST_RETRY_SECONDS = 5.0
MAX_RETRY_SECONDS = 600.0
#: A child that worked for this long starts the waits over when it fails.
STABLE_SECONDS = 600.0

Failure = Literal["timeout", "error", "start"]


def spawn_feature_executor() -> Executor:
    """One process, spawned: a fork would copy the daemon's threads' locks."""
    import multiprocessing

    return ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))


class FeatureProcess:
    """Builds rows in a child process, and in a thread while there is none.

    Only the event loop calls it. ``spawn``, ``build`` and ``clock`` are for tests."""

    def __init__(
        self,
        *,
        interval_seconds: float,
        spawn: Callable[[], Executor] = spawn_feature_executor,
        build: Callable[[PreparedLiveTick], BuiltLiveTick] = build_prepared_live_tick,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._timeout = max(MIN_TIMEOUT_SECONDS, interval_seconds * TIMEOUT_TICKS)
        self._spawn = spawn
        self._build = build
        self._clock = clock
        self._failures: Counter[str] = Counter()
        self._failures_in_a_row = 0
        self._built_in_thread = 0
        self._restarts = 0
        self._retry_at = 0.0
        self._closed = False
        #: The replacement importing pandas, and since when.
        self._warming: tuple[Executor, Future[None], float] | None = None
        #: When the child in use answered first; ``None`` before that.
        self._working_since: float | None = None
        self._executor: Executor | None = spawn()

    async def build(self, prepared: PreparedLiveTick, *, tick: int) -> BuiltLiveTick:
        self._look_after_replacement()
        executor = self._executor
        if executor is not None:
            limit = STARTUP_TIMEOUT_SECONDS if self._working_since is None else self._timeout
            try:
                built = await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(executor, self._build, prepared),
                    timeout=limit,
                )
            except TimeoutError:
                self._fail("timeout", f"no row for tick {tick} in {limit:g} s")
            except Exception:  # noqa: BLE001 — live inference is best-effort
                self._fail("error", f"tick {tick}", with_traceback=True)
            else:
                if self._working_since is None:
                    self._working_since = self._clock()
                return built
        # A tick without the child must still move the source's state forward.
        self._built_in_thread += 1
        return await asyncio.to_thread(self._build, prepared)

    def status(self) -> dict[str, Any]:
        """``/status`` ``detectors.inference.feature_process``."""
        waiting = self._executor is None and self._warming is None and not self._closed
        return {
            "running": self._executor is not None,
            "failures": dict(sorted(self._failures.items())),
            "restarts": self._restarts,
            "built_in_thread": self._built_in_thread,
            "next_start_in_seconds": (
                round(max(0.0, self._retry_at - self._clock()), 1) if waiting else None
            ),
        }

    def close(self, *, wait: bool) -> None:
        """End the child. ``wait=False`` stops a build that is still running."""
        self._closed = True
        if self._warming is not None:
            _drop(self._warming[0])
            self._warming = None
        executor, self._executor = self._executor, None
        if executor is None:
            return
        if wait:
            executor.shutdown(wait=True, cancel_futures=True)
        else:
            _drop(executor)

    def _look_after_replacement(self) -> None:
        """Start a replacement when one is due, and take it into use once it is ready."""
        if self._executor is not None or self._closed:
            return
        if self._warming is None:
            if self._clock() < self._retry_at:
                return
            try:
                executor = self._spawn()
                self._warming = (executor, executor.submit(warm_up), self._clock())
            except Exception:  # noqa: BLE001 — try again later
                self._fail("start", "could not start it", with_traceback=True)
            return
        executor, ready, began = self._warming
        if not ready.done():
            if self._clock() - began > WARM_UP_TIMEOUT_SECONDS:
                self._warming = None
                _drop(executor)
                self._fail("start", f"not ready in {WARM_UP_TIMEOUT_SECONDS:g} s")
            return
        self._warming = None
        problem = ready.exception()
        if problem is not None:
            _drop(executor)
            self._fail("start", f"{type(problem).__name__}: {problem}")
            return
        self._executor = executor
        self._working_since = self._clock()
        self._restarts += 1
        log.info("the feature process is running again (restart %d)", self._restarts)

    def _fail(self, kind: Failure, why: str, *, with_traceback: bool = False) -> None:
        now = self._clock()
        if self._working_since is not None and now - self._working_since >= STABLE_SECONDS:
            self._failures_in_a_row = 0
        delay = min(MAX_RETRY_SECONDS, FIRST_RETRY_SECONDS * 2.0**self._failures_in_a_row)
        self._failures_in_a_row += 1
        self._failures[kind] += 1
        self._retry_at = now + delay
        self._working_since = None
        executor, self._executor = self._executor, None
        if executor is not None:
            _drop(executor)
        log.error(
            "the feature process failed (%s: %s); rows are built in a thread, and it is "
            "started again in %g s",
            kind,
            why,
            delay,
            exc_info=with_traceback,
        )


def _drop(executor: Executor) -> None:
    """End an executor's process without waiting for the build it may be in."""
    processes = list((getattr(executor, "_processes", None) or {}).values())
    executor.shutdown(wait=False, cancel_futures=True)
    for process in processes:
        try:
            process.terminate()
        except Exception:  # noqa: BLE001 — already gone is the goal
            log.debug("the feature process had already exited", exc_info=True)


__all__ = ["FeatureProcess", "spawn_feature_executor"]
