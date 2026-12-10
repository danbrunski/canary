"""R29.12: the registry every daemon task is spawned through.

What ``run_daemon``'s old ``_cancel_all`` tuple did by hand (R03.11) and what
the registry adds: a task spawned without a teardown step is still ended, and
named, instead of outliving shutdown. The order the daemon's own tasks are
started and ended in is pinned in ``tests/test_daemon_task_order.py``.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from src.daemon.tasks import Group, TaskRegistry


async def _forever(log: list[str], name: str) -> None:
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        log.append(name)
        raise


async def _settled() -> None:
    await asyncio.sleep(0)


async def test_spawn_names_the_task_and_refuses_a_second_of_the_same_name() -> None:
    log: list[str] = []
    tasks = TaskRegistry()
    task = tasks.spawn("poll", _forever(log, "poll"))
    assert task.get_name() == "poll" and tasks.get("poll") is task
    assert tasks.names() == ("poll",)
    with pytest.raises(ValueError, match="'poll' is already registered"):
        tasks.spawn("poll", _forever(log, "again"))
    with pytest.raises(KeyError):
        tasks.get("missing")
    await tasks.cancel(Group.BACKGROUND)


async def test_cancel_goes_group_by_group_and_in_spawn_order_within_one() -> None:
    log: list[str] = []
    tasks = TaskRegistry()
    tasks.spawn("brain", _forever(log, "brain"), group=Group.SCHEDULER)
    tasks.spawn("a", _forever(log, "a"))
    tasks.spawn("b", _forever(log, "b"))
    tasks.spawn("c", _forever(log, "c"))
    await _settled()
    await tasks.cancel(Group.BACKGROUND, Group.SCHEDULER)
    # The brain was spawned first and is cancelled last: that is the daemon's order.
    assert log == ["a", "b", "c", "brain"]
    assert tasks.names(Group.SCHEDULER) == ("brain",)


async def test_cancel_lets_a_tasks_own_failure_through_and_stops_there() -> None:
    log: list[str] = []
    tasks = TaskRegistry()

    async def crashes() -> None:
        raise RuntimeError("poller died")

    tasks.spawn("crashed", crashes())
    tasks.spawn("after", _forever(log, "after"))
    await _settled()
    with pytest.raises(RuntimeError, match="poller died"):
        await tasks.cancel(Group.BACKGROUND)
    assert log == []  # the task after it was never reached, as with the old tuple
    await tasks.cancel_all()  # ...and the net still ends it
    assert log == ["after"]


async def test_wait_ended_collects_a_failure_instead_of_raising_it() -> None:
    tasks = TaskRegistry()

    async def boom() -> None:
        raise RuntimeError("collector boom")

    async def quiet() -> None:
        return None

    failed = tasks.spawn("boom", boom(), group=Group.ON_STOP)
    tasks.spawn("quiet", quiet(), group=Group.ON_STOP)
    await tasks.wait_ended(Group.ON_STOP)
    assert isinstance(failed.exception(), RuntimeError)


async def test_join_or_cancel_waits_for_a_task_that_returns_and_cancels_one_that_does_not() -> None:
    log: list[str] = []
    tasks = TaskRegistry()
    stop = asyncio.Event()

    async def returns_on_stop() -> None:
        await stop.wait()
        log.append("returned")

    finished = tasks.spawn("quick", returns_on_stop(), group=Group.INFERENCE)
    stop.set()
    await tasks.join_or_cancel(Group.INFERENCE, timeout=1.0)
    assert log == ["returned"] and finished.done() and not finished.cancelled()

    stuck = tasks.spawn("stuck", _forever(log, "stuck"), group=Group.INFERENCE)
    await _settled()
    await tasks.join_or_cancel(Group.INFERENCE, timeout=0.05)
    assert log == ["returned", "stuck"] and stuck.cancelled()


async def test_a_task_spawned_without_a_teardown_step_is_ended_and_named(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The defect the registry removes: a new task needed an edit to a tuple,
    and a missed one outlived shutdown. Now the net catches it."""
    log: list[str] = []
    tasks = TaskRegistry()
    ended = tasks.spawn("ended", _forever(log, "ended"))
    tasks.spawn("forgotten", _forever(log, "forgotten"), group=Group.SCHEDULER)
    tasks.spawn("also_forgotten", _forever(log, "also_forgotten"))
    await _settled()
    await tasks.cancel(Group.BACKGROUND)  # the step that knows only the groups it names
    assert log == ["ended", "also_forgotten"] and ended.cancelled()
    log.clear()

    with caplog.at_level(logging.WARNING, logger="src.daemon.tasks"):
        await tasks.cancel_all()

    assert log == ["forgotten"]
    assert [r.getMessage() for r in caplog.records] == [
        "task 'forgotten' (scheduler) outlived its teardown step; cancelling"
    ]


async def test_cancel_all_after_a_complete_teardown_finds_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    log: list[str] = []
    tasks = TaskRegistry()
    tasks.spawn("a", _forever(log, "a"))
    await _settled()
    await tasks.cancel(Group.BACKGROUND)
    with caplog.at_level(logging.WARNING, logger="src.daemon.tasks"):
        await tasks.cancel_all()
    assert caplog.records == []
