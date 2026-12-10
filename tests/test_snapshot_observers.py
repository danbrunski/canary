"""R29.11: the five live observers run through one loop, in the old order.

``LiveInferencePipeline._snapshot`` used to call plausibility, committees,
lambda delivery, the twin and the proposals five different ways, each in its
own ``try / except``, with the vehicle-state gate between the third and the
fourth. These tests pin what that sequence did, recorded from the code before
it was split: the order the observers run in, what each is handed, that one
failing observer does not stop the next, and the ``/status`` stages the real
ones record. The observers are stubs here, so the order and the arguments are
the pipeline's, not any observer's.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from src.config import CanaryConfig
from src.daemon import build_components
from src.daemon import inference as inference_mod
from src.daemon.inference import LiveInferencePipeline, build_live_feature_source
from src.daemon.inference_metrics import InferenceTimingRecorder
from src.daemon.inference_scheduling import TickSlot
from src.daemon.live_observer import ObserverTick
from src.telemetry import TelemetryRecord
from tests.capture_builders import activate_default_profile

NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
#: Every observer, in the order the tick runs them.
ORDER = ["plausibility", "committees", "lambda_delivery", "twin", "proposals"]


@pytest.fixture(autouse=True)
def _default_profile() -> Iterator[None]:
    activate_default_profile()
    yield
    activate_default_profile()


def _normalised(name: str, tick: ObserverTick, point_is: Any) -> tuple[Any, ...]:
    """What the observer was handed, as the tuple its old call shape carried.

    Before R29.11 each observer had its own ``tick_live`` signature: plausibility
    took ``(now, mode)``, committees ``(point, now, mode)``, lambda delivery
    nothing, the twin the state (``None`` if unclassified) and the proposals the
    state. The recorded expectations below are those tuples."""
    known = tick.vehicle_state.known
    if name == "plausibility":
        return (tick.now, tick.operating_mode)
    if name == "committees":
        return (tick.operating_point is point_is, tick.now, tick.operating_mode)
    if name == "lambda_delivery":
        return ()
    if name == "twin":
        return (None if known is None else known.state,)
    return (tick.vehicle_state.get().state,)


@dataclass
class _Stub:
    """An observer that records its call and may raise."""

    name: str
    calls: list[tuple[str, tuple[Any, ...]]]
    point: Any
    raises: bool = False
    closed: bool = False
    label: str = field(init=False, default="")
    needs_vehicle_state: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        self.label = self.name
        self.needs_vehicle_state = self.name in {"twin", "proposals"}

    def tick_live(self, components: Any, tick: ObserverTick) -> None:
        self.calls.append((self.name, _normalised(self.name, tick, self.point())))
        if self.raises:
            raise RuntimeError(f"{self.name} boom")

    def close(self) -> None:
        self.closed = True


class _IdleShutdown:
    """Stands in for ``components.idle_shutdown``: counts the ticks it saw."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.triggered = False

    def observe(self, *, state: str, now: float) -> bool:
        self.seen.append(state)
        return False

    def trigger(self) -> None:
        self.triggered = True


def _slot(index: int = 0) -> TickSlot:
    return TickSlot(
        index=index,
        deadline=float(index),
        started=float(index),
        lateness_seconds=0.0,
        skipped_before=0,
    )


def _pipeline(
    config: CanaryConfig,
    monkeypatch: pytest.MonkeyPatch,
    *,
    raising: tuple[str, ...] = (),
    idle_shutdown: _IdleShutdown | None = None,
) -> tuple[LiveInferencePipeline, Any, list[tuple[str, tuple[Any, ...]]], dict[str, _Stub]]:
    components = build_components(config)
    components.idle_shutdown = idle_shutdown  # type: ignore[assignment]
    source = build_live_feature_source(components)
    calls: list[tuple[str, tuple[Any, ...]]] = []
    stubs = {
        name: _Stub(name, calls, lambda: source.latest_operating_point, raises=name in raising)
        for name in ORDER
    }
    monkeypatch.setattr(inference_mod, "_build_plausibility", lambda *_a: stubs["plausibility"])
    monkeypatch.setattr(inference_mod, "build_live_committees", lambda *_a: stubs["committees"])
    monkeypatch.setattr(
        inference_mod, "build_live_lambda_delivery", lambda *_a: stubs["lambda_delivery"]
    )
    monkeypatch.setattr(inference_mod, "build_live_twin", lambda *_a: stubs["twin"])
    monkeypatch.setattr(inference_mod, "build_live_proposals", lambda *_a: stubs["proposals"])
    pipeline = LiveInferencePipeline(
        source,
        components,
        interval_seconds=1.0,
        recorder=InferenceTimingRecorder(),
        wall_clock=lambda: NOW,
    )
    return pipeline, source, calls, stubs


def _drive_a_row(source: Any) -> None:
    stamp = (NOW - timedelta(milliseconds=200)).timestamp()
    source.observe(TelemetryRecord.obd(stamp, "RPM", 1500.0, "rpm"))
    source.observe(TelemetryRecord.obd(stamp, "SPEED", 40.0, "km/h"))
    source.observe(TelemetryRecord.obd(stamp, "THROTTLE_POS", 12.0, "%"))
    source.observe(TelemetryRecord.obd(stamp, "COOLANT_TEMP", 90.0, "C"))


async def _close(pipeline: LiveInferencePipeline) -> None:
    await pipeline.close(timeout_seconds=1.0)


async def test_a_tick_with_a_row_runs_the_five_observers_in_order(
    daemon_config: CanaryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    pipeline, source, calls, _stubs = _pipeline(daemon_config, monkeypatch)
    try:
        _drive_a_row(source)
        request = await pipeline._snapshot(_slot())
    finally:
        await _close(pipeline)

    mode = request.ctx.operating_mode
    assert [name for name, _args in calls] == ORDER
    by_name = dict(calls)
    assert by_name["plausibility"] == (NOW, mode)
    assert by_name["committees"] == (True, NOW, mode)  # the source's own operating point
    assert by_name["lambda_delivery"] == ()
    # The row put the engine at 1500 rpm: both state-reading observers see it.
    assert by_name["twin"] == ("engine_running",)
    assert by_name["proposals"] == ("engine_running",)
    assert request.ctx.scoring_allowed is True


async def test_a_tick_without_a_row_gives_the_twin_no_state_and_proposals_one(
    daemon_config: CanaryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No row and no idle shutdown: nothing classified the state before the
    twin ran, so the twin is told ``None`` and the proposals classify it."""
    pipeline, source, calls, _stubs = _pipeline(daemon_config, monkeypatch)
    try:
        request = await pipeline._snapshot(_slot())
    finally:
        await _close(pipeline)

    assert [name for name, _args in calls] == ORDER
    by_name = dict(calls)
    assert by_name["plausibility"] == (NOW, None)
    assert by_name["committees"] == (True, NOW, None)  # no point yet: both None
    assert by_name["twin"] == (None,)
    assert by_name["proposals"][0] in {"no_data", "bench", "parked"}
    assert request.ctx.timestamp_str is None


async def test_idle_shutdown_classifies_the_state_before_the_twin_sees_it(
    daemon_config: CanaryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutdown = _IdleShutdown()
    pipeline, _source, calls, _stubs = _pipeline(daemon_config, monkeypatch, idle_shutdown=shutdown)
    try:
        await pipeline._snapshot(_slot())
    finally:
        await _close(pipeline)

    by_name = dict(calls)
    assert len(shutdown.seen) == 1
    assert by_name["twin"] == (shutdown.seen[0],)
    assert by_name["proposals"] == (shutdown.seen[0],)
    assert shutdown.triggered is False


@pytest.mark.parametrize("failing", ORDER)
async def test_one_failing_observer_does_not_stop_the_others(
    daemon_config: CanaryConfig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    pipeline, source, calls, _stubs = _pipeline(daemon_config, monkeypatch, raising=(failing,))
    try:
        _drive_a_row(source)
        with caplog.at_level("ERROR"):
            request = await pipeline._snapshot(_slot())
    finally:
        await _close(pipeline)

    assert [name for name, _args in calls] == ORDER, "every observer was still called"
    assert request.ctx.scoring_allowed is True, "the tick still went on to its jobs"
    assert any(f"{failing} boom" in (r.exc_text or "") for r in caplog.records)


async def test_the_gate_runs_between_the_state_free_observers_and_the_state_readers(
    daemon_config: CanaryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plausibility, committees and lambda delivery run before the tick's
    vehicle state is classified; the twin and proposals after the gate counted
    it. Observed through the emitter's counter and the health block."""
    pipeline, _source, calls, stubs = _pipeline(daemon_config, monkeypatch)
    counters = pipeline._components.emitter.counters
    health = pipeline._components.health_monitor
    seen: dict[str, tuple[int, bool]] = {}

    def _watch(name: str) -> None:
        original = stubs[name].tick_live

        def wrapped(components: Any, tick: ObserverTick) -> None:
            seen[name] = (
                counters.skipped_vehicle_state,
                health.capture_profile_gate is not None,
            )
            original(components, tick)

        stubs[name].tick_live = wrapped  # type: ignore[method-assign]

    for name in ORDER:
        _watch(name)
    try:
        # A row whose state does not score: rpm 0 reads ignition_only.
        stamp = (NOW - timedelta(milliseconds=200)).timestamp()
        pipeline._source.observe(TelemetryRecord.obd(stamp, "RPM", 0.0, "rpm"))
        pipeline._source.observe(TelemetryRecord.obd(stamp, "SPEED", 0.0, "km/h"))
        pipeline._source.observe(TelemetryRecord.obd(stamp, "THROTTLE_POS", 12.0, "%"))
        pipeline._source.observe(TelemetryRecord.obd(stamp, "COOLANT_TEMP", 90.0, "C"))
        await pipeline._snapshot(_slot())
    finally:
        await _close(pipeline)

    assert [name for name, _args in calls] == ORDER
    for name in ("plausibility", "committees", "lambda_delivery"):
        assert seen[name] == (0, False), f"{name} ran after the gate"
    for name in ("twin", "proposals"):
        assert seen[name] == (1, True), f"{name} ran before the gate"


async def test_the_pipeline_closes_the_twin_and_the_proposals(
    daemon_config: CanaryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    pipeline, _source, _calls, stubs = _pipeline(daemon_config, monkeypatch)
    await _close(pipeline)
    assert stubs["twin"].closed and stubs["proposals"].closed
    assert not stubs["plausibility"].closed and not stubs["committees"].closed


async def test_the_real_observers_record_their_stages(daemon_config: CanaryConfig) -> None:
    """Which stages and blocks a tick publishes, with the observers a default
    config builds (committees and the proposals; the twin is off and
    lambda delivery has no declaration)."""
    components = build_components(daemon_config)
    source = build_live_feature_source(components)
    recorder = InferenceTimingRecorder()
    pipeline = LiveInferencePipeline(
        source, components, interval_seconds=1.0, recorder=recorder, wall_clock=lambda: NOW
    )
    try:
        _drive_a_row(source)
        await pipeline._snapshot(_slot())
    finally:
        await _close(pipeline)

    timing = recorder.snapshot().to_dict()
    assert {
        "feature",
        "publish_derived",
        "committees",
        "proposals_tick",
        "behavior",
        "snapshot",
    } <= set(timing["stages"])
    assert timing["plausibility"] is None  # off by default
    assert timing["committees"]["enabled"] is True
    assert timing["lambda_delivery"]["result"] == "not_declared"
    assert timing["twin"]["result"] == "disabled"
    assert timing["proposals"]["enabled"] is True
