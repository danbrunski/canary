"""H10.1, H10.2 — garbage collections are timed, and startup's objects are frozen."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import pytest

from src.daemon.gc_pauses import LONG_PAUSE_MS, RECENT_LONG_PAUSES, GcPauses, watch_gc_pauses
from src.daemon.health import HealthMonitor
from src.paths import REPO_ROOT
from src.startup import StartupTimeline
from tests.fakes import FakeClock
from tests.waits import settle, wait_until


class _FakeGc:
    """The gc module's shape: a pass takes ``pass_ms`` of the fake clock."""

    def __init__(self, clock: FakeClock, pass_ms: float = 271.0) -> None:
        self.callbacks: list[Callable[[str, dict[str, int]], None]] = []
        self.clock = clock
        self.pass_ms = pass_ms
        self.frozen = 0
        self.unfrozen = 0

    def run(self, ms: float, generation: int = 2) -> None:
        info = {"generation": generation, "collected": 0, "uncollectable": 0}
        for callback in list(self.callbacks):
            callback("start", info)
        self.clock.advance(ms / 1000.0)
        for callback in list(self.callbacks):
            callback("stop", info)

    def collect(self) -> int:
        self.run(self.pass_ms)
        return 0

    def freeze(self) -> None:
        self.frozen = 390_000

    def unfreeze(self) -> None:
        self.frozen = 0
        self.unfrozen += 1

    def get_freeze_count(self) -> int:
        return self.frozen


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def fake_gc(clock: FakeClock) -> _FakeGc:
    return _FakeGc(clock)


@pytest.fixture
def pauses(clock: FakeClock, fake_gc: _FakeGc) -> GcPauses:
    return GcPauses(collector=fake_gc, clock=clock, wall_clock=lambda: 1_798_000_000.0 + clock())


def test_every_pass_is_counted_and_only_a_long_one_is_listed(
    pauses: GcPauses, fake_gc: _FakeGc
) -> None:
    pauses.start()
    fake_gc.run(0.4, generation=0)
    fake_gc.run(0.6, generation=0)
    fake_gc.run(LONG_PAUSE_MS - 1)
    fake_gc.run(155.0)
    snap = pauses.snapshot()
    assert snap["passes"]["0"] == {"count": 2, "total_ms": 1.0, "max_ms": 0.6, "last_ms": 0.6}
    assert snap["passes"]["2"]["count"] == 2
    assert snap["passes"]["2"]["max_ms"] == 155.0
    assert snap["long_pauses_total"] == 1
    (listed,) = snap["long_pauses"]
    assert listed["ms"] == 155.0 and listed["generation"] == 2


def test_a_long_pause_carries_the_time_it_began(
    pauses: GcPauses, fake_gc: _FakeGc, clock: FakeClock
) -> None:
    """So it can be laid over a hole in the stored data."""
    from datetime import datetime

    pauses.start()
    began = 1_798_000_000.0 + clock()
    fake_gc.run(250.0)
    at = pauses.snapshot()["long_pauses"][0]["at"]
    assert datetime.fromisoformat(at).timestamp() == pytest.approx(began, abs=1e-3)


def test_the_list_is_bounded_and_the_total_is_not(pauses: GcPauses, fake_gc: _FakeGc) -> None:
    pauses.start()
    for _ in range(RECENT_LONG_PAUSES + 5):
        fake_gc.run(30.0)
    snap = pauses.snapshot()
    assert len(snap["long_pauses"]) == RECENT_LONG_PAUSES
    assert snap["long_pauses_total"] == RECENT_LONG_PAUSES + 5
    # A reader that fell behind gets what is kept, never an entry twice.
    total, fresh = pauses.long_pauses_after(0)
    assert (total, len(fresh)) == (RECENT_LONG_PAUSES + 5, RECENT_LONG_PAUSES)
    assert pauses.long_pauses_after(total) == (total, ())


def test_timing_that_begins_inside_a_pass_does_not_count_it(
    pauses: GcPauses, fake_gc: _FakeGc
) -> None:
    pauses.start()
    pauses.start()
    assert len(fake_gc.callbacks) == 1
    fake_gc.callbacks[0]("stop", {"generation": 2})
    assert pauses.snapshot()["passes"] == {}


def test_the_freeze_reports_its_pass_and_starts_a_new_longest(
    pauses: GcPauses, fake_gc: _FakeGc
) -> None:
    pauses.start()
    assert pauses.snapshot()["frozen"] is None
    pauses.freeze()
    frozen = pauses.snapshot()["frozen"]
    assert frozen["objects"] == 390_000
    assert frozen["collect_ms"] == 271.0
    assert frozen["longest_ms_since"] == 0.0
    fake_gc.run(1.8)
    assert pauses.snapshot()["frozen"]["longest_ms_since"] == 1.8
    pauses.stop()
    assert fake_gc.callbacks == [] and fake_gc.unfrozen == 1
    assert pauses.snapshot()["frozen"] is None


def test_it_times_and_freezes_the_real_collector() -> None:
    """In its own process: a freeze here would exempt the whole test session.
    Loaded by path, because the ``src.daemon`` package imports the pipeline."""
    code = (
        "import gc, importlib.util, json, sys\n"
        "spec = importlib.util.spec_from_file_location('gc_pauses', 'src/daemon/gc_pauses.py')\n"
        "module = sys.modules['gc_pauses'] = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module); GcPauses = module.GcPauses\n"
        "p = GcPauses(); p.start()\n"
        "kept = [[i] for i in range(200_000)]\n"
        "p.freeze(); before = p.snapshot()\n"
        "gc.collect(); after = p.snapshot()\n"
        "p.stop()\n"
        "print(json.dumps([before, after, gc.get_freeze_count(), p.snapshot()['timing']]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    )
    before, after, still_frozen, timing = json.loads(done.stdout)
    assert before["frozen"]["objects"] > 200_000
    assert after["passes"]["2"]["count"] == before["passes"]["2"]["count"] + 1
    # The pass after the freeze did not walk the 200,000 lists again.
    assert after["passes"]["2"]["last_ms"] < before["frozen"]["collect_ms"]
    assert still_frozen == 0 and timing is False


async def _watched(
    pauses: GcPauses, timeline: StartupTimeline
) -> tuple[asyncio.Task[None], asyncio.Event]:
    stop = asyncio.Event()
    task = asyncio.create_task(
        watch_gc_pauses(
            pauses, timeline, stop, check_seconds=0.005, settle_seconds=0.005, report_seconds=0.005
        )
    )
    await wait_until(lambda: pauses.timing, what="timing to start")
    return task, stop


async def test_the_freeze_waits_for_startup_but_not_for_a_first_record(
    pauses: GcPauses, fake_gc: _FakeGc, caplog: pytest.LogCaptureFixture
) -> None:
    """A parked truck stores nothing, and its daemon must still freeze."""
    timeline = StartupTimeline()
    timeline.expect("first_record_stored", "models_polled", "http_bound")
    with caplog.at_level(logging.INFO, logger="src.daemon.gc_pauses"):
        task, stop = await _watched(pauses, timeline)
        timeline.mark("http_bound")
        await asyncio.sleep(0.05)
        assert fake_gc.frozen == 0, "froze while the models were still loading"
        timeline.mark("models_polled")
        await wait_until(lambda: fake_gc.frozen > 0, what="the freeze")
        assert timeline.pending() == ["first_record_stored"]
        fake_gc.run(90.0)
        await wait_until(
            lambda: any("for 90 ms" in r.getMessage() for r in caplog.records),
            what="the long pause to be logged",
        )
        stop.set()
        await settle(task)
    stopped = [r.getMessage() for r in caplog.records if "stopped the daemon" in r.getMessage()]
    assert len(stopped) == 2  # the freeze's own pass, then the 90 ms one
    assert fake_gc.callbacks == [] and fake_gc.unfrozen == 1


async def test_a_daemon_stopped_during_startup_never_freezes(
    pauses: GcPauses, fake_gc: _FakeGc
) -> None:
    timeline = StartupTimeline()
    timeline.expect("models_polled")
    task, stop = await _watched(pauses, timeline)
    stop.set()
    await settle(task)
    assert fake_gc.unfrozen == 0
    assert fake_gc.callbacks == []


def test_status_carries_the_block_and_the_compact_view_drops_the_list(
    daemon_config: Any,
) -> None:
    from src.dashboard.status import build_status, compact_status, gather_status_sources

    monitor = HealthMonitor()
    sources = gather_status_sources(daemon_config, health_monitor=monitor)
    compact = compact_status(sources)["gc"]
    assert "long_pauses" not in compact and compact["long_pauses_total"] == 0
    full = build_status(daemon_config, health_monitor=monitor).to_dict()["gc"]
    assert full["long_pauses"] == [] and full["timing"] is False
    assert compact_status(gather_status_sources(daemon_config))["gc"] is None
