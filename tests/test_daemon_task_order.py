"""R29.12: the order ``run_daemon`` starts its tasks and tears them down in.

Recorded from the code before the task registry replaced its two
hand-maintained lists (four ``create_task`` sites and a ``_cancel_all`` tuple):
what starts when, what a shutdown touches in which order, and the wiring the
drain is handed. Every worker is a stub that notes its first step and, if it
is cancelled, that it was; the steps that are not tasks (the capture autostart,
the shutdown capture stop, the trip-end fallback, the event log, the HTTP
server) note themselves in the same list.

Teardown is **not** the reverse of start: the pollers and schedulers are
cancelled in the order they were started, except that the brain scheduler,
started before the two reloaders, is cancelled after them. That is today's
order and it is kept.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.collection import tuning_profile
from src.collection.capture_profiles import CaptureProfile
from src.config import CanaryConfig
from src.control.profile_capture import CaptureAutostart, ProfileCaptureSession
from src.daemon import build_components, runtime
from src.daemon import pipeline as pipeline_module
from src.storage.parquet_writer import ParquetTelemetryWriter
from tests.capture_builders import activate_default_profile
from tests.waits import settle, wait_until

pytestmark = pytest.mark.usefixtures("no_trip_end_digest_child")

#: First steps, in the order the tasks were created: the drain, the pollers,
#: the collectors, then (after the live source is built) the brain scheduler,
#: the two reloaders and inference.
STARTED = [
    "start drain",
    "start model_poll",
    "start passive_ttl",
    "start bus_budget_ttl",
    "start retention",
    "start online_training",
    "start collector-0",
    "start collector-1",
    "start brain",
    "start behavior_models",
    "start config",
    "start inference",
    "http up",
]

#: What shutdown does, in order. The collectors, the drain and inference return
#: on the stop event by themselves and are listed apart.
TORN_DOWN = [
    "autostart aclose",
    "shutdown_trip_end",
    "cancelled model_poll",
    "cancelled passive_ttl",
    "cancelled bus_budget_ttl",
    "cancelled retention",
    "cancelled online_training",
    "cancelled behavior_models",
    "cancelled config",
    "cancelled brain",
    "event_logger closed",
    "http down",
]
RETURNED = ["drain", "collector-0", "collector-1", "inference"]


@pytest.fixture(autouse=True)
def _default_profile() -> Any:
    activate_default_profile()
    yield
    activate_default_profile()


class _Rig:
    """The stubs, and the one list they all write to."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, config: CanaryConfig) -> None:
        self.events: list[str] = []
        self.returned: list[str] = []
        self.drain_kwargs: dict[str, Any] = {}
        self.queue: Any = None
        self.stopped = asyncio.Event()
        self._patch(monkeypatch)
        self.config = config

    def _forever(self, name: str) -> Any:
        async def worker(*_args: Any, **_kwargs: Any) -> None:
            self.events.append(f"start {name}")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.events.append(f"cancelled {name}")
                raise

        return worker

    def _until_stopped(self, name: str, *, label: str | None = None) -> Any:
        async def worker(*args: Any, **kwargs: Any) -> None:
            self.events.append(f"start {name}")
            stop = next(a for a in args if isinstance(a, asyncio.Event))
            try:
                await stop.wait()
            except asyncio.CancelledError:
                self.events.append(f"cancelled {name}")
                raise
            self.returned.append(label or name)

        return worker

    def _patch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        events = self.events

        async def drain(queue: Any, writer: Any, stop: asyncio.Event, **kwargs: Any) -> None:
            self.drain_kwargs = kwargs
            self.queue = queue
            events.append("start drain")
            await stop.wait()
            self.returned.append("drain")

        monkeypatch.setattr(pipeline_module, "drain_queue_with_broadcast", drain)
        monkeypatch.setattr(runtime, "poll_model_managers", self._forever("model_poll"))
        monkeypatch.setattr(runtime, "poll_passive_ttl", self._forever("passive_ttl"))
        monkeypatch.setattr(runtime, "poll_bus_budget_ttl", self._forever("bus_budget_ttl"))
        monkeypatch.setattr(runtime, "run_retention_sweeper", self._forever("retention"))
        monkeypatch.setattr(
            runtime, "run_online_training_scheduler", self._forever("online_training")
        )
        monkeypatch.setattr(runtime, "poll_behavior_models", self._forever("behavior_models"))
        monkeypatch.setattr(runtime, "poll_config", self._forever("config"))
        monkeypatch.setattr(runtime, "_run_brain_scheduler", self._forever("brain"))
        monkeypatch.setattr(runtime, "run_live_inference", self._until_stopped("inference"))
        monkeypatch.setattr(runtime, "build_live_feature_source", lambda _components: MagicMock())

        async def trip_end(*_args: Any, **_kwargs: Any) -> None:
            events.append("shutdown_trip_end")

        monkeypatch.setattr(runtime, "shutdown_trip_end", trip_end)

        @asynccontextmanager
        async def http(_components: Any, **_kwargs: Any) -> AsyncIterator[None]:
            # One yield: every task created before this ran its first step.
            await asyncio.sleep(0)
            events.append("http up")
            yield
            events.append("http down")

        monkeypatch.setattr(runtime, "serve_in_background", http)

        async def aclose(_self: Any) -> None:
            events.append("autostart aclose")

        monkeypatch.setattr(CaptureAutostart, "aclose", aclose)

    def collector(self, index: int) -> Any:
        async def collect(_queue: Any, stop: asyncio.Event) -> None:
            self.events.append(f"start collector-{index}")
            await stop.wait()
            self.returned.append(f"collector-{index}")

        return collect


async def _run(
    rig: _Rig, config: CanaryConfig, *, writer: ParquetTelemetryWriter | None = None
) -> Any:
    config.online_training.enabled = True
    config._scoped_profile = "test-vehicle"
    components = build_components(config)
    original_close = components.event_logger.close

    def close() -> None:
        rig.events.append("event_logger closed")
        original_close()

    components.event_logger.close = close  # type: ignore[method-assign]
    stop = asyncio.Event()
    daemon_task = asyncio.create_task(
        runtime.run_daemon(
            config,
            stop,
            collectors=[rig.collector(0), rig.collector(1)],
            writer=writer or ParquetTelemetryWriter(config.collection.storage_path),
            components=components,
            enable_live_inference=True,
        )
    )
    try:
        await wait_until(lambda: "http up" in rig.events, what="the daemon starting every task")
        assert rig.events == STARTED
    finally:
        stop.set()
        await settle(daemon_task)
    return components


async def test_run_daemon_starts_its_tasks_in_this_order_and_ends_them_in_this_one(
    daemon_config: CanaryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _Rig(monkeypatch, daemon_config)
    await _run(rig, daemon_config)

    assert rig.events == [*STARTED, *TORN_DOWN]
    assert rig.returned == RETURNED


async def test_a_capture_the_shutdown_ends_is_stopped_before_the_trip_end_fallback(
    daemon_config: CanaryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one conditional step between the drain and the cancellations."""
    rig = _Rig(monkeypatch, daemon_config)
    reasons: list[str] = []

    async def stop_capture(_self: Any, reason: str, **_kwargs: Any) -> None:
        rig.events.append("capture stop")
        reasons.append(reason)

    monkeypatch.setattr(ProfileCaptureSession, "stop", stop_capture)
    tuning_profile.activate(
        CaptureProfile(
            name="tuning",
            mode01={"RPM": 1.0},
            corpus_eligible=False,
            storage_prefix="_capture-tuning",
        ),
        source="test",
    )
    await _run(rig, daemon_config)

    assert reasons == ["daemon_shutdown"]
    expected = [*STARTED, *TORN_DOWN]
    at = expected.index("shutdown_trip_end")
    assert rig.events == [*expected[:at], "capture stop", *expected[at:]]


async def test_the_drain_is_wired_with_the_daemons_sinks(
    daemon_config: CanaryConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig = _Rig(monkeypatch, daemon_config)
    writer = ParquetTelemetryWriter(daemon_config.collection.storage_path)
    components = await _run(rig, daemon_config, writer=writer)
    kwargs = rig.drain_kwargs

    assert sorted(kwargs) == [
        "active_session_path",
        "barrier",
        "dtc_emitter",
        "dtc_state",
        "gps_tracker",
        "health_monitor",
        "live_source",
        "live_source_ready",
        "monitor_emitter",
        "monitor_state",
        "on_trip_complete",
        "on_trip_unobservable",
        "poll_interval",
        "queue_warning_fraction",
        "storage_path",
        "storage_warning_mb",
        "telemetry_broadcaster",
        "vehicle_ledger",
    ]
    assert kwargs["telemetry_broadcaster"] is components.telemetry_broadcaster
    assert kwargs["gps_tracker"] is components.gps_tracker
    assert kwargs["dtc_state"] is components.dtc_state
    assert kwargs["dtc_emitter"] is components.emitter
    assert kwargs["monitor_state"] is components.monitor_state
    assert kwargs["monitor_emitter"] is components.emitter
    assert kwargs["vehicle_ledger"] is components.vehicle_ledger
    assert kwargs["health_monitor"] is components.health_monitor
    assert kwargs["active_session_path"]() == writer.paths.root
    assert kwargs["storage_path"] == daemon_config.collection.storage_path
    assert kwargs["storage_warning_mb"] == daemon_config.collection.storage_warning_mb
    assert kwargs["queue_warning_fraction"] == daemon_config.collection.queue_warning_fraction
    assert callable(kwargs["on_trip_complete"]) and callable(kwargs["on_trip_unobservable"])
    assert kwargs["barrier"] is not None and kwargs["live_source_ready"] is not None
    # The daemon hands the drain a future for the source it is still building,
    # and the drain's own default poll interval.
    assert kwargs["live_source"] is None and kwargs["poll_interval"] == 0.5
