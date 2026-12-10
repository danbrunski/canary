"""R29.12: the drain's wiring is a typed dataclass and there is one place that
starts the pipeline.

``drain_kwargs`` returned a ``dict[str, Any]`` splatted into the 22-parameter
``drain_queue_with_broadcast``, so a misspelt key was a ``TypeError`` at start
and a new parameter nobody wired was silent. :class:`DrainWiring` names every
field, :meth:`DrainWiring.drain` passes each by name, and the first test here
fails when the drain grows a parameter that is neither wired nor chosen per call.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
from pathlib import Path
from typing import Any

import pytest

from src.config import CanaryConfig
from src.daemon import build_components
from src.daemon import pipeline as pipeline_module
from src.daemon.drain import drain_queue_with_broadcast
from src.daemon.pipeline import DrainWiring, start_pipeline
from src.daemon.runtime import drain_kwargs

#: What a caller chooses per call; the rest is the daemon's wiring.
PER_CALL = {"queue", "writer", "stop_event", "live_source", "live_source_ready", "barrier"}
PER_CALL_WITH_DEFAULT = {"poll_interval"}
#: Drain parameters nothing wires: an optional override no daemon sets.
UNWIRED = {"on_trip_ended"}


def test_every_drain_parameter_is_wired_chosen_per_call_or_named_here() -> None:
    parameters = set(inspect.signature(drain_queue_with_broadcast).parameters)
    wired = {field.name for field in dataclasses.fields(DrainWiring)}
    assert parameters == wired | PER_CALL | PER_CALL_WITH_DEFAULT | UNWIRED, (
        "a parameter of drain_queue_with_broadcast that DrainWiring does not carry "
        "(or a field the drain does not take): "
        f"{sorted(parameters ^ (wired | PER_CALL | PER_CALL_WITH_DEFAULT | UNWIRED))}"
    )


def test_the_wiring_is_the_components_and_is_frozen(
    daemon_config: CanaryConfig, tmp_path: Path
) -> None:
    components = build_components(daemon_config)
    wiring = drain_kwargs(daemon_config, components, active_session_path=lambda: tmp_path)

    assert isinstance(wiring, DrainWiring)
    assert wiring.telemetry_broadcaster is components.telemetry_broadcaster
    assert wiring.dtc_state is components.dtc_state
    assert wiring.dtc_emitter is components.emitter and wiring.monitor_emitter is components.emitter
    assert wiring.health_monitor is components.health_monitor
    assert wiring.storage_path == daemon_config.collection.storage_path
    assert wiring.active_session_path() == tmp_path
    assert wiring.on_trip_complete is None and wiring.on_trip_unobservable is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        wiring.storage_path = tmp_path  # type: ignore[misc]


async def test_start_pipeline_starts_the_drain_with_the_wiring_and_names_the_tasks(
    daemon_config: CanaryConfig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    components = build_components(daemon_config)
    seen: dict[str, Any] = {}

    async def drain(queue: Any, writer: Any, stop: asyncio.Event, **kwargs: Any) -> None:
        seen.update(kwargs, queue=queue, writer=writer)
        await stop.wait()

    inferences: list[tuple[Any, ...]] = []

    async def infer(source: Any, comps: Any, stop: asyncio.Event, **kwargs: Any) -> None:
        inferences.append((source, comps, kwargs))
        await stop.wait()

    monkeypatch.setattr(pipeline_module, "drain_queue_with_broadcast", drain)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    stop, inference_stop = asyncio.Event(), asyncio.Event()
    source: Any = object()
    started = start_pipeline(
        components,
        daemon_config,
        queue=queue,
        writer=object(),  # type: ignore[arg-type]
        stop_event=stop,
        active_session_path=lambda: tmp_path,
        live_source=source,
        poll_interval=0.1,
        name_prefix="x-",
        run_inference=infer,
    )
    inference = started.start_inference(source, inference_stop, tick_seconds=0.25)
    await asyncio.sleep(0)
    try:
        assert started.drain_task.get_name() == "x-drain"
        assert inference.get_name() == "x-inference"
        assert seen["queue"] is queue and seen["live_source"] is source
        assert seen["poll_interval"] == 0.1 and seen["live_source_ready"] is None
        assert seen["telemetry_broadcaster"] is components.telemetry_broadcaster
        assert seen["on_trip_complete"] is None and seen["barrier"] is None
        assert inferences == [(source, components, {"tick_seconds": 0.25})]
    finally:
        stop.set()
        inference_stop.set()
        await asyncio.gather(started.drain_task, inference)
