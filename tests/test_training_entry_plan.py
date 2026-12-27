"""R27.8/R27.9: the training entries' decisions as functions of their inputs.

``_sequence_columns`` decides what a sequence model trains on from the frame
alone (no scaler, no model); ``train_sequence_detector`` trains on exactly that
plan. ``prepare_training_inputs`` decides which rows train for any caller, not
only ``scripts/retrain.py``. The bit-level pins are
``tests/test_training_preamble_golden.py``; these name the contracts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest

pytest.importorskip("torch")

from scripts import retrain  # noqa: E402
from src.analysis import training_disposition as old_disposition  # noqa: E402
from src.behavior.behavior_models import load_behavior_models_if_present  # noqa: E402
from src.config import CanaryConfig  # noqa: E402
from src.features.feature_build import build_feature_frame  # noqa: E402
from src.features.feature_policy import resolve_feature_policy  # noqa: E402
from src.models import (  # noqa: E402
    benchmark_gate,
    evaluation_corpus,
    gate_harness,
    publish,
    training_disposition,
    training_entry,
    training_inputs,
)
from src.models.feedback import FeedbackStore  # noqa: E402
from src.models.sequence_training import ValidationChoice  # noqa: E402
from src.paths import BINDINGS_YAML  # noqa: E402
from src.storage.parquet_writer import write_records_to_parquet  # noqa: E402
from src.telemetry import TelemetryRecord  # noqa: E402
from src.vehicle.profiles import scoped_config_for_tooling  # noqa: E402
from tests.configs import isolated_config  # noqa: E402

#: Polled on one drive only; a PID the serving ``default`` profile polls.
ONE_DRIVE_ONLY = "CATALYST_TEMP_B2S1"


class _StopError(Exception):
    """Raised by the stand-in trainer once it has seen its arguments."""


def _session(root: Path, name: str, *, start: float, extra: bool) -> Path:
    records: list[TelemetryRecord] = []
    for i in range(90):
        t = start + i
        records.extend(
            [
                TelemetryRecord.obd(t, "RPM", 780.0 + (i % 4) * 30.0, "rpm"),
                TelemetryRecord.obd(t, "SPEED", 20.0 + float(i % 5), "km/h"),
                TelemetryRecord.obd(t, "THROTTLE_POS", 6.0 + (i % 3), "%"),
            ]
        )
        if extra:
            records.append(TelemetryRecord.obd(t, ONE_DRIVE_ONLY, 400.0 + (i % 7), "degC"))
    write_records_to_parquet(records, root / name, max_rows=10_000)
    return root / name


def _config(tmp_path: Path) -> CanaryConfig:
    config = isolated_config(tmp_path, "example")
    block = config.models.lstm_autoencoder.model_copy(
        update={
            "sequence_length": 6,
            "validation_fraction": 0.3,
            "suppress_channels": ["obd:THROTTLE_POS"],
        }
    )
    config = config.model_copy(
        update={"models": config.models.model_copy(update={"lstm_autoencoder": block})}
    )
    return scoped_config_for_tooling(config, None)


def _corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[list[Path], pd.DataFrame]:
    monkeypatch.setenv("CANARY_FEATURE_WORKERS", "1")
    root = tmp_path / "sessions"
    sessions = [
        _session(root, f"2026-05-1{i}T120000", start=1_778_500_000.0 + 86_400 * i, extra=i == 2)
        for i in range(3)
    ]
    frame = build_feature_frame(sessions, _config(tmp_path), bindings_path=BINDINGS_YAML)
    # The validation drive is the one that polled ONE_DRIVE_ONLY.
    monkeypatch.setattr(
        training_entry,
        "choose_validation_sessions",
        lambda *_a, **_k: ValidationChoice(
            sessions=(sessions[2].name,), record={"sessions": [sessions[2].name]}
        ),
    )
    return sessions, frame


def test_the_column_plan_is_decided_from_the_frame_without_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sessions, frame = _corpus(tmp_path, monkeypatch)
    config = _config(tmp_path)
    plan = training_entry._sequence_columns(
        frame,
        config,
        training_entry.SEQUENCE_BACKBONES["lstm"],
        policy=resolve_feature_policy(config, bindings_path=BINDINGS_YAML),
        bindings_path=BINDINGS_YAML,
        sequence_length=None,
        stride=None,
        feature_set="all_channels",
    )
    validation = plan.validation_choice.sessions[0]
    assert plan.sequence_length == 6
    # The validation drive never reaches the scaler.
    assert validation not in plan.scaler_fit_sessions()
    assert set(plan.scaler_fit_sessions()) == set(frame["session"]) - {validation}
    # Observed only on the validation drive: dropped and named.
    assert plan.unobserved_in_training
    assert all(ONE_DRIVE_ONLY in c for c in plan.unobserved_in_training)
    # Suppressed by config, with its rolling siblings: dropped and named.
    assert plan.suppressed and all("THROTTLE_POS" in c for c in plan.suppressed)
    assert not set(plan.columns) & {*plan.unobserved_in_training, *plan.suppressed}
    records = plan.schema_records()
    assert records[training_entry.UNOBSERVED_IN_TRAINING_SCHEMA_KEY] == sorted(
        plan.unobserved_in_training
    )
    assert records[training_entry.ROWS_WITHOUT_DRIVE_SCHEMA_KEY] == plan.rows_without_drive


def test_the_trainer_trains_on_exactly_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, frame = _corpus(tmp_path, monkeypatch)
    config = _config(tmp_path)
    backend = training_entry.SEQUENCE_BACKBONES["lstm"]
    policy = resolve_feature_policy(config, bindings_path=BINDINGS_YAML)
    plan = training_entry._sequence_columns(
        frame,
        config,
        backend,
        policy=policy,
        bindings_path=BINDINGS_YAML,
        sequence_length=None,
        stride=None,
        feature_set="all_channels",
    )
    seen: dict[str, Any] = {}

    def _fake(_backend: object, dataset: Any, *_a: object, **kwargs: Any) -> None:
        seen.update(columns=tuple(dataset.feature_columns), **kwargs)
        raise _StopError

    monkeypatch.setattr(training_entry, "train_sequence_autoencoder", _fake)
    with pytest.raises(_StopError):
        training_entry.train_sequence_detector(
            backend, sessions, config, tmp_path / "out", feature_frame=frame, feature_policy=policy
        )
    assert seen["columns"] == plan.columns
    assert seen["scaler_fit_sessions"] == plan.scaler_fit_sessions()
    assert seen["scaler_fit_until"] == plan.scaler_fit_until()
    assert seen["validation_choice"] == plan.validation_choice
    for key, value in plan.schema_records().items():
        assert seen["feature_spec"][key] == value


def test_both_entries_name_the_catalog_they_were_given_when_nothing_trains(
    tmp_path: Path,
) -> None:
    """The IF's copy of this refusal hard-coded ``data/bindings.yaml`` where
    the sequence entry named the catalog in use (R27.8)."""
    config = _config(tmp_path)
    empty = pd.DataFrame(
        {
            "session": ["a", "a"],
            "timestamp": pd.date_range("2026-05-12T00:00:00Z", periods=2, freq="s"),
        }
    )
    bindings = tmp_path / "my-bindings.yaml"
    policy = resolve_feature_policy(config, bindings_path=BINDINGS_YAML)
    with pytest.raises(ValueError, match="my-bindings.yaml present"):
        training_entry.train_isolation_forest(
            [],
            config,
            tmp_path / "if",
            bindings_path=bindings,
            feature_frame=empty,
            feature_policy=policy,
        )
    with pytest.raises(ValueError, match="my-bindings.yaml present"):
        training_entry.build_sequence_dataset(
            training_entry.SEQUENCE_BACKBONES["lstm"],
            [],
            config,
            bindings_path=bindings,
            feature_frame=empty,
        )


def test_evaluation_sessions_are_recorded_only_when_there_are_some() -> None:
    from types import SimpleNamespace

    trained: Any = SimpleNamespace()
    assert training_entry._with_evaluation_sessions(trained, None) is trained
    assert training_entry._with_evaluation_sessions(trained, []) is trained


def test_a_missing_behavior_artifact_loads_as_none(tmp_path: Path) -> None:
    assert load_behavior_models_if_present(tmp_path / "behavior_models.yaml") is None


def test_the_old_paths_are_the_moved_objects() -> None:
    assert vars(retrain)["TrainingInputs"] is training_inputs.TrainingInputs
    assert retrain._apply_quarantine_exclusion is training_inputs.apply_quarantine_exclusion
    assert retrain._compute_disposition_summary is training_inputs.compute_disposition_summary
    for name in old_disposition.__all__:
        assert getattr(old_disposition, name) is getattr(training_disposition, name), name
    assert set(training_disposition.__all__) <= set(old_disposition.__all__)


def test_the_holdouts_and_gates_are_the_library_s() -> None:
    """R27.9: holdout selection and both post-retrain gates moved into the
    library; the script's ``_hold_out``, ``_run_benchmark_gate``,
    ``_evaluate_on_drives`` and ``_run_alert_budget_gate`` are thin wrappers
    (kept as phase names and monkeypatch targets) over these objects."""
    assert vars(retrain)["retrain_holdouts"] is evaluation_corpus.retrain_holdouts
    assert vars(retrain)["run_benchmark_gate"] is benchmark_gate.run_benchmark_gate
    assert vars(retrain)["run_alert_budget_gate"] is publish.run_alert_budget_gate
    assert vars(retrain)["evaluate_on_drives"] is gate_harness.evaluate_on_drives
    assert retrain.BENCHMARK_SEED is gate_harness.BENCHMARK_SEED


def _labelled_frame(tmp_path: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    frame = pd.DataFrame(
        {
            "session": ["drive-a"] * 3,
            "timestamp": pd.to_datetime(
                ["2026-05-17T12:00:00Z", "2026-05-17T12:00:01Z", "2026-05-17T12:00:02Z"],
                utc=True,
            ),
            "obd:RPM": [700.0, 999.0, 710.0],
        }
    )
    store = FeedbackStore(tmp_path / "feedback.jsonl")
    store.record(
        event={
            "timestamp": "2026-05-17T12:00:01Z",
            "window_start_timestamp": "2026-05-17T12:00:00Z",
            "window_end_timestamp": "2026-05-17T12:00:02Z",
            "source": "isolation_forest",
            "model_version": "if_v1",
            "score": 1.0,
            "session": "drive-a",
        },
        label="true_positive",
    )
    return frame, store.labels()


def _prepare(
    tmp_path: Path, labels: dict[str, Any], *, quarantine: bool = False
) -> training_inputs.TrainingInputs:
    return training_inputs.prepare_training_inputs(
        [tmp_path / "drive-a"],
        [],
        _config(tmp_path),
        evaluation_sessions=[],
        train_isolation_forest=True,
        train_sequence=False,
        bindings_path=BINDINGS_YAML,
        profile_slug=None,
        feature_cache_dir=None,
        rebuild_feature_cache=False,
        feedback_labels=labels,
        feedback_window_seconds=0.0,
        quarantine_exclusion=quarantine,
        ledger_path=tmp_path / "runs.jsonl",
        disposition_summary=False,
    )


def test_any_caller_gets_the_screened_frame_and_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The feedback policy used to exist only inside ``scripts/retrain.py``."""
    frame, labels = _labelled_frame(tmp_path)
    monkeypatch.setattr(training_inputs, "build_feature_frame", lambda *a, **k: frame)
    with pytest.raises(training_inputs.TrainingInputsError) as refused:
        _prepare(tmp_path, labels)
    assert str(refused.value) == "feedback policy excluded every training row"
    assert refused.value.feedback_report is not None
    assert refused.value.feedback_report.excluded_rows == 3

    monkeypatch.setattr(
        training_inputs, "build_feature_frame", lambda *a, **k: frame.assign(session="drive-b")
    )
    inputs = _prepare(tmp_path, labels)
    screened = inputs.feature_kwargs["feature_frame"]
    assert len(screened) == 3  # another drive's label excludes nothing here
    assert inputs.calibration_policy["feedback_labels"] == {
        "applied": False,
        "reason": "no feedback labels",
    }


def test_a_failed_build_names_its_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _broken(*_a: object, **_k: object) -> pd.DataFrame:
        raise OSError("disk gone")

    monkeypatch.setattr(training_inputs, "build_feature_frame", _broken)
    with pytest.raises(training_inputs.TrainingInputsError, match=r"^preprocessing: disk gone$"):
        _prepare(tmp_path, {}, quarantine=True)
