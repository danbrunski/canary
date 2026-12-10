"""R29.11: the pieces the five live observers share."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, cast

import pytest

from src.daemon.inference_metrics import LIVE_BLOCKS, InferenceTimingRecorder
from src.daemon.live_observer import TickCost, TickVehicleState, guarded_record_observer
from src.telemetry import TelemetryRecord
from src.vehicle_state import VehicleState


def test_the_vehicle_state_is_classified_once_and_known_never_classifies() -> None:
    calls: list[int] = []

    def classify() -> VehicleState:
        calls.append(1)
        return cast(VehicleState, SimpleNamespace(state="engine_running"))

    state = TickVehicleState(classify)
    assert state.known is None and calls == []
    assert state.get().state == "engine_running"
    assert state.get() is state.get() and state.known is state.get()
    assert calls == [1]


def test_tick_cost_keeps_the_last_and_the_worst_tick() -> None:
    cost = TickCost()
    assert (cost.last_ms, cost.max_ms) == (0.0, 0.0)
    assert cost.record(0.004) == 0.004
    cost.record(0.010)
    cost.record(0.002)
    assert cost.last_ms == pytest.approx(2.0)
    assert cost.max_ms == pytest.approx(10.0)


def test_a_failing_record_hook_is_counted_logged_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failures: list[int] = []
    taken: list[TelemetryRecord] = []

    def observe(record: TelemetryRecord) -> None:
        if record.channel == "BAD":
            raise RuntimeError("boom")
        taken.append(record)

    hook = guarded_record_observer(
        observe,
        on_failure=lambda: failures.append(1),
        log=logging.getLogger("test.live_observer"),
        message="could not take a record",
    )
    with caplog.at_level(logging.ERROR, logger="test.live_observer"):
        hook(TelemetryRecord.obd(1.0, "BAD", 1.0, ""))
        hook(TelemetryRecord.obd(2.0, "RPM", 700.0, "rpm"))
    assert failures == [1]
    assert [r.channel for r in taken] == ["RPM"]
    assert [r.getMessage() for r in caplog.records] == ["could not take a record"]


def test_the_recorder_publishes_a_block_by_name_and_refuses_any_other() -> None:
    recorder = InferenceTimingRecorder()
    assert [recorder.block(name) for name in LIVE_BLOCKS] == [None] * len(LIVE_BLOCKS)
    block: dict[str, Any] = {"enabled": True}
    recorder.set_block("twin", block)
    block["enabled"] = False  # the recorder holds a copy, not the observer's dict
    assert recorder.block("twin") == {"enabled": True}
    assert recorder.snapshot().to_dict()["twin"] == {"enabled": True}
    recorder.set_block("twin", None)
    assert recorder.block("twin") is None
    with pytest.raises(ValueError, match="unknown live block 'twinn'"):
        recorder.set_block("twinn", {})
    with pytest.raises(ValueError, match="unknown live block 'twinn'"):
        recorder.block("twinn")


def test_every_block_reaches_the_status_payload_under_its_own_name() -> None:
    recorder = InferenceTimingRecorder()
    for name in LIVE_BLOCKS:
        recorder.set_block(name, {"which": name})
    payload = recorder.snapshot().to_dict()
    assert {name: payload[name] for name in LIVE_BLOCKS} == {
        name: {"which": name} for name in LIVE_BLOCKS
    }
