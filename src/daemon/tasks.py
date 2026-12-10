"""The daemon's background tasks, owned in one place (R29.12).

``run_daemon`` used to create its tasks at four sites and cancel them from a
separate tuple in ``finally``: adding a task meant two edits, and a missed one
outlived shutdown. Every task the daemon starts is now spawned through a
:class:`TaskRegistry`, so the registry knows what is running when shutdown
begins, and :meth:`TaskRegistry.cancel_all` is the net that catches whatever a
teardown step did not.

Teardown is **not** one reverse-order sweep, and it is not meant to be: it is
interleaved with steps that are not tasks (the capture autostart, the capture
stop, the trip-end fallback, the event log), so ``run_daemon`` ends one
:class:`Group` at a time, between them. The order inside the groups is the
order the daemon has always used; ``tests/test_daemon_task_order.py`` pins it.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Coroutine
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)


class Group(enum.Enum):
    """How shutdown ends a task. A task joins exactly one group when spawned."""

    #: Ends by itself once the stop event is set: the collectors and the stop
    #: waiter. Joined without a bound, never cancelled; failures are collected.
    ON_STOP = "on_stop"
    #: The telemetry drain. Joined by ``run_daemon`` under its own bound (after
    #: the queue has emptied) and cancelled only past it.
    DRAIN = "drain"
    #: Pollers, the retention sweeper, the online-training scheduler and the
    #: hot-reloaders: cancelled and awaited, in the order they were spawned.
    BACKGROUND = "background"
    #: Cancelled after every ``BACKGROUND`` task. The brain scheduler is spawned
    #: before the two hot-reloaders but has always been cancelled after them.
    SCHEDULER = "scheduler"
    #: Live inference. Returns on the stop event by itself; joined for a bound,
    #: then cancelled.
    INFERENCE = "inference"


@dataclass(frozen=True)
class _Entry:
    name: str
    task: asyncio.Task[Any]
    group: Group


class TaskRegistry:
    """Every task a daemon run starts, by name and :class:`Group`, in spawn order."""

    def __init__(self) -> None:
        self._entries: list[_Entry] = []

    def spawn(
        self, name: str, coro: Coroutine[Any, Any, Any], *, group: Group = Group.BACKGROUND
    ) -> asyncio.Task[Any]:
        """Create the task and register it. ``name`` is also the asyncio task name."""
        try:
            self._check_new(name)
        except ValueError:
            coro.close()  # never started: say nothing about a coroutine never awaited
            raise
        return self.adopt(name, asyncio.create_task(coro, name=name), group=group)

    def adopt(self, name: str, task: asyncio.Task[Any], *, group: Group) -> asyncio.Task[Any]:
        """Register a task created elsewhere (the pipeline's, in the same
        loop turn it was created in, so nothing can orphan it)."""
        self._check_new(name)
        self._entries.append(_Entry(name, task, group))
        return task

    def _check_new(self, name: str) -> None:
        if any(entry.name == name for entry in self._entries):
            raise ValueError(f"a task named {name!r} is already registered")

    def get(self, name: str) -> asyncio.Task[Any]:
        for entry in self._entries:
            if entry.name == name:
                return entry.task
        raise KeyError(name)

    def names(self, group: Group | None = None) -> tuple[str, ...]:
        """Registered names in spawn order, or just ``group``'s."""
        return tuple(e.name for e in self._entries if group is None or e.group is group)

    def _tasks(self, group: Group) -> list[asyncio.Task[Any]]:
        return [entry.task for entry in self._entries if entry.group is group]

    async def wait_ended(self, group: Group) -> None:
        """Wait for ``group``'s tasks to end by themselves. A task's own
        failure is left on the task, not raised here."""
        await asyncio.gather(*self._tasks(group), return_exceptions=True)

    async def join_or_cancel(self, group: Group, *, timeout: float) -> None:
        """Give each task of ``group`` ``timeout`` seconds to return, then
        cancel and await it. A task's own exception propagates."""
        for task in self._tasks(group):
            try:
                await asyncio.wait_for(task, timeout=timeout)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def cancel(self, *groups: Group) -> None:
        """Cancel and await each task of each group, group by group in the
        order given and in spawn order within one. A task's own
        ``CancelledError`` is ignored; any other exception it ended with
        propagates, and the tasks after it are left running."""
        for group in groups:
            for task in self._tasks(group):
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def cancel_all(self) -> None:
        """The net: cancel and await every registered task still running,
        newest first, and name each in the log. After a complete teardown
        there is none, so it finds nothing; a task added without a teardown
        step shows up here instead of outliving shutdown."""
        for entry in reversed(self._entries):
            if entry.task.done():
                continue
            log.warning(
                "task %r (%s) outlived its teardown step; cancelling", entry.name, entry.group.value
            )
            entry.task.cancel()
            with suppress(asyncio.CancelledError):
                await entry.task


__all__ = ["Group", "TaskRegistry"]
