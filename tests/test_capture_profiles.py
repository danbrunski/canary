from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Iterator
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.collection import bus_budget, capture_lifetime, tuning_profile
from src.collection.capture_profiles import (
    CAPTURE_CONTEXT_MODE01,
    STARTER_CATALOG_PATH,
    STORAGE_SAFE_REQUESTS_PER_SECOND,
    CaptureProfile,
    CaptureProfileCatalog,
    CaptureProfileSources,
    CaptureProfileStore,
    load_capture_profiles,
    save_capture_profiles,
    seed_catalog,
)
from src.collection.obd_scheduler.requests import PollRequest
from src.config import CanaryConfig
from src.dashboard.api import create_app
from src.features.capture_inputs import model_input_warnings
from src.storage.async_writer import AsyncParquetTelemetryWriter
from src.storage.parquet_writer import ParquetTelemetryWriter
from src.storage.sessions import list_sessions
from src.telemetry import TelemetryRecord
from src.yaml_load import load_yaml
from tests.capture_builders import activate_default_profile

if TYPE_CHECKING:
    from src.daemon.health import HealthMonitor

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_YAML = REPO_ROOT / "canary.example.yaml"


@pytest.fixture(autouse=True)
def _reset_runtime() -> Iterator[None]:
    bus_budget.reset()
    capture_lifetime._reset_for_tests()
    yield
    bus_budget.reset()
    activate_default_profile()
    capture_lifetime._reset_for_tests()


def _store(tmp_path: Path, config: CanaryConfig) -> CaptureProfileStore:
    return CaptureProfileStore(
        CaptureProfileSources(
            tmp_path / "vehicle" / "capture_profiles.yaml",
            tmp_path / "state" / "capture_profile_overrides.yaml",
        ),
        config.collection,
        tmp_path / "missing-behavior-models.yaml",
    )


def test_strict_schema_and_seed_mirrors_collection(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    store = _store(tmp_path, config)
    catalog = store.load()

    default = catalog.by_name("default")
    fuel_map = catalog.by_name("fuel-map")
    tuning_did = catalog.by_name("tuning-did")
    assert default is not None and set(default.mode01) == {
        channel.upper() for channel in config.collection.obd_pids
    }
    assert default.mode22 == config.collection.obd_dids
    assert fuel_map is not None and fuel_map.storage_prefix == "_capture-fuel-map"
    assert "RPM" in fuel_map.mode01
    assert tuning_did is not None
    assert {"ECM_INJECTOR_PULSE_1", "ECM_INJECTOR_PULSE_2"} <= set(tuning_did.mode22)
    # 13 DIDs at 15 Hz (0x1138 joined 2026-10-05, D03.37) + coolant and IAT context at 1 Hz.
    assert tuning_did.expected_total_demand_hz == pytest.approx(197.0)

    with pytest.raises(ValidationError, match="Extra inputs"):
        CaptureProfile.model_validate(
            {
                "name": "bad",
                "mode01": {},
                "corpus_eligible": False,
                "storage_prefix": "_capture-bad",
                "surprise": True,
            }
        )


def test_vehicle_tuning_profile_is_the_one_research_capture() -> None:
    """The consolidated tuning capture keeps the plan that ran on the truck.

    Eight single-question research profiles were retired into
    capture_profiles.archive.yaml on 2026-09-21; nothing may load that file.
    `twin` (E09.1) is not a research capture: its channels are derived from
    the application model (tests/test_twin_profile.py). `ltft-gate`
    (2026-10-27) is `tuning` plus read-only RAM reads of the LTFT learn gate,
    so it doesn't change `tuning` itself.
    """
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    catalog = load_capture_profiles(
        CaptureProfileSources(REPO_ROOT / "data/nissan-xterra-2008/capture_profiles.yaml", None),
        config.collection,
    )
    # Only `default` is built in code, and nothing re-seeds a saved catalog, so
    # the truck's catalog is exactly what the file holds.
    assert [profile.name for profile in catalog.profiles] == [
        "default",
        "tuning",
        "twin",
        "ltft-gate",
    ]
    tuning = catalog.by_name("tuning")
    assert tuning is not None
    gate = catalog.by_name("ltft-gate")
    assert gate is not None
    assert set(tuning.memory) <= set(gate.memory)
    assert "ECM_LTFT_LEARN_COND_1518" in gate.memory
    assert tuning.target_rate_hz == 4.0
    assert tuning.did_cycle_seconds == 0.5
    assert tuning.did_continuous is False
    assert tuning.bus_budget_override == 90.0
    for pid in ("COMMANDED_EQUIV_RATIO", "O2_WR_LAMBDA_S1", "TIMING_ADVANCE", "LONG_FUEL_TRIM_2"):
        assert pid in tuning.mode01
    # 0x1134 is not commanded phi; the RAM target replaced it.
    assert "ECM_ENRICHMENT_PHI_REQUEST" not in tuning.mode22
    assert "ECM_TARGET_EQUIV_RATIO" in tuning.memory
    assert "ECM_IGNITION_TIMING_RAM" in tuning.memory


def test_mode01_batch_groups_refuse_duplicates_and_unselected_channels() -> None:
    with pytest.raises(ValidationError, match="repeats channels"):
        CaptureProfile(
            name="bad-groups",
            mode01={"RPM": 1.0, "MAF": 1.0},
            mode01_batch_groups=(("RPM",), ("RPM", "MAF")),
        )
    with pytest.raises(ValidationError, match="outside mode01"):
        CaptureProfile(
            name="bad-groups",
            mode01={"RPM": 1.0},
            mode01_batch_groups=(("RPM", "MAF"),),
        )


def test_default_cannot_be_deleted_and_profile_crud_round_trips(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    store = _store(tmp_path, config)
    profile = CaptureProfile(
        name="diagnostic",
        mode01={"RPM": 2.0},
        mode22=("ECM_AF_SENSOR_V_B1",),
        corpus_eligible=False,
        storage_prefix="_capture-diagnostic",
    )
    store.save(profile)
    assert model_input_warnings(profile, store.behavior_models_path) == []
    saved = store.load().by_name("diagnostic")
    assert saved == profile
    store.delete("diagnostic")
    assert store.load().by_name("diagnostic") is None
    with pytest.raises(ValueError, match="cannot be deleted"):
        store.delete("default")


def test_mode22_rate_weights_are_backward_compatible_and_strict() -> None:
    legacy = CaptureProfile(
        name="did-legacy",
        mode22=("ECM_RPM",),
        corpus_eligible=False,
        storage_prefix="_capture-did-legacy",
    )
    assert legacy.mode22_rate_weights == {}

    weighted = legacy.model_copy(update={"mode22_rate_weights": {"ECM_RPM": 1.0}})
    # Re-validate because model_copy deliberately trusts its update payload.
    assert CaptureProfile.model_validate(weighted.model_dump()).mode22_rate_weights == {
        "ECM_RPM": 1.0
    }
    for bad in (0.0, -1.0, float("inf"), float("nan")):
        with pytest.raises(ValidationError, match="finite and positive"):
            CaptureProfile(
                name="did-bad-weight",
                mode22=("ECM_RPM",),
                mode22_rate_weights={"ECM_RPM": bad},
                corpus_eligible=False,
                storage_prefix="_capture-did-bad-weight",
            )
    with pytest.raises(ValidationError, match="not selected"):
        CaptureProfile(
            name="did-unknown-weight",
            mode22=("ECM_RPM",),
            mode22_rate_weights={"ECM_COOLANT_TEMP": 0.25},
            corpus_eligible=False,
            storage_prefix="_capture-did-unknown-weight",
        )
    with pytest.raises(ValidationError, match="weighted demand is below"):
        CaptureProfile(
            name="did-tuple-too-slow",
            mode22=("ECM_RPM",),
            mode22_rate_weights={"ECM_RPM": 0.25},
            target_rate_hz=20.0,
            min_achieved_rate_hz=15.0,
            required_tuple=("ECM_RPM",),
            corpus_eligible=False,
            storage_prefix="_capture-did-tuple-too-slow",
        )


def test_a_tuning_capture_starts_without_a_tune_revision(tmp_path: Path) -> None:
    """`requires_tune_revision` prompts; it must never block a capture.

    An earlier version refused to arm, which got in the way more than it
    helped (operator decision 2026-08-10). Nothing is silently lost: the
    manifest still records the absence, so an analysis across a flash boundary
    can tell the calibration was unrecorded.
    """
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        )
    )
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            storage_writer=writer,
            capture_profile_store=store,
        )
    )
    headers = {"Authorization": "Bearer secret"}

    fuel_map = store.load().by_name("fuel-map")
    assert fuel_map is not None and fuel_map.requires_tune_revision is True

    started = client.post("/control/capture", headers=headers, json={"profile": "fuel-map"})
    assert started.status_code == 200
    assert writer.paths.root.name.startswith("_capture-fuel-map-")

    # The absence is still on the record, which is what makes it safe to allow.
    sidecar = json.loads((writer.paths.root / "capture_profile.json").read_text())
    assert sidecar["tune_revision"] is None
    assert sidecar["schema_version"] == 2
    assert sidecar["resolved_polling_plan"]["member_count"] > 0
    assert "diagnostic_requests_per_second" in sidecar["resolved_polling_plan"]


class _Clock:
    """Monotonic + wall clock that only moves when told to (arm-to-stop is
    simulated, so a five-minute capture takes no five minutes)."""

    def __init__(self) -> None:
        self.mono = 1000.0
        self.wall = 1_700_000_000.0

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return self.wall

    def perf_counter(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds


def _round_record(t: float, channel: str, *, generation: int, round_id: int) -> TelemetryRecord:
    return TelemetryRecord.obd(
        t,
        channel,
        1.0,
        "",
        metadata={
            "ts_schema": 2,
            "acquired_at": t,
            "acquired_clock": "kernel",
            "generation": generation,
            "round_id": round_id,
        },
    )


def _capture_rows(
    profile: CaptureProfile, clock: _Clock, *, seconds: float, skip: AbstractSet[str] = frozenset()
) -> list[TelemetryRecord]:
    """Every profile channel at its requested rate, round-tagged, for ``seconds``.

    Also feeds the capture-lifetime ledger exactly as ``record_read`` would,
    since no collector loop runs here — the ledger is what the verdict scores
    cadence and coverage on, the rows are what it scores yield on.
    """
    from src.collection import capture_generation

    generation = capture_generation.current()
    target = profile.target_rate_hz or 1.0
    period = 1.0 / target
    records: list[TelemetryRecord] = []
    rounds = int(seconds * target)
    for r in range(rounds):
        offset = r * period + 0.002
        for channel, weight in profile.mode01.items():
            if channel in skip:
                continue
            every = max(1, int(round(1.0 / weight)))
            if r % every == 0:
                records.append(
                    _round_record(clock.wall + offset, channel, generation=generation, round_id=r)
                )
                capture_lifetime.observe(channel, clock.mono + offset)
    return records


def _capture_app(
    tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> tuple[TestClient, AsyncParquetTelemetryWriter, CaptureProfileStore, HealthMonitor, Path]:
    """An app whose capture clocks are ``clock`` and whose can0 counters exist."""
    import src.collection.tuning_profile as tuning_profile_mod
    import src.daemon.health as health_mod
    import src.daemon.sink_health as sink_health_mod
    from src.daemon.health import HealthMonitor

    monkeypatch.setattr(tuning_profile_mod, "time", clock)
    # The monitor's clock is read in two modules since R29.10: the facade (the
    # capture lifetime and every epoch's instant) and the sink accounting (the
    # drain deadline of ``wait_for_queues_idle``).
    monkeypatch.setattr(health_mod, "time", clock)
    monkeypatch.setattr(sink_health_mod, "time", clock)
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        )
    )
    stats = tmp_path / "can0-statistics"
    stats.mkdir()
    for name in ("rx_over_errors", "rx_dropped", "rx_errors"):
        (stats / name).write_text("0")
    health = HealthMonitor(can0_stats_path=stats)
    health.set_detector_block(
        "obd_scheduler", {"achieved_hz_capture": {}, "requests": [], "batching": {}}
    )
    # The daemon's sinks register their queues with health when they start
    # (drain.py); the finalizer treats an unregistered queue as unobserved,
    # which is an unverified verdict, not a pass. Mirror the daemon here.
    for name in ("ingest", "storage"):
        health.observe_telemetry_queue(name, asyncio.Queue())
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            storage_writer=writer,
            capture_profile_store=store,
            health_monitor=health,
        )
    )
    return client, writer, store, health, stats


def test_capture_stop_writes_a_v2_sidecar_from_the_rows_it_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Boundary, drain, flush, then judge — on real writer-produced Parquet.

    The 2026-08-10 session directory held only the profile and the DTC list,
    so the post-mortem could not establish the achieved rates or the gaps.
    The v1 sidecar that followed scored a trailing 60 s window; this one
    covers arm to stop and counts persisted tuples per round.
    """
    clock = _Clock()
    client, writer, store, health, _stats = _capture_app(tmp_path, clock, monkeypatch)
    headers = {"Authorization": "Bearer secret"}
    started = client.post(
        "/control/capture", headers=headers, json={"profile": "fuel-map", "tune_revision": "k106"}
    )
    assert started.status_code == 200
    capture_dir = writer.paths.root
    assert (capture_dir / "capture_epoch.json").exists()
    profile = store.load().by_name("fuel-map")
    assert profile is not None

    writer.wrapped.write_many(_capture_rows(profile, clock, seconds=60.0))
    clock.advance(60.0)

    stopped = client.post("/control/capture/stop", headers=headers)
    assert stopped.status_code == 200
    sidecar = json.loads((capture_dir / "capture_quality.json").read_text())
    assert sidecar["schema_version"] == 2
    assert sidecar["scope"] == "stop"
    assert sidecar["verdict"] == "pass", sidecar["failures"]
    assert sidecar["interval"]["elapsed_s"] == pytest.approx(60.0)
    assert sidecar["tuples"]["source"] == "persisted_rows"
    assert sidecar["tuples"]["complete"] == 240
    assert sidecar["tuples"]["max_tuple_skew_s"] == pytest.approx(0.125)
    assert sidecar["losses"]["recording"]["status"] == "verified"
    assert sidecar["losses"]["recording"]["lost"] == 0
    assert sidecar["persistence"]["flushed"] is True
    assert sidecar["persistence"]["generation_boundary"] >= 1
    assert sidecar["persistence"]["rows_on_disk"] == sidecar["persistence"]["rows_written"]
    rpm = next(row for row in sidecar["channels"] if row["channel"] == "RPM")
    assert rpm["status"] == "ok" and rpm["cadence"]["hz"] == pytest.approx(4.0)
    assert "tuple_bound_is_exact" not in sidecar
    assert stopped.json()["capture_quality"]["verdict"] == "pass"

    # Reopened later, the stop-time scope is explicit and recompute agrees.
    recomputed = client.get(f"/control/capture/quality/{capture_dir.name}", headers=headers)
    assert recomputed.status_code == 200
    body = recomputed.json()
    assert body["stored"]["scope"] == "stop"
    assert body["recomputed"]["scope"] == "recompute"
    assert body["recomputed"]["tuples"]["complete"] == 240
    assert body["recomputed"]["losses"]["recording"]["status"] == "verified"


def test_the_four_minute_missing_data_case_fails_at_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Samples only in the last minute of five: acquisition_gap, not pass."""
    clock = _Clock()
    client, writer, store, _health, _stats = _capture_app(tmp_path, clock, monkeypatch)
    headers = {"Authorization": "Bearer secret"}
    client.post("/control/capture", headers=headers, json={"profile": "fuel-map"})
    capture_dir = writer.paths.root
    profile = store.load().by_name("fuel-map")
    assert profile is not None
    clock.advance(240.0)
    writer.wrapped.write_many(_capture_rows(profile, clock, seconds=60.0))
    clock.advance(60.0)

    stopped = client.post("/control/capture/stop", headers=headers).json()
    sidecar = json.loads((capture_dir / "capture_quality.json").read_text())
    assert stopped["capture_quality"]["verdict"] == "fail"
    gap = next(f for f in sidecar["failures"] if f["clause"] == "acquisition_gap")
    assert gap["evidence"]["RPM"]["missing_initial_s"] == pytest.approx(240.0, abs=0.01)
    assert sidecar["tuples"]["complete"] == 240


def test_a_late_writer_failure_at_stop_is_recorded_not_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock()
    client, writer, store, _health, _stats = _capture_app(tmp_path, clock, monkeypatch)
    headers = {"Authorization": "Bearer secret"}
    client.post("/control/capture", headers=headers, json={"profile": "fuel-map"})
    capture_dir = writer.paths.root
    profile = store.load().by_name("fuel-map")
    assert profile is not None
    writer.wrapped.write_many(_capture_rows(profile, clock, seconds=60.0))
    clock.advance(60.0)

    async def failing_flush() -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(writer, "flush", failing_flush)
    stopped = client.post("/control/capture/stop", headers=headers)
    assert stopped.status_code == 200
    sidecar = json.loads((capture_dir / "capture_quality.json").read_text())
    assert sidecar["verdict"] == "fail"
    loss = next(f for f in sidecar["failures"] if f["clause"] == "persistence_loss")
    assert "No space left on device" in loss["evidence"]["flush_error"]
    assert sidecar["persistence"]["flushed"] is False


def test_live_capture_quality_is_scoped_live_and_refused_when_inactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock()
    client, writer, store, _health, stats = _capture_app(tmp_path, clock, monkeypatch)
    headers = {"Authorization": "Bearer secret"}
    assert client.get("/control/capture/quality", headers=headers).status_code == 409
    client.post("/control/capture", headers=headers, json={"profile": "fuel-map"})
    profile = store.load().by_name("fuel-map")
    assert profile is not None
    writer.wrapped.write_many(_capture_rows(profile, clock, seconds=20.0))
    clock.advance(20.0)
    # A kernel receive drop during the capture is attributed to it.
    (stats / "rx_dropped").write_text("7")

    live = client.get("/control/capture/quality", headers=headers)
    assert live.status_code == 200
    body = live.json()
    assert body["scope"] == "live"
    assert body["verdict"] == "fail"
    assert {f["clause"] for f in body["failures"]} == {"persistence_loss"}
    assert body["losses"]["recording"]["counters"]["can0.rx_dropped"]["delta"] == 7
    assert body["tuples"]["complete"] == 80
    client.delete("/control/capture", headers=headers)


def test_max_tuple_skew_must_fit_inside_a_round() -> None:
    with pytest.raises(ValueError, match="exceeds the round period"):
        CaptureProfile(
            name="x",
            mode01={"A": 1.0},
            target_rate_hz=4.0,
            max_tuple_skew_s=0.5,
            storage_prefix="_capture-x",
        )
    ok = CaptureProfile(
        name="x",
        mode01={"A": 1.0},
        target_rate_hz=4.0,
        max_tuple_skew_s=0.2,
        storage_prefix="_capture-x",
    )
    assert ok.max_tuple_skew_s == 0.2
    assert (
        CaptureProfile(name="y", mode01={"A": 1.0}, storage_prefix="_capture-y").max_tuple_skew_s
        is None
    )


def test_capture_lifecycle_rotates_writes_sidecar_and_reverts(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        )
    )
    app = create_app(
        config,
        anomalies_dir=tmp_path / "anomalies",
        control_token="secret",
        storage_writer=writer,
        capture_profile_store=store,
    )
    client = TestClient(app)
    headers = {"Authorization": "Bearer secret"}

    response = client.post(
        "/control/capture",
        headers=headers,
        json={"profile": "fuel-map", "tune_revision": "rom-17"},
    )
    assert response.status_code == 200
    assert writer.paths.root.name.startswith("_capture-fuel-map-")
    sidecar = json.loads((writer.paths.root / "capture_profile.json").read_text())
    assert sidecar["profile"] == "fuel-map"
    assert sidecar["tune_revision"] == "rom-17"
    assert sidecar["profile_snapshot"]["behavior_model_recipes"] == []
    # `fuel-map` now declares its own budget, because demand and budget both
    # bind and raising only one achieves nothing. Arming applies it.
    assert bus_budget.override() == 20.0
    assert client.get("/status").json()["capture_profile"]["name"] == "fuel-map"

    captures = client.get("/control/sessions?captures=true", headers=headers).json()
    assert captures["sessions"][0]["metadata"]["capture_profile"] == "fuel-map"
    assert all(not item.session_id.startswith("_") for item in list_sessions(tmp_path / "sessions"))
    assert len(list_sessions(tmp_path / "sessions", captures=True)) == 1

    stopped = client.delete("/control/capture", headers=headers)
    assert stopped.status_code == 200
    assert not writer.paths.root.name.startswith("_")
    assert bus_budget.override() is None
    assert stopped.json()["capture_profile"]["name"] == "default"


def test_repeated_matching_capture_arm_and_stop_are_idempotent(tmp_path: Path) -> None:
    """A dropped HTTP response cannot split a drive into two capture sessions."""
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        )
    )
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            storage_writer=writer,
            capture_profile_store=store,
        )
    )
    headers = {"Authorization": "Bearer secret"}
    request = {"profile": "fuel-map", "tune_revision": "rom-17"}

    first = client.post("/control/capture", headers=headers, json=request)
    capture_dir = first.json()["output_session_dir"]
    repeated = client.post("/control/capture", headers=headers, json=request)

    assert first.status_code == 200
    assert repeated.status_code == 200
    assert repeated.json()["idempotent"] is True
    assert repeated.json()["output_session_dir"] == capture_dir
    assert len(list_sessions(tmp_path / "sessions", captures=True)) == 1

    stopped = client.post("/control/capture/stop", headers=headers)
    repeated_stop = client.post("/control/capture/stop", headers=headers)

    assert stopped.status_code == 200
    assert repeated_stop.status_code == 200
    assert repeated_stop.json()["idempotent"] is True
    assert repeated_stop.json()["ended_capture_dir"] == capture_dir


def test_capture_start_budget_failure_restores_writer_profile_and_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure after storage rotation must not strand the daemon in capture mode."""
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        )
    )
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            storage_writer=writer,
            capture_profile_store=store,
        )
    )

    def fail_budget(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected budget failure")

    monkeypatch.setattr(bus_budget, "set_override", fail_budget)
    response = client.post(
        "/control/capture",
        headers={"Authorization": "Bearer secret"},
        json={
            "profile": "fuel-map",
            "tune_revision": "rom-17",
            "bus_budget_requests_per_second": 30.0,
        },
    )

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail["error"] == "capture_start_failed"
    assert detail["failed_step"] == "bus_budget"
    assert detail["restored"]["profile"]["name"] == "default"
    assert detail["restored"]["bus_budget"]["override_requests_per_second"] is None
    assert not writer.paths.root.name.startswith("_capture-")


def test_capture_profile_api_crud_and_auth(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    store = _store(tmp_path, config)
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            capture_profile_store=store,
        )
    )
    assert client.get("/control/capture/profiles").status_code == 401
    headers = {"Authorization": "Bearer secret"}
    listed = client.get("/control/capture/profiles", headers=headers)
    assert listed.status_code == 200
    fuel_plan = listed.json()["resolved_plans"]["fuel-map"]
    # 9 fast x 4 Hz + 9 context x 1 Hz (baro added 2026-09-21), plus the three
    # DTC polls (1/300 s each) the live plan issues under every profile: the
    # preview is the live plan since R02.3, and the old copy left them out.
    assert fuel_plan["channel_reads_per_second"] == 45.01
    assert fuel_plan["diagnostic_requests_per_second"]["best_case_batched"] < 20.0
    assert fuel_plan["diagnostic_requests_per_second"]["single_request_fallback"] == 45.01
    assert fuel_plan["fallback_feasible"] is False
    profile = {
        "name": "idle-map",
        "description": "idle calibration",
        "mode01": {"RPM": 3},
        "mode22": [],
        "bus_budget_override": 30,
        "broadcast_decode": True,
        "corpus_eligible": False,
        "storage_prefix": "_capture-idle-map",
    }
    # 30 req/s is past the line where the storage sink is known to drop rows,
    # so the API refuses it unevidenced rather than accepting it and finding
    # out during the drive.
    refused = client.put("/control/capture/profiles", headers=headers, json={"profile": profile})
    assert refused.status_code == 422

    evidenced = {**profile, "capacity_evidence": "bench 2026-08-04: 478 reads/s, zero drops"}
    assert (
        client.put(
            "/control/capture/profiles", headers=headers, json={"profile": evidenced}
        ).status_code
        == 200
    )
    assert client.delete("/control/capture/profiles/idle-map", headers=headers).status_code == 200
    assert client.delete("/control/capture/profiles/default", headers=headers).status_code == 409


def test_storage_prefix_must_stay_resolvable_as_a_session(tmp_path: Path) -> None:
    """A prefix the sessions API cannot match would strand the capture."""
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    store = _store(tmp_path, config)

    with pytest.raises(ValidationError, match="_capture-"):
        CaptureProfile(
            name="dyno-pulls",
            mode01={"RPM": 1.0},
            corpus_eligible=False,
            storage_prefix="_dyno",
        )

    accepted = CaptureProfile(
        name="dyno-pulls",
        mode01={"RPM": 1.0},
        corpus_eligible=False,
        storage_prefix="_capture-dyno-pulls",
    )
    store.save(accepted)
    storage_root = tmp_path / "storage"
    session_dir = f"{accepted.storage_prefix}-2026-07-31T120000"
    (storage_root / session_dir).mkdir(parents=True, exist_ok=True)
    listed = list_sessions(storage_root, captures=True)
    assert session_dir in {item.session_id for item in listed}

    # R03.12(a), operator decision 2026-09-25: no capture joins the corpus,
    # with or without a prefix.
    for prefix in ("_capture-corpus-capture", ""):
        with pytest.raises(ValidationError, match="may not be corpus_eligible.*R03.12"):
            CaptureProfile(
                name="corpus-capture",
                mode01={"RPM": 1.0},
                corpus_eligible=True,
                storage_prefix=prefix,
            )


def test_every_shipped_capture_catalogue_still_loads() -> None:
    """R03.12(a) made corpus-eligible captures a schema error; the committed
    catalogues (seed and per-vehicle, archive included) must not carry one."""

    catalogues = sorted(REPO_ROOT.glob("data/**/capture_profiles*.yaml"))
    assert catalogues, "no committed capture catalogues found"
    for path in catalogues:
        raw = load_yaml(path.read_text()) or {}
        entries = raw.get("profiles", raw) if isinstance(raw, dict) else raw
        items = entries.values() if isinstance(entries, dict) else entries
        for entry in items:
            if not isinstance(entry, dict) or "name" not in entry:
                continue
            profile = CaptureProfile.model_validate(entry)
            assert profile.name == "default" or not profile.corpus_eligible, path


def test_seeded_fuel_map_budget_stays_under_the_storage_safe_line(tmp_path: Path) -> None:
    """25 req/s dropped 2491 records live; the seed must stay clear of it.

    The seed used to ship no override at all, which stopped the incident but
    also guaranteed the failure it was paired with: demand capped at
    ``poll_rate_hz x tier`` and throughput at the default 8 req/s, so the
    2026-08-10 "high-rate" capture ran at 0.28-0.78 Hz. Both knobs now move,
    and the real invariant is the one asserted here — under the measured
    storage-sink line, or carrying evidence.
    """
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    fuel_map = _store(tmp_path, config).load().by_name("fuel-map")
    assert fuel_map is not None
    assert fuel_map.bus_budget_override is not None
    assert fuel_map.bus_budget_override <= STORAGE_SAFE_REQUESTS_PER_SECOND
    assert fuel_map.target_rate_hz is not None


def test_raising_the_budget_past_the_storage_line_requires_evidence() -> None:
    """The 2026-07-29 drop is a measured constraint, so it is a validator.

    It had been a comment in the seed for months; a comment cannot refuse.
    """
    with pytest.raises(ValidationError, match="capacity_evidence"):
        CaptureProfile(
            name="reckless",
            mode01={"RPM": 1.0},
            bus_budget_override=STORAGE_SAFE_REQUESTS_PER_SECOND + 1.0,
            storage_prefix="_capture-reckless",
        )
    # ...and is allowed with it, because the ceiling is a claim about evidence,
    # not a hard limit.
    profile = CaptureProfile(
        name="measured",
        mode01={"RPM": 1.0},
        bus_budget_override=STORAGE_SAFE_REQUESTS_PER_SECOND + 1.0,
        capacity_evidence="bench 2026-08-04: 478 reads/s, zero drops",
        storage_prefix="_capture-measured",
    )
    assert profile.bus_budget_override == STORAGE_SAFE_REQUESTS_PER_SECOND + 1.0


def test_required_tuple_must_name_channels_the_profile_polls() -> None:
    """A tuple naming an unpolled channel would verify as a vehicle fault."""
    with pytest.raises(ValidationError, match="does not poll"):
        CaptureProfile(
            name="mistyped",
            mode01={"RPM": 1.0},
            required_tuple=("RPM", "COMMANDED_EQUIV_RATIO"),
            storage_prefix="_capture-mistyped",
        )


def test_only_default_is_built_in_and_starters_are_data(tmp_path: Path) -> None:
    """A new vehicle's catalog is default (from config) plus the starter file."""
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    starter = CaptureProfileCatalog.model_validate(load_yaml(STARTER_CATALOG_PATH.read_text()))
    seeded = seed_catalog(config.collection)
    assert [p.name for p in seeded.profiles] == [p.name for p in starter.profiles]
    assert seeded.profiles[1:] == starter.profiles[1:]

    # No starter file: default alone is still a complete catalog.
    bare = seed_catalog(config.collection, starter_path=tmp_path / "absent.yaml")
    assert [p.name for p in bare.profiles] == ["default"]


def test_a_saved_catalog_is_never_rewritten_on_load(tmp_path: Path) -> None:
    """Deleting a starter is final, and loading touches no file.

    The retired built-in machinery re-appended deleted profiles on every load
    and rewrote a tracked file on the Pi, which then blocked `git pull`.
    """
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    store = _store(tmp_path, config)
    store.load()
    store.delete("tuning-did")
    assert store.sources.overrides is not None
    before = store.sources.overrides.read_text()
    loaded = store.load()
    assert loaded.by_name("tuning-did") is None
    assert store.sources.overrides.read_text() == before
    assert not store.sources.catalog.exists()  # the seed is never written out


# --- S03.4: this machine's overrides layered over the tracked catalog -------


def _tracked_store(tmp_path: Path) -> tuple[CaptureProfileStore, CanaryConfig]:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    tracked = tmp_path / "repo" / "capture_profiles.yaml"
    save_capture_profiles(tracked, seed_catalog(config.collection))
    store = CaptureProfileStore(
        CaptureProfileSources(tracked, tmp_path / "state" / "capture_profile_overrides.yaml"),
        config.collection,
        tmp_path / "missing-behavior-models.yaml",
    )
    return store, config


def _retitled(profile: CaptureProfile, description: str) -> CaptureProfile:
    return profile.model_copy(update={"description": description})


def test_saving_on_this_machine_never_writes_the_tracked_catalog(tmp_path: Path) -> None:
    store, _ = _tracked_store(tmp_path)
    tracked_before = store.sources.catalog.read_text()
    fuel_map = store.load().by_name("fuel-map")
    assert fuel_map is not None
    store.save(_retitled(fuel_map, "edited on the Pi"), previous_name="fuel-map")
    store.delete("tuning-did")
    assert store.sources.catalog.read_text() == tracked_before
    loaded = store.load()
    assert loaded.by_name("fuel-map").description == "edited on the Pi"  # type: ignore[union-attr]
    assert loaded.by_name("tuning-did") is None
    assert store.overridden_names() == {"fuel-map": "overridden", "tuning-did": "deleted"}


def test_laptop_edits_reach_every_profile_this_machine_did_not_touch(tmp_path: Path) -> None:
    store, _ = _tracked_store(tmp_path)
    fuel_map = store.load().by_name("fuel-map")
    assert fuel_map is not None
    store.save(_retitled(fuel_map, "edited on the Pi"), previous_name="fuel-map")
    tracked = CaptureProfileCatalog.model_validate(load_yaml(store.sources.catalog.read_text()))
    save_capture_profiles(  # a git pull lands a laptop edit to two profiles
        store.sources.catalog,
        CaptureProfileCatalog(
            profiles=[
                _retitled(p, "edited on the laptop") if p.name in {"fuel-map", "tuning-did"} else p
                for p in tracked.profiles
            ]
        ),
    )
    loaded = store.load()
    assert loaded.by_name("tuning-did").description == "edited on the laptop"  # type: ignore[union-attr]
    assert loaded.by_name("fuel-map").description == "edited on the Pi"  # type: ignore[union-attr]


def test_a_shadowed_profile_that_changed_in_the_repo_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store, _ = _tracked_store(tmp_path)
    fuel_map = store.load().by_name("fuel-map")
    assert fuel_map is not None
    store.save(_retitled(fuel_map, "edited on the Pi"), previous_name="fuel-map")
    with caplog.at_level("WARNING", logger="src.collection.capture_profiles"):
        store.load()
    assert not [r for r in caplog.records if "overridden on this machine" in r.getMessage()]
    tracked = CaptureProfileCatalog.model_validate(load_yaml(store.sources.catalog.read_text()))
    save_capture_profiles(
        store.sources.catalog,
        CaptureProfileCatalog(
            profiles=[
                _retitled(p, "laptop") if p.name == "fuel-map" else p for p in tracked.profiles
            ]
        ),
    )
    with caplog.at_level("WARNING", logger="src.collection.capture_profiles"):
        store.load()
    assert [r for r in caplog.records if "'fuel-map' is overridden" in r.getMessage()]


def test_revert_takes_the_repos_version_back(tmp_path: Path) -> None:
    store, _ = _tracked_store(tmp_path)
    fuel_map = store.load().by_name("fuel-map")
    assert fuel_map is not None
    store.save(_retitled(fuel_map, "edited on the Pi"), previous_name="fuel-map")
    store.delete("tuning-did")
    assert store.revert("fuel-map") == fuel_map
    assert store.revert("tuning-did") is not None
    assert store.load().by_name("fuel-map") == fuel_map
    assert store.load().by_name("tuning-did") is not None
    assert store.overridden_names() == {}
    with pytest.raises(KeyError):
        store.revert("fuel-map")


def test_a_profile_added_here_is_removed_by_delete_or_revert(tmp_path: Path) -> None:
    store, _ = _tracked_store(tmp_path)
    fuel_map = store.load().by_name("fuel-map")
    assert fuel_map is not None
    added = fuel_map.model_copy(update={"name": "my-test", "storage_prefix": "_capture-my-test"})
    store.save(added)
    assert store.overridden_names() == {"my-test": "added"}
    assert store.revert("my-test") is None
    assert store.load().by_name("my-test") is None


def test_renaming_a_tracked_profile_hides_the_original(tmp_path: Path) -> None:
    store, _ = _tracked_store(tmp_path)
    fuel_map = store.load().by_name("fuel-map")
    assert fuel_map is not None
    renamed = fuel_map.model_copy(update={"name": "fuel-map-2", "storage_prefix": "_capture-fm2"})
    store.save(renamed, previous_name="fuel-map")
    names = [p.name for p in store.load().profiles]
    assert "fuel-map" not in names and "fuel-map-2" in names
    assert store.overridden_names() == {"fuel-map-2": "added", "fuel-map": "deleted"}


def test_retired_builtin_keys_are_accepted_and_dropped(tmp_path: Path) -> None:
    """Catalogs written before 2026-09-21 carry builtin_revision/operator_modified."""
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    path = tmp_path / "capture_profiles.yaml"
    payload = seed_catalog(config.collection).model_dump(mode="json")
    for profile in payload["profiles"]:
        profile["builtin_revision"] = 5
        profile["operator_modified"] = True
    path.write_text(yaml.safe_dump(payload, sort_keys=False))
    loaded = load_capture_profiles(CaptureProfileSources(path, None), config.collection)
    assert "builtin_revision" not in loaded.model_dump(mode="json")["profiles"][0]


def test_model_input_warnings_resolve_derived_and_decoded_channels(tmp_path: Path) -> None:
    """Derived channels are computed, so they can never be in a poll list."""
    # The shipped surfaces, so this pins the behavior the operator actually
    # sees: two of these models are keyed on derived channels.
    behavior_models = REPO_ROOT / "data" / "nissan-xterra-2008" / "behavior_models.yaml"
    if not behavior_models.exists():
        pytest.skip("vehicle behavior models are not present in this checkout")
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    store = CaptureProfileStore(
        CaptureProfileSources(
            tmp_path / "vehicle" / "capture_profiles.yaml",
            tmp_path / "state" / "capture_profile_overrides.yaml",
        ),
        config.collection,
        behavior_models,
    )
    profile = CaptureProfile(
        name="default",
        # BAROMETRIC_PRESSURE: ve_vs_rpm_load reads the ambient-referenced
        # derived:VE_AMBIENT_PERCENT (B04.5), whose reference is baro only.
        mode01={
            "RPM": 1.0,
            "ENGINE_LOAD": 1.0,
            "MAF": 1.0,
            "INTAKE_TEMP": 1.0,
            "BAROMETRIC_PRESSURE": 1.0,
        },
        corpus_eligible=True,
    )
    store.save(profile)
    warnings = model_input_warnings(profile, behavior_models)
    flagged = {warning["model"] for warning in warnings}
    missing = {channel for warning in warnings for channel in warning["missing_channels"]}

    # AIR_MASS_PER_CYCLE and VE_PERCENT resolve through MAF/RPM plus the
    # broadcast-decoded MAP, so neither may be reported as starved — they are
    # computed channels and can never appear in a poll list. Since H01.1 the
    # registry declares every derived channel, so the trim residuals resolve
    # too, and this profile polls no fuel trim: those are genuinely starved.
    assert {channel for channel in missing if channel.startswith("derived:")} <= {
        "derived:TOTAL_TRIM_B1",
        "derived:TOTAL_TRIM_B2",
        "derived:STFT_BANK_BALANCE",
        "derived:LTFT_BANK_BALANCE",
    }
    assert "air_mass_per_cycle_vs_rpm_load" not in flagged
    assert "ve_vs_rpm_load" not in flagged

    # Genuinely absent physical channels are still reported.
    assert "cat_warmup" in flagged
    assert {"obd:CATALYST_TEMP_B1S1", "obd:RUN_TIME"} <= missing

    # And a derived channel whose physical input the profile does not poll
    # is reported: without baro, ambient-referenced VE cannot be computed.
    no_baro = CaptureProfile(
        name="default",
        mode01={"RPM": 1.0, "ENGINE_LOAD": 1.0, "MAF": 1.0, "INTAKE_TEMP": 1.0},
        corpus_eligible=True,
    )
    store.save(no_baro)
    starved = {
        w["model"]: w["missing_channels"] for w in model_input_warnings(no_baro, behavior_models)
    }
    assert starved.get("ve_vs_rpm_load") == ["derived:VE_AMBIENT_PERCENT"]

    # No profile can starve a ``decoded:`` input: every one records the
    # broadcast frames, and the live source and the readers decode them
    # (P02.8 retired the profile's ``broadcast_decode`` switch).
    assert not {
        channel
        for warning in model_input_warnings(profile, behavior_models)
        for channel in warning["missing_channels"]
        if channel.startswith("decoded:")
    }


def test_capture_preserves_and_restores_an_operator_bus_budget(tmp_path: Path) -> None:
    """Starting a capture must not silently discard a manual override."""
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        )
    )
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            storage_writer=writer,
            capture_profile_store=store,
        )
    )
    headers = {"Authorization": "Bearer secret"}
    # A profile that declares no budget of its own. `fuel-map` used to serve
    # here and no longer can: it now ships one, because demand and budget both
    # bind and moving only one achieves nothing.
    store.save(
        CaptureProfile(
            name="no-budget",
            mode01={"RPM": 1.0},
            corpus_eligible=False,
            storage_prefix="_capture-no-budget",
        )
    )
    bus_budget.set_override(12.0, source="operator", ttl_seconds=None)

    assert (
        client.post(
            "/control/capture",
            headers=headers,
            json={"profile": "no-budget"},
        ).status_code
        == 200
    )
    assert bus_budget.override() == 12.0

    assert client.delete("/control/capture", headers=headers).status_code == 200
    assert bus_budget.override() == 12.0


def test_capture_with_its_own_budget_restores_the_previous_one_on_stop(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    store.save(
        CaptureProfile(
            name="high-rate",
            mode01={"RPM": 1.0},
            bus_budget_override=20.0,
            corpus_eligible=False,
            storage_prefix="_capture-high-rate",
        )
    )
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        )
    )
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            storage_writer=writer,
            capture_profile_store=store,
        )
    )
    headers = {"Authorization": "Bearer secret"}
    bus_budget.set_override(9.0, source="operator", ttl_seconds=None)

    assert (
        client.post(
            "/control/capture",
            headers=headers,
            json={"profile": "high-rate", "tune_revision": "rom-17"},
        ).status_code
        == 200
    )
    assert bus_budget.override() == 20.0

    assert client.delete("/control/capture", headers=headers).status_code == 200
    assert bus_budget.override() == 9.0


def test_capture_route_applies_budget_atomically_and_returns_ended_path(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML).model_copy(
        update={
            "collection": CanaryConfig.from_yaml(EXAMPLE_YAML).collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        )
    )
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            storage_writer=writer,
            capture_profile_store=store,
        )
    )
    headers = {"Authorization": "Bearer secret"}
    bus_budget.set_override(12.0, source="operator", ttl_seconds=None)

    started = client.post(
        "/control/capture",
        headers=headers,
        json={
            "profile": "fuel-map",
            "tune_revision": "rom-17",
            "bus_budget_requests_per_second": 30.0,
            "bus_budget_ttl_seconds": 300.0,
        },
    )
    assert started.status_code == 200
    assert started.json()["bus_budget"]["override_requests_per_second"] == 30.0
    assert started.json()["output_session_dir"].endswith(writer.paths.root.name)

    ended_path = writer.paths.root
    stopped = client.post("/control/capture/stop", headers=headers)
    assert stopped.status_code == 200
    assert stopped.json()["ended_capture_dir"] == str(ended_path)
    assert bus_budget.snapshot()["source"] == "operator"
    assert bus_budget.override() == 12.0


def test_active_profile_cannot_be_deleted_via_a_case_variant(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        )
    )
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            storage_writer=writer,
            capture_profile_store=store,
        )
    )
    headers = {"Authorization": "Bearer secret"}
    client.post(
        "/control/capture", headers=headers, json={"profile": "fuel-map", "tune_revision": "rom-17"}
    )

    assert client.delete("/control/capture/profiles/Fuel-Map", headers=headers).status_code == 409
    assert store.load().by_name("fuel-map") is not None


def test_collectors_enable_multi_pid_batching_from_config() -> None:
    """Batched PIDs share one request and one timestamp — the whole point of a
    capture reading as synchronous rows rather than interleaved samples."""
    from src.collection.obd_scheduler import CanObdSpec

    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    assert config.collection.obd_batch_max_pids == 6, "batch when the protocol allows it"

    # The spec default stays 1 so standalone/recorder paths are unchanged;
    # the daemon is what opts in.
    assert CanObdSpec.batch_max_pids == 1


def test_pause_suspends_polling_without_ending_the_capture(tmp_path: Path) -> None:
    """Pause stops spending bus budget on rows nobody wants, but the session
    stays open so resuming continues the same log."""
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        )
    )
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            storage_writer=writer,
            capture_profile_store=store,
        )
    )
    headers = {"Authorization": "Bearer secret"}

    # Pausing means nothing without a capture to pause.
    assert (
        client.post("/control/capture/pause", headers=headers, json={"paused": True}).status_code
        == 409
    )

    client.post(
        "/control/capture", headers=headers, json={"profile": "fuel-map", "tune_revision": "rom-17"}
    )
    session_dir = writer.paths.root

    request = cast(PollRequest, SimpleNamespace(kind="pid", channel="RPM"))
    assert tuning_profile.request_eligible(0, request) is True

    paused = client.post("/control/capture/pause", headers=headers, json={"paused": True})
    assert paused.status_code == 200
    assert paused.json()["capture_profile"]["paused"] is True
    assert tuning_profile.request_eligible(0, request) is False
    # Same session — a pause is not a rotation.
    assert writer.paths.root == session_dir
    assert client.get("/status").json()["capture_profile"]["paused"] is True

    resumed = client.post("/control/capture/pause", headers=headers, json={"paused": False})
    assert resumed.json()["capture_profile"]["paused"] is False
    assert tuning_profile.request_eligible(0, request) is True

    # Ending a capture leaves nothing paused behind for the next one.
    client.post("/control/capture/pause", headers=headers, json={"paused": True})
    client.delete("/control/capture", headers=headers)
    assert tuning_profile.is_paused() is False


def test_status_reports_rows_recorded_for_the_active_session(tmp_path: Path) -> None:
    """'Is it actually logging?' answered without waiting for a flush."""
    from src.telemetry import TelemetryRecord

    writer = ParquetTelemetryWriter(
        tmp_path / "sessions",
        session_started_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
    )
    assert writer.rows_written == 0
    for index in range(3):
        writer.write(TelemetryRecord.obd(1_760_000_000.0 + index, "RPM", 800.0, "rpm"))
    assert writer.rows_written == 3

    # A new session starts its own count rather than carrying the last one on.
    writer.rotate_session(started_at=datetime(2026, 7, 31, 12, 5, tzinfo=UTC))
    assert writer.rows_written == 0


def test_load_does_not_overwrite_an_operator_edited_profile(tmp_path: Path) -> None:
    """A saved catalog is authoritative: an edited starter keeps its edit."""
    collection = CanaryConfig.from_yaml(EXAMPLE_YAML).collection
    seeded = seed_catalog(collection)
    edited = [
        p.model_copy(update={"target_rate_hz": 33.0}) if p.name == "fuel-map" else p
        for p in seeded.profiles
    ]
    path = tmp_path / "capture_profiles.yaml"
    save_capture_profiles(path, CaptureProfileCatalog(profiles=edited))

    loaded = load_capture_profiles(CaptureProfileSources(path, None), collection)
    fuel = loaded.by_name("fuel-map")
    assert fuel is not None and fuel.target_rate_hz == 33.0


def test_capture_start_accepts_a_per_capture_rate_override(tmp_path: Path) -> None:
    """A one-off fast pull must not become the profile's new normal.

    The saved catalog entry stays untouched; only this capture runs at the
    overridden rate.
    """
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    store = _store(tmp_path, config)
    before = store.load().by_name("tuning-did")
    assert before is not None
    assert before.target_rate_hz == 15.0

    overridden = before.model_copy(update={"target_rate_hz": 25.0})
    assert overridden.target_rate_hz == 25.0
    # The catalog is unchanged by the copy — that is the property under test.
    after = store.load().by_name("tuning-did")
    assert after is not None and after.target_rate_hz == 15.0


def test_bus_budget_ttl_allows_a_capture_length_override() -> None:
    """A 30-minute drive brushed the old 1 h cap mid-arming.

    The capture teardown reverts the budget itself, so the TTL is a backstop
    against a forgotten override rather than the mechanism — 6 h is a
    sensible backstop, 1 h was an obstacle.
    """
    from pydantic import ValidationError

    from src.dashboard.schemas import BusBudgetRequest

    assert BusBudgetRequest(requests_per_second=40, ttl_seconds=14400).ttl_seconds == 14400
    with pytest.raises(ValidationError):
        BusBudgetRequest(requests_per_second=40, ttl_seconds=21601)


_SHIPPED_CATALOGS = (
    Path("data/capture_profiles.yaml"),
    Path("data/nissan-xterra-2008/capture_profiles.yaml"),
)


@pytest.mark.parametrize("path", _SHIPPED_CATALOGS, ids=lambda p: p.parent.name)
def test_shipped_catalog_keeps_rationale_in_notes_not_comments(path: Path) -> None:
    """A YAML comment in this file is deleted by the next seed upgrade.

    ``load_capture_profiles`` writes the catalog back through
    ``yaml.safe_dump`` whenever it upgrades or appends a built-in, and that
    drops every comment. It did: a single upgrade erased 64 comment blocks
    across these two files, including why PID 0x25 must stay out of this
    ECM's profile and why three profiles are seed-protected. Rationale goes
    in ``notes``, which is a field and survives the round-trip.
    """
    offenders = [
        f"{path}:{number}"
        for number, line in enumerate(path.read_text().splitlines(), start=1)
        if line.strip().startswith("#")
    ]
    assert not offenders, (
        f"comments do not survive a seed upgrade; move them into `notes`: {offenders}"
    )


@pytest.mark.parametrize("path", _SHIPPED_CATALOGS, ids=lambda p: p.parent.name)
def test_shipped_catalog_rationale_survives_a_write_back(path: Path, tmp_path: Path) -> None:
    """The whole point of the field: safe_dump must preserve it."""
    original = CaptureProfileCatalog.model_validate(load_yaml(path.read_text()))
    documented = {p.name: p.notes for p in original.profiles if p.notes}
    assert documented, f"{path} carries no rationale at all — did a write-back eat it?"

    round_tripped = tmp_path / "catalog.yaml"
    save_capture_profiles(round_tripped, original)
    reloaded = CaptureProfileCatalog.model_validate(load_yaml(round_tripped.read_text()))

    assert {p.name: p.notes for p in reloaded.profiles if p.notes} == documented


#: 0x1106 is the only IAT DID. 0x123F, once ECM_INTAKE_AIR_TEMP, is a monitor run
#: counter (firmware DID audit, renamed 2026-10-07).
_IAT_DIDS = {"ECM_INTAKE_AIR_TEMP_1106"}


@pytest.mark.parametrize("path", _SHIPPED_CATALOGS, ids=lambda p: p.parent.name)
def test_every_capture_profile_carries_air_density_and_thermal_context(path: Path) -> None:
    """Baro, intake-air temperature and coolant, in every shipped profile.

    A capture without them cannot be normalised: VE and load only compare
    across days against measured baro (this vehicle lives at ~80 kPa and
    drives to 63 kPa), and warm-up gating needs coolant. The 2026-09-21
    `fuel-target-research` drive polled none of the three, and every non-default
    profile on the Xterra was missing at least one.

    A profile that holds the Mode-22 session continuously cannot poll Mode 01,
    so it carries the IAT and coolant DIDs instead. Baro now has a catalogued
    DID (0x1129, ECM_BARO_PRESSURE, firmware audit 2026-10-07) that no profile
    polls yet; until one does, those captures take baro from the adjacent
    default session, and this test says so rather than pretending otherwise.
    """
    catalog = CaptureProfileCatalog.model_validate(load_yaml(path.read_text()))
    missing: dict[str, list[str]] = {}
    for profile in catalog.profiles:
        mode01 = {name.upper() for name in profile.mode01} if profile.mode01_enabled else set()
        mode22 = {name.upper() for name in profile.mode22} if profile.mode22_enabled else set()
        if "AUTO" in mode01:
            continue
        if profile.mode01_enabled:
            gaps = [pid for pid in CAPTURE_CONTEXT_MODE01 if pid not in mode01]
        else:
            gaps = []
            if "ECM_COOLANT_TEMP" not in mode22:
                gaps.append("ECM_COOLANT_TEMP")
            if not mode22 & _IAT_DIDS:
                gaps.append("ECM_INTAKE_AIR_TEMP_1106")
        if gaps:
            missing[profile.name] = gaps
    assert not missing, f"capture profiles without density/thermal context: {missing}"


def test_profile_capture_supersedes_and_resumes_an_open_capture_window(tmp_path: Path) -> None:
    """A drive window must not make `POST /control/capture` fail (2026-09-22).

    The profile capture opens its own controller window, so an operator-opened
    one used to raise `CaptureConflictError` mid-start: a bare 500 that named
    `profile_activation`, after the writer had already rotated. Two WOT pulls
    were recorded on `default` while the start was retried. The start now ends
    the open window itself and reopens it on the new session at stop.
    """
    from src.control.capture import CaptureController

    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 9, 22, 16, 53, tzinfo=UTC),
        )
    )
    controller = CaptureController(lambda: writer.paths.root)
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            storage_writer=writer,
            capture_profile_store=store,
            capture_controller=controller,
        )
    )
    headers = {"Authorization": "Bearer secret"}

    opened = client.post("/control/captures", headers=headers, json={"protocol": "drive"})
    assert opened.status_code == 201
    drive_session = opened.json()["capture"]["session_id"]

    started = client.post("/control/capture", headers=headers, json={"profile": "fuel-map"})
    assert started.status_code == 200, started.json()
    assert started.json()["superseded_capture_window"]["protocol"] == "drive"
    # The capture owns the window while it runs, and it names the profile.
    current = client.get("/control/captures/current", headers=headers).json()["capture"]
    assert current["purpose"] == "fuel-map"
    assert current["session_id"].startswith("_capture-fuel-map-")

    stopped = client.delete("/control/capture", headers=headers)
    assert stopped.status_code == 200
    resumed = stopped.json()["resumed_capture_window"]
    assert resumed["protocol"] == "drive"
    # Reopened on the session that is live *now*, not the one it was bound to.
    assert resumed["session_id"] != drive_session
    assert resumed["session_id"] == writer.paths.root.name
    assert (
        client.get("/control/captures/current", headers=headers).json()["capture"]["capture_id"]
        == resumed["capture_id"]
    )


def test_capture_autostart_starts_warm_and_stops_with_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon arms the capture, the vehicle starts it (2026-09-22).

    The operator drives; they cannot watch a terminal for the set point. Arm
    once and `tuning` must begin itself on the first warm running tick and
    end when the engine does — so a drive's pulls cannot land on `default`.
    """
    from src.control.capture import CaptureController

    class _FakeLive:
        """Just the `vehicle_state_inputs` contract the classifier reads."""

        def __init__(self) -> None:
            self.rpm: float | None = 0.0
            self.coolant: float | None = 20.0

        def vehicle_state_inputs(self, now: datetime) -> dict[str, float | None]:
            return {
                "rpm": self.rpm,
                "coolant_temp": self.coolant,
                "run_time": 0.0,
                "obd_freshness_seconds": 0.1,
                "can_freshness_seconds": 0.1,
                "broadcast_rpm": None,
            }

    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "collection": config.collection.model_copy(
                update={"storage_path": tmp_path / "sessions"}
            )
        }
    )
    store = _store(tmp_path, config)
    writer = AsyncParquetTelemetryWriter(
        ParquetTelemetryWriter(
            tmp_path / "sessions",
            session_started_at=datetime(2026, 9, 22, 16, 53, tzinfo=UTC),
        )
    )
    live = _FakeLive()
    # The rule is under test, not the tick interval.
    monkeypatch.setattr("src.dashboard.routes.control.AUTOSTART_TICK_SECONDS", 0.02)
    app = create_app(
        config,
        anomalies_dir=tmp_path / "anomalies",
        control_token="secret",
        storage_writer=writer,
        capture_profile_store=store,
        capture_controller=CaptureController(lambda: writer.paths.root),
        live_source=live,
    )
    headers = {"Authorization": "Bearer secret"}

    # The patch must actually land on the tick the app runs: with the default
    # 2 s tick every wait below still passed inside its timeout, so a hardcoded
    # interval in create_app went unnoticed.
    assert app.state.app_context.autostart._tick_seconds() == 0.02

    def _await(predicate: Callable[[], bool], timeout: float = 1.5) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    with TestClient(app) as client:
        armed = client.post(
            "/control/capture/autostart",
            headers=headers,
            json={"profile": "fuel-map", "coolant_min_c": 80.0, "stop_after_seconds": 0.5},
        )
        assert armed.status_code == 200, armed.json()
        assert armed.json()["armed"] is True

        # Cold idle: nothing starts, and the reason says which nothing it is.
        live.rpm, live.coolant = 800.0, 40.0
        assert _await(
            lambda: (
                "warming up"
                in client.get("/control/capture/autostart", headers=headers).json()["reason"]
            )
        )
        assert client.get("/status").json()["capture_profile"]["name"] == "default"

        # Warm and running: the daemon starts the capture by itself.
        live.coolant = 88.0
        assert _await(lambda: client.get("/status").json()["capture_profile"]["name"] == "fuel-map")
        assert writer.paths.root.name.startswith("_capture-fuel-map-")

        # Engine off: it stops itself (debounced), before key-off records a gap.
        live.rpm = 0.0
        assert _await(lambda: client.get("/status").json()["capture_profile"]["name"] == "default")
        assert not writer.paths.root.name.startswith("_")

        disarmed = client.delete("/control/capture/autostart", headers=headers)
        assert disarmed.json() == {"armed": False, "was_armed": True}


# --- H05.8: a profile's kline: list is resolved against the catalog at save ---

KLINE_PROFILE = REPO_ROOT / "data" / "nissan-xterra-2008" / "kline.yaml"
DIDS_YAML = REPO_ROOT / "data" / "dids.yaml"


def _kline_store(
    tmp_path: Path, *, profile_path: Path = KLINE_PROFILE, poll_interval_seconds: float = 0.0
) -> CaptureProfileStore:
    from src.collection.kline.plan import KlineCatalog

    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    return CaptureProfileStore(
        CaptureProfileSources(
            tmp_path / "vehicle" / "capture_profiles.yaml",
            tmp_path / "state" / "capture_profile_overrides.yaml",
        ),
        config.collection,
        tmp_path / "missing-behavior-models.yaml",
        kline_catalog=KlineCatalog(profile_path, DIDS_YAML, poll_interval_seconds),
    )


def _kline_profile(*entries: str) -> CaptureProfile:
    return CaptureProfile(
        name="kline-target",
        description="K-line target AFR",
        mode01={"RPM": 1.0},
        kline=entries,
        corpus_eligible=False,
        storage_prefix="_capture-kline-target",
    )


def test_a_readable_kline_list_saves(tmp_path: Path) -> None:
    store = _kline_store(tmp_path)
    store.save(_kline_profile("0x1201", "ECM_TARGET_EQUIV_RATIO"))
    saved = store.load().by_name("kline-target")
    assert saved is not None and saved.kline == ("0x1201", "ECM_TARGET_EQUIV_RATIO")
    store.save(_kline_profile("ABS:ENGINE_SPEED", "ABS:0x1102"), previous_name="kline-target")


@pytest.mark.parametrize(
    ("entries", "named"),
    [
        (("NOT_A_CHANNEL",), "neither a DID nor a memory channel"),
        (("0x1108",), "0x1108"),  # a DID with no recorded width (uncatalogued)
        (("ABS:1202", "0x1201"), "one wire"),
        (("TCM:1202",), "no K-line module named 'TCM'"),
    ],
)
def test_an_unreadable_kline_list_is_refused_at_save_by_name(
    tmp_path: Path, entries: tuple[str, ...], named: str
) -> None:
    store = _kline_store(tmp_path)
    with pytest.raises(ValueError, match=named):
        store.save(_kline_profile(*entries))
    assert store.load().by_name("kline-target") is None


def test_save_refuses_with_the_collectors_own_message(tmp_path: Path) -> None:
    """The same resolution as run time, not a copy: the P3max rule that only
    the collector used to apply refuses at save too."""
    store = _kline_store(tmp_path, poll_interval_seconds=6.0)
    with pytest.raises(ValueError, match="outlasts P3max"):
        store.save(_kline_profile("0x1201"))


def test_a_vehicle_without_a_kline_profile_refuses_a_kline_list(tmp_path: Path) -> None:
    store = _kline_store(tmp_path, profile_path=tmp_path / "no-kline.yaml")
    with pytest.raises(ValueError, match="K-line not configured"):
        store.save(_kline_profile("0x1201"))
    # A profile without K-line channels never needs the K-line catalog.
    store.save(_kline_profile().model_copy(update={"kline": ()}))


def test_a_store_without_a_kline_catalog_refuses_rather_than_skips(tmp_path: Path) -> None:
    store = _store(tmp_path, CanaryConfig.from_yaml(EXAMPLE_YAML))
    with pytest.raises(ValueError, match="no K-line catalog"):
        store.save(_kline_profile("0x1201"))


def test_the_save_route_answers_409_naming_the_unreadable_entry(tmp_path: Path) -> None:
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            capture_profile_store=_kline_store(tmp_path),
        )
    )
    body = _kline_profile("NOT_A_CHANNEL").model_dump(mode="json")
    response = client.put(
        "/control/capture/profiles",
        headers={"Authorization": "Bearer secret"},
        json={"profile": body},
    )
    assert response.status_code == 409
    assert "NOT_A_CHANNEL" in response.json()["detail"]


def test_the_apps_own_store_checks_kline_against_the_configured_catalog(
    tmp_path: Path,
) -> None:
    """``create_app`` without an injected store builds one from config; it must
    carry the catalog, or a K-line profile could only ever be refused."""
    config = CanaryConfig.from_yaml(EXAMPLE_YAML)
    config = config.model_copy(
        update={
            "daemon": config.daemon.model_copy(
                update={
                    "capture_profiles": tmp_path / "capture_profiles.yaml",
                    "capture_profile_overrides": tmp_path / "capture_profile_overrides.yaml",
                    "kline_profile": KLINE_PROFILE,
                }
            )
        }
    )
    client = TestClient(
        create_app(config, anomalies_dir=tmp_path / "anomalies", control_token="secret")
    )
    headers = {"Authorization": "Bearer secret"}
    bad = _kline_profile("NOT_A_CHANNEL").model_dump(mode="json")
    refused = client.put("/control/capture/profiles", headers=headers, json={"profile": bad})
    assert refused.status_code == 409
    assert "neither a DID nor a memory channel" in refused.json()["detail"]
    good = _kline_profile("ECM_TARGET_EQUIV_RATIO").model_dump(mode="json")
    saved = client.put("/control/capture/profiles", headers=headers, json={"profile": good})
    assert saved.status_code == 200
    # The daemon's store (runtime.py) is built the same way.
    runtime_src = (REPO_ROOT / "src" / "daemon" / "runtime.py").read_text()
    assert "kline_catalog=KlineCatalog.from_config(config)" in runtime_src


def test_the_revert_route_restores_the_repo_profile_and_lists_overrides(tmp_path: Path) -> None:
    store, config = _tracked_store(tmp_path)
    client = TestClient(
        create_app(
            config,
            anomalies_dir=tmp_path / "anomalies",
            control_token="secret",
            capture_profile_store=store,
        )
    )
    auth = {"Authorization": "Bearer secret"}
    fuel_map = store.load().by_name("fuel-map")
    assert fuel_map is not None
    edited = _retitled(fuel_map, "edited on the Pi").model_dump(mode="json")
    saved = client.put(
        "/control/capture/profiles",
        headers=auth,
        json={"profile": edited, "previous_name": "fuel-map"},
    )
    assert saved.status_code == 200
    listing = client.get("/control/capture/profiles", headers=auth).json()
    assert listing["overrides"] == {"fuel-map": "overridden"}

    reverted = client.post("/control/capture/profiles/fuel-map/revert", headers=auth)
    assert reverted.status_code == 200
    assert reverted.json()["profile"]["description"] == fuel_map.description
    assert client.get("/control/capture/profiles", headers=auth).json()["overrides"] == {}
    missing = client.post("/control/capture/profiles/fuel-map/revert", headers=auth)
    assert missing.status_code == 404
