"""Tests for the anomaly-model training CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from scripts.train_anomaly_model import (
    main,
    train,
)
from src.columns import MODE_COLUMN
from src.config import CanaryConfig
from src.features import feature_pipeline, session_resampling
from src.features.feature_pipeline import (
    ALL_MODE,
    build_feature_frame,
    build_feature_spec,
    reconcile_feature_frame_to_spec,
)
from src.features.feature_pipeline import (
    segment_or_constant as _segment_or_constant,
)
from src.features.feature_pipeline import (
    trainable_feature_columns as _trainable_feature_columns,
)
from src.storage.parquet_writer import TELEMETRY_SCHEMA
from src.yaml_load import load_yaml
from tests.configs import EXAMPLE_YAML, example_config


@pytest.fixture(autouse=True)
def _isolated_training_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R27.9: ``main`` screens with the operator's feedback labels and the
    ledger's golden baselines; never the repo's own files in a test."""
    import scripts.train_anomaly_model as script

    monkeypatch.setattr(script, "FEEDBACK_PATH", tmp_path / "control" / "anomaly_feedback.jsonl")
    monkeypatch.setattr(script, "LEDGER_PATH", tmp_path / "control" / "training_runs.jsonl")


@pytest.fixture
def no_quarantine_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    """These single synthetic CAN sessions ramp coolant, which the window-local
    quarantine screen masks (79 of 163 rows of ``__std``): enough to drop the
    one mode below its fit-row floor. The screen ``main`` applies is pinned in
    ``tests/test_training_preamble_golden.py`` (scripts group); here it is the
    CLI flow under test."""
    from src.models import training_inputs

    monkeypatch.setattr(
        training_inputs,
        "apply_quarantine_exclusion",
        lambda frame, _config, *, ledger_path: (frame, {}, {}),
    )


# ---------------------------------------------------------------------------
# Synthetic Parquet session + bindings fixtures
# ---------------------------------------------------------------------------


def _write_can_session(
    root: Path,
    name: str,
    *,
    can_id: int = 0x551,
    n_frames: int = 240,
    period_s: float = 0.25,
) -> Path:
    """A Parquet session with CAN frames on one ID, byte 0 ramping then steady.

    Mimics a coolant-warmup-then-plateau signal so the decoded byte has a
    realistic distribution for the IF to learn.
    """
    session = root / name
    session.mkdir()
    rows = []
    base = pd.Timestamp("2026-05-11T12:00:00Z")
    for i in range(n_frames):
        # Byte 0: ramp 80 → 200 over the first third, then hold ~200 with jitter.
        if i < n_frames // 3:
            b0 = 80 + int(120 * i / (n_frames // 3))
        else:
            b0 = 198 + (i % 3)
        payload = bytes([b0, (i % 7), 0, 0])
        rows.append(
            {
                "timestamp": (base + pd.Timedelta(seconds=i * period_s)).to_pydatetime(),
                "source": "can",
                "channel": f"0x{can_id:X}",
                "value_number": None,
                "value_text": None,
                "value_bool": None,
                "unit": "",
                "payload": payload,
                "metadata_json": json.dumps({"can_id": can_id, "dlc": 4}),
            }
        )
    table = pa.Table.from_pylist(rows, schema=TELEMETRY_SCHEMA)
    pq.write_table(table, session / "telemetry-00000.parquet")  # type: ignore[no-untyped-call, unused-ignore]
    return session


def _write_bindings(path: Path, *, can_id: int = 0x551) -> None:
    path.write_text(
        f"""
schema_version: 1
signals:
  - name: ECM_COOLANT_TEMP
    module: ECM
    can_id: 0x{can_id:X}
    byte_start: 0
    byte_length: 1
    scale: 1.0
    offset: -40.0
    unit: degC
    confidence: high
  - name: ECM_AUX_BYTE
    module: ECM
    can_id: 0x{can_id:X}
    byte_start: 1
    byte_length: 1
    confidence: medium
"""
    )


def _config() -> CanaryConfig:
    config = example_config()
    # These tests train on small synthetic sessions (a couple hundred rows
    # after resampling + rolling-window warmup) — comfortably under the
    # production min_samples_per_mode floor (Task 2.2). Lower it so the
    # fixtures still exercise a real trained model rather than sparsity.
    config.models.isolation_forest.min_samples_per_mode = 5
    # ...and the per-mode drive floors (A04.4): one synthetic drive.
    config.models.isolation_forest.min_training_drives_per_mode = 1
    config.models.isolation_forest.min_calibration_drives_per_mode = 1
    return config


# ---------------------------------------------------------------------------
# build_feature_frame
# ---------------------------------------------------------------------------


def test_build_feature_frame_produces_decoded_feature_columns(tmp_path: Path) -> None:
    session = _write_can_session(tmp_path, "sess1")
    bindings = tmp_path / "bindings.yaml"
    _write_bindings(bindings)

    features = build_feature_frame([session], _config(), bindings_path=bindings)
    cols = set(features.columns)
    assert "decoded:ECM_COOLANT_TEMP" in cols
    assert "decoded:ECM_AUX_BYTE" in cols
    # Rolling-feature derivatives present
    assert "decoded:ECM_COOLANT_TEMP__mean" in cols
    assert "decoded:ECM_COOLANT_TEMP__std" in cols
    assert "decoded:ECM_COOLANT_TEMP__roc" in cols
    # Decoded columns are numeric
    assert pd.api.types.is_numeric_dtype(features["decoded:ECM_COOLANT_TEMP"])


def test_build_feature_frame_without_bindings_still_works(tmp_path: Path) -> None:
    """Missing bindings file → no decoded columns, but pipeline doesn't crash."""
    session = _write_can_session(tmp_path, "sess1")
    features = build_feature_frame([session], _config(), bindings_path=tmp_path / "nope.yaml")
    assert not any(str(c).startswith("decoded:") for c in features.columns)
    # Still has the structural columns
    assert "session" in features.columns
    assert "timestamp" in features.columns


def test_build_feature_frame_uses_disk_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _write_can_session(tmp_path, "sess1")
    bindings = tmp_path / "bindings.yaml"
    _write_bindings(bindings)
    cache_dir = tmp_path / "feature-cache"

    features = build_feature_frame(
        [session],
        _config(),
        bindings_path=bindings,
        cache_dir=cache_dir,
    )
    assert len(list(cache_dir.glob("*.pkl"))) == 1

    def _fail_read(*_args: object, **_kwargs: object) -> pd.DataFrame:
        raise AssertionError("cache hit should not re-read the session")

    # Both readers the per-session chain can reach, patched where it calls them
    # (R14: session_resampling owns the chain, not the feature_pipeline facade).
    monkeypatch.setattr(session_resampling, "read_session", _fail_read)
    monkeypatch.setattr(session_resampling, "reduce_session", _fail_read)
    cached = build_feature_frame(
        [session],
        _config(),
        bindings_path=bindings,
        cache_dir=cache_dir,
    )

    pd.testing.assert_frame_equal(cached, features)

    # The patch is on the executed path: a rebuild reaches the reader and fails
    # (the failing session is skipped, so nothing readable is left).
    with pytest.raises(ValueError, match="no readable sessions"):
        build_feature_frame(
            [session],
            _config(),
            bindings_path=bindings,
            cache_dir=cache_dir,
            force_rebuild=True,
            max_workers=1,
        )


def test_feature_frame_cache_key_changes_when_bindings_change(tmp_path: Path) -> None:
    session = _write_can_session(tmp_path, "sess1")
    bindings = tmp_path / "bindings.yaml"
    _write_bindings(bindings)

    before = feature_pipeline.build_feature_frame_cache_key(
        [session],
        _config(),
        bindings_path=bindings,
    )
    bindings.write_text(bindings.read_text().replace("ECM_AUX_BYTE", "ECM_AUX_BYTE_ALT"))
    after = feature_pipeline.build_feature_frame_cache_key(
        [session],
        _config(),
        bindings_path=bindings,
    )

    assert after != before


# ---------------------------------------------------------------------------
# _segment_or_constant
# ---------------------------------------------------------------------------


def test_segment_or_constant_adds_constant_mode_when_no_obd(tmp_path: Path) -> None:
    resampled = pd.DataFrame(
        {
            "session": ["s1"] * 3,
            "timestamp": pd.date_range("2026-05-11T12:00:00Z", periods=3, freq="1s"),
            "decoded:ECM_COOLANT_TEMP": [100.0, 105.0, 110.0],
        }
    )
    out, fell_back = _segment_or_constant(resampled, _config())
    assert MODE_COLUMN in out.columns
    assert (out[MODE_COLUMN] == ALL_MODE).all()
    assert fell_back  # 4.7 — no segmenter inputs is a real runtime fallback


def test_segment_or_constant_uses_segmenter_when_obd_present(tmp_path: Path) -> None:
    resampled = pd.DataFrame(
        {
            "session": ["s1"] * 3,
            "timestamp": pd.date_range("2026-05-11T12:00:00Z", periods=3, freq="1s"),
            "obd:RPM": [800.0, 850.0, 900.0],
            "obd:SPEED": [0.0, 0.0, 0.0],
            "obd:THROTTLE_POS": [10.0, 12.0, 11.0],
            # Warm coolant so the example config's idle/warmup split resolves
            # to idle (warmup wants coolant_temp_max=70).
            "obd:COOLANT_TEMP": [85.0, 85.0, 85.0],
        }
    )
    out, fell_back = _segment_or_constant(resampled, _config())
    assert MODE_COLUMN in out.columns
    # With RPM<900 and speed 0, the example config's "idle" mode should match.
    assert (out[MODE_COLUMN] != ALL_MODE).any() or (out[MODE_COLUMN] == "idle").any()
    assert not fell_back  # 4.7 — real segmentation ran, not a fallback


def test_segment_or_constant_single_mode_flag_overrides_segmenter(tmp_path: Path) -> None:
    """single_operating_mode=True forces a constant 'all' mode even when the
    OBD segmenter inputs are present."""
    resampled = pd.DataFrame(
        {
            "session": ["s1"] * 3,
            "timestamp": pd.date_range("2026-05-11T12:00:00Z", periods=3, freq="1s"),
            "obd:RPM": [800.0, 850.0, 900.0],
            "obd:SPEED": [0.0, 0.0, 0.0],
            "obd:THROTTLE_POS": [10.0, 12.0, 11.0],
        }
    )
    config = _config()
    config.preprocessing.single_operating_mode = True
    out, fell_back = _segment_or_constant(resampled, config)
    assert (out[MODE_COLUMN] == ALL_MODE).all()
    # 4.7 — an explicit config choice, not a diagnostic-worthy fallback.
    assert not fell_back


# ---------------------------------------------------------------------------
# _trainable_feature_columns
# ---------------------------------------------------------------------------


def test_trainable_columns_excludes_structural_gap_and_allnan():
    import numpy as np

    df = pd.DataFrame(
        {
            "session": ["s1"] * 3,
            "timestamp": pd.date_range("2026-05-11T12:00:00Z", periods=3, freq="1s"),
            MODE_COLUMN: ["all"] * 3,
            # obd: rather than decoded: — a decoded: column is only a candidate
            # when its binding is confirmed/high in the catalog, which is not
            # what this test is about (see test_feature_pipeline for that gate).
            "obd:GOOD": [1.0, 2.0, 3.0],
            "obd:GOOD__gap": [False, True, False],
            "obd:ALLNAN": [np.nan, np.nan, np.nan],
            "obd:STRINGY": ["a", "b", "c"],
        }
    )
    cols = _trainable_feature_columns(df)
    assert "obd:GOOD" in cols
    assert "obd:GOOD__gap" not in cols
    assert "obd:ALLNAN" not in cols  # all-NaN dropped
    assert "obd:STRINGY" not in cols  # non-numeric dropped
    assert "session" not in cols
    assert MODE_COLUMN not in cols


def test_feature_spec_records_health_and_dropped_columns():
    import numpy as np

    df = pd.DataFrame(
        {
            "session": ["s1"] * 3,
            "timestamp": pd.date_range("2026-05-11T12:00:00Z", periods=3, freq="1s"),
            MODE_COLUMN: ["idle"] * 3,
            "obd:RPM": [800.0, 800.0, 800.0],
            "obd:SPEED": [0.0, 1.0, 2.0],
            "deviation:coolant_warmup": [np.nan, np.nan, np.nan],
        }
    )
    feature_columns = _trainable_feature_columns(df)

    spec = build_feature_spec(df, feature_columns, config=_config())

    assert spec["feature_spec_version"] == 1
    # obd:RPM is corpus-constant in this fixture → dropped as zero-variance
    # (a dead-poll channel that later comes alive floods attribution — the
    # obd:ABSOLUTE_LOAD lesson) and documented in dropped_constant_columns.
    assert spec["feature_columns"] == ["obd:SPEED"]
    assert spec["feature_dtypes"]["obd:SPEED"] == "float64"
    assert spec["source_prefixes"] == ["obd"]
    assert spec["preprocessing"]["resample_hz"] == _config().preprocessing.resample_hz
    health = spec["feature_health"]
    assert health["constant_columns"] == []  # no constants survive selection
    assert health["dropped_constant_columns"] == ["obd:RPM"]
    assert health["dropped_all_nan_columns"] == ["deviation:coolant_warmup"]
    assert health["columns"]["obd:SPEED"]["unique_finite_count"] == 3


def test_feature_spec_matches_golden_contract_for_fixture_frame():
    import numpy as np

    df = pd.DataFrame(
        {
            "session": ["s1"] * 3,
            "timestamp": pd.date_range("2026-05-11T12:00:00Z", periods=3, freq="1s"),
            MODE_COLUMN: ["idle"] * 3,
            "obd:RPM": [800.0, 800.0, 800.0],
            "obd:SPEED": [0.0, 1.0, 2.0],
            "deviation:coolant_warmup": [np.nan, np.nan, np.nan],
        }
    )

    assert build_feature_spec(df, _trainable_feature_columns(df), config=_config()) == {
        "feature_spec_version": 1,
        # obd:RPM is corpus-constant here → excluded from the trained set
        # (zero-variance drop) and recorded in dropped_constant_columns.
        "feature_columns": ["obd:SPEED"],
        "feature_dtypes": {"obd:SPEED": "float64"},
        "source_prefixes": ["obd"],
        "behavior_model_columns": [],
        "feature_health": {
            "row_count": 3,
            "candidate_feature_count": 3,
            "selected_feature_count": 1,
            "dropped_all_nan_columns": ["deviation:coolant_warmup"],
            "dropped_constant_columns": ["obd:RPM"],
            # deviation:coolant_warmup is all-NaN here, so its coverage is 0.0
            # — reported so a blind-IF diagnosis reads off the manifest.
            # obd:RPM is absent: it was dropped for zero variance, not sparsity
            # (its coverage is 1.0, above the floor).
            "dropped_low_coverage_columns": {"deviation:coolant_warmup": 0.0},
            # The one number that answers "can this IF score a row at all?"
            "min_selected_coverage": 1.0,
            "all_nan_columns": [],
            "constant_columns": [],
            "non_finite_columns": [],
            "columns": {
                "obd:SPEED": {
                    "dtype": "float64",
                    "non_null_count": 3,
                    "finite_count": 3,
                    "nan_count": 0,
                    "non_finite_count": 0,
                    "unique_finite_count": 3,
                    "constant": False,
                },
            },
        },
        # No decoded:/did: channel in this fixture, so policy gated nothing.
        "feature_policy_exclusions": {},
        # Refused by name whether or not the frame carries them. P02.13's
        # TARGET_AFR / AFR_ERROR_B* refusal lifted once the Xterra verified its
        # load axis (P02.14); the axis channel itself, a DID view of 0x1208, is
        # refused as a second copy of did:ECM_AIR_CHARGE.
        "feature_policy_standing_exclusions": {
            "derived:BASE_FUEL_SCHEDULE": (
                "did_view: derived:BASE_FUEL_SCHEDULE is did:ECM_AIR_CHARGE times a "
                "constant (dids.yaml evidence 'uprev_stream_definition_vs_displayed_csv'); "
                "the source is the feature, and the view would be a second copy of one "
                "reading (P02.14)"
            )
        },
        "preprocessing": {
            "resample_hz": 1,
            "rolling_window_seconds": 30,
            "operating_modes": [
                "city",
                "cornering",
                "hard_brake",
                "highway",
                "idle",
                "idle_high",
                "idle_transient",
                "koeo",
                "launch",
                "warmup",
            ],
        },
        # GRU-D serve mirrors the resampler's max_gap = (1/hz) × factor (2.0).
        "max_gap_seconds": 2.0,
        # P02.10 — the broadcast stale class (collection.broadcast_stale_timeout_seconds).
        "broadcast_max_gap_seconds": 10.0,
        # 1.1/1.2 — slow-channel (coolant/IAT/baro) ffill/gap ceiling, default.
        "slow_channel_max_gap_seconds": 120.0,
        # P02.11 — the calibration the derived AFR channels read; a
        # profile-less example config names the absent top-level file.
        "afr_calibration": {"path": str(_config().daemon.afr_calibration), "sha256": None},
        # P02.12 — the behavior models the frame's deviation columns came from.
        "behavior_models": {"path": str(_config().daemon.behavior_models), "sha256": None},
    }


def test_reconcile_feature_frame_to_spec_aligns_missing_and_extra_columns():
    import math

    frame = pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-05-11T12:00:00Z", periods=1, freq="1s"),
            "session": ["live"],
            MODE_COLUMN: ["idle"],
            "obd:RPM": ["800.0"],
            "obd:EXTRA": [1.0],
        }
    )
    schema = {
        "feature_columns": ["obd:RPM", "obd:SPEED"],
        "feature_dtypes": {"obd:RPM": "float64", "obd:SPEED": "float64"},
        "mode_column": MODE_COLUMN,
        "timestamp_column": "timestamp",
        "session_column": "session",
    }

    aligned, report = reconcile_feature_frame_to_spec(frame, schema)

    assert aligned.columns.tolist() == ["timestamp", "session", MODE_COLUMN, "obd:RPM", "obd:SPEED"]
    assert aligned["obd:RPM"].iloc[0] == 800.0
    assert math.isnan(aligned["obd:SPEED"].iloc[0])
    assert report.missing_feature_columns == ("obd:SPEED",)
    assert report.extra_feature_columns == ("obd:EXTRA",)
    assert report.filled_feature_columns == ("obd:SPEED",)
    assert report.has_divergence is True


# ---------------------------------------------------------------------------
# train — end to end
# ---------------------------------------------------------------------------


def test_train_writes_artifact_and_manifest(tmp_path: Path) -> None:
    pytest.importorskip("joblib")
    pytest.importorskip("sklearn")
    # n_frames=650 (~163 rows after resample) clears the production
    # min_samples_per_mode floor (Task 2.2, 100 fit rows after the 20 %
    # calibration holdout) — these tests go through `main`'s real
    # canary.example.yaml config, not the lowered `_config()` fixture above.
    session = _write_can_session(tmp_path, "sess1", n_frames=650)
    bindings = tmp_path / "bindings.yaml"
    _write_bindings(bindings)
    out = tmp_path / "model"

    trained = train([session], _config(), out, bindings_path=bindings)

    artifact = out / "model.joblib"
    manifest = out / "model.manifest.json"
    assert artifact.exists()
    assert manifest.exists()
    # Manifest is valid JSON with the schema we expect.
    m = json.loads(manifest.read_text())
    assert "feature_columns" in m or "schema" in m  # field name from IsolationForestManifest
    # The trained model exposes its feature columns and modes.
    assert len(trained.feature_columns) > 0
    assert "all" in trained.models  # single mode (no OBD)


def test_train_raises_when_no_trainable_columns(tmp_path: Path) -> None:
    pytest.importorskip("joblib")
    pytest.importorskip("sklearn")
    # A session whose only CAN ID has no binding → no decoded columns →
    # only the object-dtype can:* column, which is non-numeric → nothing
    # trainable.
    session = _write_can_session(tmp_path, "sess1", can_id=0x999)
    bindings = tmp_path / "bindings.yaml"
    _write_bindings(bindings, can_id=0x551)  # bindings for a different ID
    with pytest.raises(ValueError, match="no trainable feature columns"):
        train([session], _config(), tmp_path / "model", bindings_path=bindings)


# ---------------------------------------------------------------------------
# main — CLI flow
# ---------------------------------------------------------------------------


def _one_drive_config(tmp_path: Path) -> str:
    """canary.example.yaml with the per-mode drive floors (A04.4) at 1: these
    CLI tests train on one synthetic session."""
    import yaml

    raw = load_yaml(EXAMPLE_YAML.read_text())
    block = raw["models"]["isolation_forest"]
    block["min_training_drives_per_mode"] = 1
    block["min_calibration_drives_per_mode"] = 1
    path = tmp_path / "one-drive.yaml"
    path.write_text(yaml.safe_dump(raw))
    return str(path)


@pytest.mark.usefixtures("no_quarantine_screen")
def test_main_refuses_a_single_drive_corpus_and_says_why(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A04.4: the shipped config refuses a mode resting on fewer than three
    independent drives, naming the reason."""
    pytest.importorskip("joblib")
    pytest.importorskip("sklearn")
    session = _write_can_session(tmp_path, "sess1", n_frames=650)
    bindings = tmp_path / "bindings.yaml"
    _write_bindings(bindings)
    rc = main(
        [
            str(session),
            "--config",
            "canary.example.yaml",
            "--bindings",
            str(bindings),
            "--out",
            str(tmp_path / "model"),
            "--log-level",
            "ERROR",
        ]
    )
    assert rc == 1
    assert "too_few_training_drives" in capsys.readouterr().err
    assert not (tmp_path / "model" / "model.joblib").exists()


def test_main_errors_when_no_sessions(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(
        [
            "--sessions-root",
            str(tmp_path / "empty"),
            "--config",
            "canary.example.yaml",
            "--out",
            str(tmp_path / "model"),
        ]
    )
    assert rc == 1
    assert "no sessions" in capsys.readouterr().err


@pytest.mark.usefixtures("no_quarantine_screen")
def test_main_trains_and_reports(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("joblib")
    pytest.importorskip("sklearn")
    # n_frames=650 (~163 rows after resample) clears the production
    # min_samples_per_mode floor (Task 2.2, 100 fit rows after the 20 %
    # calibration holdout) — these tests go through `main`'s real
    # canary.example.yaml config, not the lowered `_config()` fixture above.
    session = _write_can_session(tmp_path, "sess1", n_frames=650)
    bindings = tmp_path / "bindings.yaml"
    _write_bindings(bindings)
    rc = main(
        [
            str(session),
            "--config",
            _one_drive_config(tmp_path),
            "--bindings",
            str(bindings),
            "--out",
            str(tmp_path / "model"),
            "--log-level",
            "ERROR",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Trained Isolation Forest saved" in out
    assert "feature columns:" in out
    assert (tmp_path / "model" / "model.joblib").exists()


@pytest.mark.usefixtures("no_quarantine_screen")
def test_main_with_evaluate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("joblib")
    pytest.importorskip("sklearn")
    # n_frames=650 (~163 rows after resample) clears the production
    # min_samples_per_mode floor (Task 2.2, 100 fit rows after the 20 %
    # calibration holdout) — these tests go through `main`'s real
    # canary.example.yaml config, not the lowered `_config()` fixture above.
    session = _write_can_session(tmp_path, "sess1", n_frames=650)
    bindings = tmp_path / "bindings.yaml"
    _write_bindings(bindings)
    rc = main(
        [
            str(session),
            "--config",
            _one_drive_config(tmp_path),
            "--bindings",
            str(bindings),
            "--out",
            str(tmp_path / "model"),
            "--evaluate",
            str(session),
            "--log-level",
            "ERROR",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "EVALUATION" in out
    # Some per-mode metrics line is printed.
    assert "precision=" in out
