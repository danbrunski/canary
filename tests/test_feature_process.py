"""The process that builds live feature rows, when it fails (D03.75)."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from typing import Any, cast

import pytest

from src.daemon import feature_process
from src.daemon.feature_process import (
    FIRST_RETRY_SECONDS,
    MAX_RETRY_SECONDS,
    STABLE_SECONDS,
    WARM_UP_TIMEOUT_SECONDS,
    FeatureProcess,
)
from src.features.live import BuiltLiveTick, PreparedLiveTick

PREPARED = cast(PreparedLiveTick, object())
ROW = cast(BuiltLiveTick, object())


class _Child(Executor):
    """A child process, faked: it does what ``does`` says, in its own thread."""

    def __init__(self, does: str = "work", warm: bool = True) -> None:
        self.does, self.warm, self.stopped = does, warm, False
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="child")

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
        if not args:  # the warm-up
            future: Future[Any] = Future()
            if self.warm:
                future.set_result(None)
            return future
        if self.does == "hang":
            return Future()
        if self.does == "break":
            broken: Future[Any] = Future()
            broken.set_exception(RuntimeError("the child is gone"))
            return broken
        return self._pool.submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        self.stopped = True
        self._pool.shutdown(wait=wait, cancel_futures=cancel_futures)


class _Rig:
    def __init__(self, *children: _Child | Exception) -> None:
        self.now = 1000.0
        self.children = list(children)
        self.threads: list[str] = []
        self.process = FeatureProcess(
            interval_seconds=1.0, spawn=self._spawn, build=self._build, clock=lambda: self.now
        )

    def _spawn(self) -> Executor:
        child = self.children.pop(0)
        if isinstance(child, Exception):
            raise child
        return child

    def _build(self, _prepared: PreparedLiveTick) -> BuiltLiveTick:
        self.threads.append(threading.current_thread().name)
        return ROW

    async def tick(self) -> str:
        """Build a row, and say where: in the child, or in a thread of the daemon."""
        assert await self.process.build(PREPARED, tick=1) is ROW
        assert self.threads[-1] != threading.main_thread().name, "built on the event loop"
        return "child" if self.threads[-1].startswith("child") else "thread"


@pytest.fixture(autouse=True)
def _short_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feature_process, "STARTUP_TIMEOUT_SECONDS", 0.05)


@pytest.mark.parametrize(("does", "kind"), [("hang", "timeout"), ("break", "error")])
async def test_a_failed_child_is_replaced_and_its_row_is_not_lost(does: str, kind: str) -> None:
    first, second = _Child(does), _Child()
    rig = _Rig(first, second)
    assert await rig.tick() == "thread"
    assert first.stopped
    status = rig.process.status()
    assert status == {
        "running": False,
        "failures": {kind: 1},
        "restarts": 0,
        "built_in_thread": 1,
        "next_start_in_seconds": FIRST_RETRY_SECONDS,
    }
    rig.now += FIRST_RETRY_SECONDS - 0.1
    assert await rig.tick() == "thread"
    assert rig.children == [second], "started before its time"
    rig.now += 0.1
    await rig.tick()  # starts the replacement
    assert await rig.tick() == "child"
    status = rig.process.status()
    assert (status["running"], status["restarts"], status["next_start_in_seconds"]) == (
        True,
        1,
        None,
    )


async def test_rows_do_not_wait_for_a_replacement_that_is_still_starting() -> None:
    slow = _Child(warm=False)
    rig = _Rig(_Child("break"), slow, _Child())
    await rig.tick()
    rig.now += FIRST_RETRY_SECONDS
    assert [await rig.tick() for _ in range(3)] == ["thread"] * 3
    assert not slow.stopped
    rig.now += WARM_UP_TIMEOUT_SECONDS + 1
    assert await rig.tick() == "thread"
    assert slow.stopped
    assert rig.process.status()["failures"] == {"error": 1, "start": 1}


async def test_each_failure_in_a_row_doubles_the_wait_up_to_a_limit() -> None:
    rig = _Rig(_Child("break"), *(OSError("no memory") for _ in range(12)))
    await rig.tick()
    waits = []
    for _ in range(9):
        waits.append(rig.process.status()["next_start_in_seconds"])
        rig.now += waits[-1]
        await rig.tick()
    assert waits[:4] == [5.0, 10.0, 20.0, 40.0]
    assert waits[-1] == MAX_RETRY_SECONDS


@pytest.mark.parametrize(("worked_for", "wait"), [(STABLE_SECONDS, 5.0), (10.0, 10.0)])
async def test_a_child_that_worked_for_long_starts_the_waits_over(
    worked_for: float, wait: float
) -> None:
    second = _Child()
    rig = _Rig(_Child("break"), second)
    await rig.tick()
    rig.now += FIRST_RETRY_SECONDS
    await rig.tick()
    assert await rig.tick() == "child"
    rig.now += worked_for
    second.does = "break"
    await rig.tick()
    assert rig.process.status()["next_start_in_seconds"] == wait


@pytest.mark.parametrize("wait", [True, False])
async def test_nothing_is_started_after_close(wait: bool) -> None:
    child = _Child()
    rig = _Rig(child)
    assert await rig.tick() == "child"
    rig.process.close(wait=wait)
    assert child.stopped
    rig.now += MAX_RETRY_SECONDS
    assert await rig.tick() == "thread"
    assert rig.process.status()["running"] is False


async def test_close_ends_a_replacement_that_is_still_starting() -> None:
    slow = _Child(warm=False)
    rig = _Rig(_Child("break"), slow)
    await rig.tick()
    rig.now += FIRST_RETRY_SECONDS
    await rig.tick()
    rig.process.close(wait=True)
    assert slow.stopped


async def test_a_cancelled_tick_is_not_a_failure() -> None:
    rig = _Rig(_Child("hang"))
    building = asyncio.create_task(rig.process.build(PREPARED, tick=1))
    await asyncio.sleep(0)
    building.cancel()
    with pytest.raises(asyncio.CancelledError):
        await building
    assert rig.process.status()["failures"] == {}
    rig.process.close(wait=False)


async def test_a_real_process_is_replaced_after_it_is_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one test with real processes: the pool's own failure and recovery."""
    monkeypatch.setattr(feature_process, "STARTUP_TIMEOUT_SECONDS", 30.0)
    now = [0.0]
    process = FeatureProcess(interval_seconds=10.0, build=_echo, clock=lambda: now[0])
    try:
        item, row = cast(PreparedLiveTick, 7), cast(BuiltLiveTick, 7)
        assert await process.build(item, tick=1) == row
        for child in list(process._executor._processes.values()):  # type: ignore[union-attr]
            child.kill()
            child.join()
        assert await process.build(item, tick=2) == row
        assert process.status()["failures"] == {"error": 1}
        now[0] += FIRST_RETRY_SECONDS
        for tick in range(3, 600):
            await process.build(item, tick=tick)
            if process.status()["running"]:
                break
            await asyncio.sleep(0.05)
        assert process.status()["restarts"] == 1
        assert await process.build(item, tick=600) == row
    finally:
        process.close(wait=False)


def _echo(prepared: PreparedLiveTick) -> BuiltLiveTick:
    return cast(BuiltLiveTick, prepared)
