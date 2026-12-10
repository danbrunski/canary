"""R29.12: which parts of ``DaemonComponents`` may be absent, and why.

The record used to carry eight fields typed ``X | None`` that ``run_daemon``
assigned after the fact, so every consumer null-checked and nothing said which
``None`` was a real state and which was "not wired yet". Now:

* what the record is built from is built with it and is never ``None``
  (``role_gate``, ``job_controller``, ``gps_tracker``, ``capture_controller``,
  ``sequence_detector_controller``);
* what only ``run_daemon`` can build and only the HTTP app and shutdown use is
  not on the record at all (:class:`~src.daemon.components.CaptureLifecycle`);
* what stays ``None`` is listed below with the reason, and a new ``| None`` field
  fails here until it has one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import fields
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.config import CanaryConfig
from src.daemon import build_components, runtime
from src.daemon import pipeline as pipeline_module
from src.daemon.components import CaptureLifecycle, DaemonComponents
from src.storage.async_writer import AsyncParquetTelemetryWriter
from src.storage.parquet_writer import ParquetTelemetryWriter
from tests.capture_builders import activate_default_profile
from tests.waits import settle, wait_until

pytestmark = pytest.mark.usefixtures("no_trip_end_digest_child")

#: The only components that may be ``None``, each with why. Adding a field typed
#: ``| None`` means adding a row here; a row that is no longer ``| None`` fails too.
OPTIONAL_COMPONENTS: dict[str, str] = {
    "sequence_model_type": "no sequence detector is enabled (``models.sequence_detector``)",
    "imu_health": "the feature is off: ``hardware.imu.enabled`` is false",
    "idle_shutdown": "the feature is off: ``collection.idle_shutdown.enabled`` is false",
    "storage_writer": (
        "the root that owns the storage path wires it (run_daemon, the validation harness): "
        "opening a writer creates the session directory, which a bare record must not"
    ),
    "live_source": (
        "built in a thread after collection starts, and never built when inference is off or "
        "the build fails: the daemon then records without live inference"
    ),
    "replay_controller": (
        "needs the live source it resets, so it is built after it; a root with no runtime "
        "replay (the validation harness, a unit test) has none"
    ),
}


def _optional_fields() -> set[str]:
    """Fields annotated ``X | None``. ``from __future__ import annotations`` leaves
    the annotation a string, so it is read as written."""
    return {
        f.name
        for f in fields(DaemonComponents)
        if "None" in (part.strip() for part in str(f.type).split("|"))
    }


def test_only_the_listed_components_may_be_none() -> None:
    optional = _optional_fields()
    assert optional == set(OPTIONAL_COMPONENTS), (
        "DaemonComponents' optional fields changed. A part that exists whenever the record "
        "does is built in build_components and typed without `| None`; a part only run_daemon "
        "can build and only the app and shutdown use goes through CaptureLifecycle (R29.12); "
        "a field that is really absent in some root gets a row in OPTIONAL_COMPONENTS saying "
        f"why. Now optional: {sorted(optional)}"
    )


def test_what_the_record_is_built_from_exists_in_a_bare_record(daemon_config: CanaryConfig) -> None:
    components = build_components(daemon_config, load_models=False)
    for name in (
        "role_gate",
        "job_controller",
        "gps_tracker",
        "capture_controller",
        "sequence_detector_controller",
    ):
        assert getattr(components, name) is not None, name
    # The gate is the one the emitter reads, and the controller swaps this record.
    assert components.emitter._roles.gate is components.role_gate  # type: ignore[attr-defined]
    assert components.sequence_detector_controller._components is components


def test_the_capture_controller_follows_whatever_writer_the_record_has(
    daemon_config: CanaryConfig,
) -> None:
    """Built before any writer exists, it answers "no current session" until one is
    wired, and then records into that writer's session."""
    components = build_components(daemon_config, load_models=False)
    with pytest.raises(RuntimeError, match="no current session"):
        components.capture_controller.start_capture(purpose="before the writer")

    writer = ParquetTelemetryWriter(daemon_config.collection.storage_path)
    components.storage_writer = AsyncParquetTelemetryWriter(writer)
    state = components.capture_controller.start_capture(purpose="after the writer")
    assert state.session_path == writer.paths.root
    assert components.capture_controller.current_capture() == state


@pytest.fixture(autouse=True)
def _default_profile() -> Any:
    activate_default_profile()
    yield
    activate_default_profile()


async def test_run_daemon_has_wired_what_a_task_reads_before_that_task_starts(
    daemon_config: CanaryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``| None`` branches in the tick path are other roots' behaviour, not a window
    in the daemon's own start: the writer is on the record when the drain starts, and the
    live source and the replay controller are when inference and the HTTP app do."""
    components = build_components(daemon_config, load_models=False)
    live = MagicMock()
    seen: dict[str, dict[str, bool]] = {}

    def look(task: str) -> None:
        seen[task] = {
            "storage_writer": components.storage_writer is not None,
            "live_source": components.live_source is live,
            "replay_controller": components.replay_controller is not None,
        }

    async def drain(_queue: Any, _writer: Any, stop: asyncio.Event, **_kwargs: Any) -> None:
        look("drain")
        await stop.wait()

    async def inference(*args: Any, **_kwargs: Any) -> None:
        look("inference")
        await next(a for a in args if isinstance(a, asyncio.Event)).wait()

    async def idle(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    async def no_trip_end(*_args: Any, **_kwargs: Any) -> None:
        return None

    @asynccontextmanager
    async def http(_components: Any, *, capture: CaptureLifecycle) -> AsyncIterator[None]:
        look("http")
        seen["http"]["capture_lifecycle"] = isinstance(capture, CaptureLifecycle)
        yield

    monkeypatch.setattr(pipeline_module, "drain_queue_with_broadcast", drain)
    monkeypatch.setattr(runtime, "run_live_inference", inference)
    monkeypatch.setattr(runtime, "build_live_feature_source", lambda _components: live)
    monkeypatch.setattr(runtime, "serve_in_background", http)
    monkeypatch.setattr(runtime, "shutdown_trip_end", no_trip_end)
    for worker in (
        "poll_model_managers",
        "poll_passive_ttl",
        "poll_bus_budget_ttl",
        "run_retention_sweeper",
        "poll_behavior_models",
        "poll_config",
        "_run_brain_scheduler",
    ):
        monkeypatch.setattr(runtime, worker, idle)

    stop = asyncio.Event()
    daemon_task = asyncio.create_task(
        runtime.run_daemon(
            daemon_config,
            stop,
            collectors=[],
            writer=ParquetTelemetryWriter(daemon_config.collection.storage_path),
            components=components,
            enable_live_inference=True,
        )
    )
    try:
        await wait_until(lambda: "http" in seen, what="the daemon reaching its HTTP app")
    finally:
        stop.set()
        await settle(daemon_task)

    wired = {"storage_writer": True, "live_source": True, "replay_controller": True}
    assert seen["drain"]["storage_writer"] is True
    assert {k: seen["inference"][k] for k in wired} == wired
    assert {k: seen["http"][k] for k in wired} == wired
    assert seen["http"]["capture_lifecycle"] is True
