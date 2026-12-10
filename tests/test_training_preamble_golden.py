"""R27.8/R27.9: which rows train, and what each training entry hands its fit, pinned.

``scripts/retrain.py`` decided which rows train (``_prepare_inputs``: the shared
frame, quarantine exclusion, the feedback-label policy, the IF's calibration
policy, the disposition summary) and ``src/models/training_entry.py`` held two
long preambles (frame, columns, validation drives, scaler rows, drops, feature
set). Both were moved into library functions. A pure move must not change a
row, a column, a dtype, a float bit or a manifest field, so this test runs the
real chain over a synthetic corpus and compares what reaches each fit with
``tests/fixtures/training_preamble_golden.json``, captured from HEAD before any
code moved (2026-12-09).

What is compared, through entry points the move did not rename
(``retrain.main``, ``training_entry.train_sequence_detector`` /
``train_isolation_forest``, with the fit functions they call stubbed):

* **retrain row selection** (four runs): the sessions each trainer gets, the
  calibration and evaluation holdouts, the training and calibration frames
  (every column, dtype and float bit, by hash), the IF's calibration policy,
  the quarantined cells, the disposition summary and feedback report handed to
  the ledger, the printed report and the exit code. The corpus has a
  ``_capture-`` recording, an ``_archive/`` drive and a directory without
  telemetry beside it (discovery must skip all three), a spiked drive (the
  quarantine screen masks it), a quarantined and a tiny session (the holdout
  picker skips them), per-session mode coverage, and operator labels (the
  feedback policy drops their rows from training *and* from the IF's
  calibration frame only). One run has a feedback window covering every row
  (exit 1), one names a corrupt session (exit 1, preprocessing).
* **the sequence preamble** (two cases: validation drives with an
  unobserved-in-training column, a suppressed channel and a calibration frame;
  one drive, the tail-block fallback, in-sample): the dataset frame, columns,
  window count and first/last window, the calibration dataset, the scaler, the
  validation choice, the scaler-fit sessions and their ends, and the feature
  spec (every field).
* **the IF preamble** (two cases: frames handed in; frames built from session
  paths): the features, columns, spec, calibration frame and pass-throughs
  handed to ``fit_isolation_forest``.
* **a real IF retrain** (``--skip-sequence``): the published manifest (minus
  its clock fields) and the model's scores on the training frame, and the
  ledger row (minus its clock fields).

Regenerate only on purpose, by a change meant to move a row or a number::

    .venv/bin/python -m tests.test_training_preamble_golden --write
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("torch")

from scripts import _cli, retrain  # noqa: E402
from src.config import CanaryConfig  # noqa: E402
from src.features.feature_build import build_feature_frame  # noqa: E402
from src.models import evaluation_corpus, training_entry  # noqa: E402
from src.models.feedback import FeedbackStore  # noqa: E402
from src.paths import REPO_ROOT  # noqa: E402
from tests.builders import write_session  # noqa: E402
from tests.configs import retrain_argv, write_isolated_config  # noqa: E402

pytestmark = pytest.mark.ml_training

GOLDEN = Path(__file__).parent / "fixtures" / "training_preamble_golden.json"

_BASE = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
_ROWS = 240
#: (day offset, seed, spiked) of the eight discoverable drives.
_DRIVES = tuple((day, 100 + day, day == 7) for day in range(8))
_TINY = 7  # the newest drive is "tiny" to the holdout picker
_QUARANTINED = 6  # the holdout picker refuses its classifier disposition
_EXTRA_CHANNEL_DAY = 2  # the only drive that polled INTAKE_TEMP


# ---------------------------------------------------------------------------
# Canonical images
# ---------------------------------------------------------------------------


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:20]


def frame_image(frame: pd.DataFrame) -> dict[str, Any]:
    """Columns, dtypes, row count and a hash over every cell's bits and the index."""
    hashed = pd.util.hash_pandas_object(frame, index=True).to_numpy()
    return {
        "rows": int(len(frame)),
        "columns": [str(c) for c in frame.columns],
        "dtypes": _sha("\n".join(str(t) for t in frame.dtypes).encode()),
        "cells": _sha(np.ascontiguousarray(hashed).tobytes()),
        "per_column": {
            str(c): _sha(
                np.ascontiguousarray(
                    pd.util.hash_pandas_object(frame[c], index=False).to_numpy()
                ).tobytes()
            )
            for c in frame.columns
        },
    }


def _unrooted(text: str, tmp: Path) -> str:
    """A machine path made portable: the test's tree and the checkout named."""
    return text.replace(str(tmp), "<tmp>").replace(str(REPO_ROOT), "<repo>")


def _plain(value: Any, tmp: Path) -> Any:
    """JSON image of a captured argument: frames hashed, paths made relative."""
    if isinstance(value, pd.DataFrame):
        return {"frame": frame_image(value)}
    if isinstance(value, pd.Index):
        return {"index": [str(v) for v in value]}
    if isinstance(value, Path):
        return _unrooted(str(value), tmp)
    if isinstance(value, Mapping):
        return {str(k): _plain(v, tmp) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v, tmp) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return float(value)
    if isinstance(value, str):
        return _unrooted(value, tmp)
    if isinstance(value, (int, bool)) or value is None:
        return value
    if hasattr(value, "to_dict"):
        return {"to_dict": _plain(value.to_dict(), tmp)}
    if isinstance(value, np.ndarray):
        return {"array": _sha(np.ascontiguousarray(value).tobytes()), "shape": list(value.shape)}
    return {"repr": type(value).__name__}


def _report_lines(text: str, tmp: Path) -> list[str]:
    """The printed report, without the JSON log records that share stdout."""
    return [
        line.replace(str(tmp), "<tmp>") for line in text.splitlines() if not line.startswith("{")
    ]


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _json_dict(value: Mapping[str, Any]) -> dict[str, Any]:
    image = _jsonable(value)
    assert isinstance(image, dict)
    return image


# ---------------------------------------------------------------------------
# The synthetic corpus
# ---------------------------------------------------------------------------


def _name(day: int, hour: int = 12) -> str:
    return (_BASE + timedelta(days=day, hours=hour - 12)).strftime("%Y-%m-%dT%H%M%S")


def _reader(values: np.ndarray) -> Callable[[int], float]:
    return lambda k: float(values[k])


def _drive(root: Path, name: str, start: datetime, *, seed: int, spiked: bool, extra: bool) -> Path:
    rng = np.random.default_rng(seed)
    i = np.arange(_ROWS, dtype=np.float64)
    speed = np.clip(40.0 + 30.0 * np.sin(i / 25.0) + rng.normal(0.0, 2.0, _ROWS), 0.0, None)
    rpm = 900.0 + 35.0 * speed + rng.normal(0.0, 40.0, _ROWS)
    if spiked:
        rpm[100:104] = 7200.0
    arrays: dict[str, tuple[np.ndarray, str]] = {
        "RPM": (rpm, "rpm"),
        "SPEED": (speed, "km/h"),
        "COOLANT_TEMP": (85.0 + rng.normal(0.0, 0.8, _ROWS), "C"),
        "THROTTLE_POS": (8.0 + speed / 4.0 + rng.normal(0.0, 1.0, _ROWS), "%"),
        "ENGINE_LOAD": (20.0 + speed / 2.0 + rng.normal(0.0, 2.0, _ROWS), "%"),
    }
    if extra:
        arrays["INTAKE_TEMP"] = (30.0 + rng.normal(0.0, 1.0, _ROWS), "C")
    columns = {channel: (_reader(values), unit) for channel, (values, unit) in arrays.items()}
    return write_session(root, name, columns, n=_ROWS, start=start.timestamp())


def build_corpus(tmp: Path) -> dict[str, Path]:
    """Eight drives a day apart, plus what discovery must leave out."""
    root = tmp / "sessions"
    root.mkdir(parents=True)
    drives: dict[str, Path] = {}
    for day, seed, spiked in _DRIVES:
        name = _name(day)
        drives[name] = _drive(
            root,
            name,
            _BASE + timedelta(days=day),
            seed=seed,
            spiked=spiked,
            extra=day == _EXTRA_CHANNEL_DAY,
        )
    # Discovery skips every one of these: a capture, an archived drive, and a
    # directory without telemetry.
    _drive(
        root,
        "_capture-tuning-" + _name(3, 18),
        _BASE + timedelta(days=3, hours=6),
        seed=9,
        spiked=False,
        extra=False,
    )
    _drive(root / "_archive", _name(4, 18), _BASE + timedelta(days=4, hours=6), seed=8,
           spiked=False, extra=False)  # fmt: skip
    (root / _name(9)).mkdir()
    return drives


def corpus(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Path]:
    """:func:`build_corpus`, with the feature frames built serially (the
    process-pool path's results are the serial path's; this keeps the run
    short and the same in a ``--write`` process)."""
    monkeypatch.setenv("CANARY_FEATURE_WORKERS", "1")
    return build_corpus(tmp)


_MODES = {
    0: {"idle", "city"},
    1: {"city"},
    2: {"highway"},
    3: {"city", "highway"},
    4: {"idle"},
    5: {"highway"},
    6: {"city"},
    7: {"idle", "city", "highway"},
}


def patch_holdout_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The classifier sidecar's coverage and health, and the parquet size, by drive."""
    by_name = {_name(day): day for day, _seed, _spiked in _DRIVES}

    def _bytes(path: Path) -> int:
        return 20_000 if by_name.get(Path(path).name) == _TINY else 5_000_000

    def _modes(path: Path) -> set[str] | None:
        day = by_name.get(Path(path).name)
        return None if day is None else set(_MODES[day])

    def _health(path: Path) -> tuple[str, int] | None:
        day = by_name.get(Path(path).name)
        if day is None:
            return None
        return ("quarantine", 40) if day == _QUARANTINED else ("ready", 40)

    monkeypatch.setattr(evaluation_corpus, "session_parquet_bytes", _bytes)
    monkeypatch.setattr(evaluation_corpus, "session_mode_coverage", _modes)
    monkeypatch.setattr(evaluation_corpus, "session_holdout_health", _health)


def write_feedback(path: Path, labels: list[tuple[str, int, int, str]]) -> Path:
    store = FeedbackStore(path)
    for session, first, last, label in labels:
        day = next(d for d, _s, _p in _DRIVES if _name(d) == session)
        start = _BASE + timedelta(days=day)
        stamp = (start + timedelta(seconds=first)).strftime("%Y-%m-%dT%H:%M:%SZ")
        end = (start + timedelta(seconds=last)).strftime("%Y-%m-%dT%H:%M:%SZ")
        store.record(
            event={
                "timestamp": stamp,
                "window_start_timestamp": stamp,
                "window_end_timestamp": end,
                "source": "isolation_forest",
                "model_version": "if_v1",
                "score": 1.0,
                "session": session,
            },
            label=label,  # type: ignore[arg-type]
        )
    return path


def config_path(tmp: Path) -> Path:
    return write_isolated_config(tmp, "example", name="canary.golden.yaml")


def scoped(tmp: Path) -> CanaryConfig:
    return _cli.scoped_config(CanaryConfig.from_yaml(config_path(tmp)), None)


# ---------------------------------------------------------------------------
# retrain.main row selection
# ---------------------------------------------------------------------------


@contextmanager
def _captured_trainers(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Iterator[dict[str, Any]]:
    seen: dict[str, Any] = {"trainers": {}, "ledger": []}

    def _record(kind: str) -> Callable[..., None]:
        def _train(*args: Any, **kwargs: Any) -> None:
            positional = list(args)
            if kind == "sequence":
                kwargs["backend"] = positional.pop(0).model_type
            sessions, _config, out_dir = positional
            seen["trainers"][kind] = _plain(
                {"sessions": [Path(s).name for s in sessions], "out_dir": out_dir, **kwargs},
                tmp,
            )

        return _train

    def _ledger(_ledger: Any, out_dir: Path, status: str, *_a: Any, **kwargs: Any) -> None:
        seen["ledger"].append(
            _plain(
                {
                    "out_dir": out_dir,
                    "status": status,
                    "dispositions": kwargs.get("dispositions"),
                    "feedback_report": kwargs.get("feedback_report"),
                },
                tmp,
            )
        )

    monkeypatch.setattr(training_entry, "train_isolation_forest", _record("isolation_forest"))
    monkeypatch.setattr(training_entry, "train_sequence_detector", _record("sequence"))
    monkeypatch.setattr(retrain, "_ingest_ledger", _ledger)
    monkeypatch.setattr(retrain, "run_evaluate_detectors", lambda _argv: 1)
    yield seen


def _run_retrain(monkeypatch: pytest.MonkeyPatch, tmp: Path, *extra: str, feedback: Path | None
                 ) -> dict[str, Any]:  # fmt: skip
    with _captured_trainers(monkeypatch, tmp) as seen:
        out = io.StringIO()
        with redirect_stdout(out):
            code = retrain.main(
                retrain_argv(
                    tmp,
                    "--config",
                    str(config_path(tmp)),
                    "--sessions-root",
                    str(tmp / "sessions"),
                    "--skip-benchmark",
                    "--device",
                    "cpu",
                    *extra,
                    feedback=feedback,
                )
            )
    return _json_dict(
        {
            "exit_code": code,
            "report": _report_lines(out.getvalue(), tmp),
            **seen,
        }
    )


RETRAIN_CASES: dict[str, Callable[[pytest.MonkeyPatch, Path], dict[str, Any]]] = {}


def _retrain_case(fn: Callable[[pytest.MonkeyPatch, Path], dict[str, Any]]) -> Any:
    RETRAIN_CASES[fn.__name__.removeprefix("_case_")] = fn
    return fn


@_retrain_case
def _case_screened_both(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    """Discovery, both holdouts, quarantine, feedback on training and calibration."""
    corpus(monkeypatch, tmp)
    patch_holdout_readers(monkeypatch)
    feedback = write_feedback(
        tmp / "feedback.jsonl",
        [
            (_name(1), 40, 70, "true_positive"),
            (_name(5), 10, 30, "ignored"),
            (_name(4), 200, 210, "false_positive"),
            (_name(3), 0, 15, "true_positive"),
            (_name(6), 50, 80, "true_positive"),
        ],
    )
    return _run_retrain(monkeypatch, tmp, "--all", feedback=feedback)


@_retrain_case
def _case_if_only_unscreened(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    """No shared frame: the IF builds its own (``feature_kwargs`` is the cache)."""
    corpus(monkeypatch, tmp)
    patch_holdout_readers(monkeypatch)
    return _run_retrain(
        monkeypatch,
        tmp,
        "--all",
        "--skip-sequence",
        "--skip-quarantine-exclusion",
        "--skip-disposition-summary",
        feedback=None,
    )


@_retrain_case
def _case_named_holdouts(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    """Explicit sessions and holdouts, sequence only, quarantine on."""
    drives = corpus(monkeypatch, tmp)
    patch_holdout_readers(monkeypatch)
    names = sorted(drives)
    return _run_retrain(
        monkeypatch,
        tmp,
        *[str(drives[n]) for n in names[:6]],
        "--skip-if",
        "--calibration-sessions",
        str(drives[names[0]]),
        str(drives[names[2]]),
        "--evaluation-sessions",
        str(drives[names[5]]),
        feedback=None,
    )


@_retrain_case
def _case_feedback_excludes_every_row(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    drives = corpus(monkeypatch, tmp)
    patch_holdout_readers(monkeypatch)
    only = _name(1)
    feedback = write_feedback(tmp / "feedback.jsonl", [(only, -600, _ROWS + 600, "true_positive")])
    return _run_retrain(
        monkeypatch, tmp, str(drives[only]), "--no-calibration-holdout", feedback=feedback
    )


@_retrain_case
def _case_preprocessing_fails(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    corpus(monkeypatch, tmp)
    patch_holdout_readers(monkeypatch)
    broken = tmp / "sessions" / _name(12)
    broken.mkdir()
    (broken / "telemetry-0000.parquet").write_bytes(b"not a parquet file")
    return _run_retrain(
        monkeypatch, tmp, str(broken), "--no-calibration-holdout", "--skip-if", feedback=None
    )


# ---------------------------------------------------------------------------
# training_entry preambles
# ---------------------------------------------------------------------------


class _StopError(Exception):
    pass


def _spec_image(spec: Mapping[str, Any], tmp: Path) -> Any:
    return _jsonable(_plain(dict(spec), tmp))


def _dataset_image(dataset: Any) -> dict[str, Any]:
    image: dict[str, Any] = {
        "frame": frame_image(dataset.frame),
        "feature_columns": list(dataset.feature_columns),
        "windows": len(dataset),
        "sequence_length": int(dataset.sequence_length),
        "stride": int(dataset.stride),
        "observation_mask": str(dataset.observation_mask),
    }
    for label, index in (("first", 0), ("last", len(dataset) - 1)):
        item = dataset[index]
        parts = item if isinstance(item, (tuple, list)) else (item,)
        image[label] = [
            _sha(np.ascontiguousarray(np.asarray(part)).tobytes())
            if not hasattr(part, "numpy")
            else _sha(np.ascontiguousarray(part.numpy()).tobytes())
            for part in parts
        ]
    return image


def _capture_sequence(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def _fake(backend: Any, dataset: Any, config_block: Any, **kwargs: Any) -> Any:
        calibration = kwargs.pop("calibration_dataset")
        seen.update(
            backend=backend.model_type,
            config_block=type(config_block).__name__,
            dataset=_dataset_image(dataset),
            calibration_dataset=None if calibration is None else _dataset_image(calibration),
            feature_spec=_spec_image(kwargs.pop("feature_spec"), tmp),
            scaler=_jsonable(kwargs.pop("scaler").to_dict()),
            validation_choice=_jsonable(_plain(vars(kwargs.pop("validation_choice")), tmp)),
            trained_at_given=kwargs.pop("trained_at") is not None,
            rest=_jsonable(_plain(kwargs, tmp)),
        )
        raise _StopError

    monkeypatch.setattr(training_entry, "train_sequence_autoencoder", _fake)
    return seen


def _capture_if(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def _fake(features: pd.DataFrame, if_config: Any, **kwargs: Any) -> Any:
        seen.update(
            features=frame_image(features),
            config_block=type(if_config).__name__,
            feature_spec=_spec_image(kwargs.pop("feature_spec"), tmp),
            fitted_at_given=kwargs.pop("fitted_at") is not None,
            rest=_jsonable(_plain(kwargs, tmp)),
        )
        raise _StopError

    monkeypatch.setattr(training_entry, "fit_isolation_forest", _fake)
    return seen


def _frames(tmp: Path, config: CanaryConfig, names: list[str]) -> pd.DataFrame:
    return build_feature_frame(
        [tmp / "sessions" / n for n in names],
        config,
        bindings_path=retrain.parse_args([]).bindings,
        cache_dir=None,
    )


ENTRY_CASES: dict[str, Callable[[pytest.MonkeyPatch, Path], dict[str, Any]]] = {}


def _entry_case(fn: Callable[[pytest.MonkeyPatch, Path], dict[str, Any]]) -> Any:
    ENTRY_CASES[fn.__name__.removeprefix("_case_")] = fn
    return fn


@_entry_case
def _case_sequence_validation_drives(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    corpus(monkeypatch, tmp)
    config = scoped(tmp)
    block = config.models.lstm_autoencoder.model_copy(
        update={"suppress_channels": ["obd:THROTTLE_POS"], "sequence_length": 20}
    )
    config = config.model_copy(
        update={"models": config.models.model_copy(update={"lstm_autoencoder": block})}
    )
    names = [_name(d) for d in range(7)]
    features = _frames(tmp, config, names[:6])
    calibration = _frames(tmp, config, names[6:])
    seen = _capture_sequence(monkeypatch, tmp)
    with pytest.raises(_StopError):
        training_entry.train_sequence_detector(
            training_entry.SEQUENCE_BACKBONES["lstm"],
            [tmp / "sessions" / n for n in names[:6]],
            config,
            tmp / "out",
            feature_frame=features,
            calibration_frame=calibration,
            calibration_sessions=[tmp / "sessions" / names[6]],
            evaluation_sessions=[tmp / "sessions" / _name(7)],
            calibration_override="golden",
            model_version="golden-v1",
        )
    return _json_dict(seen)


@_entry_case
def _case_sequence_tail_fallback(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    corpus(monkeypatch, tmp)
    config = scoped(tmp)
    attr = training_entry.SEQUENCE_BACKBONES["tcn"].config_attr
    block = getattr(config.models, attr).model_copy(update={"sequence_length": 16})
    config = config.model_copy(update={"models": config.models.model_copy(update={attr: block})})
    seen = _capture_sequence(monkeypatch, tmp)
    with pytest.raises(_StopError):
        training_entry.train_sequence_detector(
            training_entry.SEQUENCE_BACKBONES["tcn"],
            [tmp / "sessions" / _name(3)],
            config,
            tmp / "out",
            stride=3,
        )
    return _json_dict(seen)


@_entry_case
def _case_if_frames_given(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    corpus(monkeypatch, tmp)
    config = scoped(tmp)
    names = [_name(d) for d in range(6)]
    features = _frames(tmp, config, names[:4])
    calibration = _frames(tmp, config, names[4:])
    seen = _capture_if(monkeypatch, tmp)
    with pytest.raises(_StopError):
        training_entry.train_isolation_forest(
            [tmp / "sessions" / n for n in names[:4]],
            config,
            tmp / "out",
            feature_frame=features,
            calibration_frame=calibration,
            calibration_sessions=[tmp / "sessions" / n for n in names[4:]],
            evaluation_sessions=[tmp / "sessions" / _name(7)],
            quarantined_cells={"obd:RPM": pd.Index([3, 4])},
            calibration_policy={"golden": True},
            calibration_override="golden",
        )
    return _json_dict(seen)


@_entry_case
def _case_if_frames_built(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    corpus(monkeypatch, tmp)
    config = scoped(tmp)
    seen = _capture_if(monkeypatch, tmp)
    with pytest.raises(_StopError):
        training_entry.train_isolation_forest(
            [tmp / "sessions" / _name(d) for d in (0, 1, 2)],
            config,
            tmp / "out",
            bindings_path=retrain.parse_args([]).bindings,
            calibration_sessions=[tmp / "sessions" / _name(5)],
            feature_cache_dir=tmp / "cache",
        )
    return _json_dict(seen)


# ---------------------------------------------------------------------------
# A real IF retrain: the staged artifact and the ledger row
# ---------------------------------------------------------------------------

#: Manifest and ledger fields that carry the wall clock or the machine.
_CLOCK_KEYS = frozenset(
    {
        "created_at",
        "trained_at",
        "fitted_at",
        "recorded_at",
        "model_version",
        "run_id",
        "artifact_path",
        "manifest_path",
        "run_started_at",
        "run_finished_at",
        # The joblib payload embeds the manifest, clock fields and all; the
        # model itself is pinned by its scores.
        "artifact_sha256",
    }
)


def _unclocked(value: Any, tmp: Path) -> Any:
    if isinstance(value, dict):
        return {k: _unclocked(v, tmp) for k, v in value.items() if k not in _CLOCK_KEYS}
    if isinstance(value, list):
        return [_unclocked(v, tmp) for v in value]
    if isinstance(value, str):
        return _unrooted(value, tmp)
    return value


def real_if_retrain(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    import joblib

    drives = corpus(monkeypatch, tmp)
    patch_holdout_readers(monkeypatch)
    monkeypatch.setattr(retrain, "run_evaluate_detectors", lambda _argv: 1)
    out = io.StringIO()
    names = sorted(drives)[:6]
    with redirect_stdout(out):
        code = retrain.main(
            retrain_argv(
                tmp,
                "--config",
                str(config_path(tmp)),
                *[str(drives[n]) for n in names],
                "--skip-sequence",
                "--skip-benchmark",
                "--no-calibration-holdout",
                "--accept-thin-calibration",
                "golden corpus",
                "--device",
                "cpu",
            )
        )
    found = sorted((tmp / "_retrain").rglob("model.manifest.json"))
    artifacts: dict[str, Any] = {}
    config = scoped(tmp)
    frame = _frames(tmp, config, names)
    for manifest_path in found:
        manifest = json.loads(manifest_path.read_text())
        rel = str(manifest_path.parent.relative_to(tmp))
        entry: dict[str, Any] = {"manifest": _unclocked(manifest, tmp)}
        model = manifest_path.parent / "model.joblib"
        if model.exists():
            loaded = joblib.load(model)
            columns = manifest["schema"]["feature_columns"]
            scored = {}
            for mode, estimator in sorted(loaded["models"].items()):
                matrix = frame.reindex(columns=columns).dropna()
                scored[str(mode)] = _sha(
                    np.ascontiguousarray(
                        estimator.score_samples(matrix.to_numpy(dtype=np.float64))
                    ).tobytes()
                )
            entry["scores"] = scored
            entry["scaler"] = _jsonable(loaded["scaler"])
        artifacts[rel] = entry
    ledger_path = tmp / "_retrain" / "training_runs.jsonl"
    rows = (
        [json.loads(line) for line in ledger_path.read_text().splitlines() if line.strip()]
        if ledger_path.exists()
        else []
    )
    return _json_dict(
        {
            "exit_code": code,
            "report": _report_lines(out.getvalue(), tmp),
            "artifacts": artifacts,
            "ledger": [_unclocked(row, tmp) for row in rows],
        }
    )


# ---------------------------------------------------------------------------
# The comparison
# ---------------------------------------------------------------------------


def _golden() -> dict[str, Any]:
    if not GOLDEN.exists():
        pytest.fail(f"{GOLDEN} missing; generate it from a known-good tree with --write")
    data = json.loads(GOLDEN.read_text())
    assert isinstance(data, dict)
    return data


@pytest.mark.parametrize("case", sorted(RETRAIN_CASES))
def test_retrain_row_selection_matches_the_golden(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert RETRAIN_CASES[case](monkeypatch, tmp_path) == _golden()["retrain"][case]


@pytest.mark.parametrize("case", sorted(ENTRY_CASES))
def test_training_entry_preamble_matches_the_golden(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ENTRY_CASES[case](monkeypatch, tmp_path) == _golden()["entry"][case]


def test_a_real_if_retrain_stages_the_golden_artifact_and_ledger_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert real_if_retrain(monkeypatch, tmp_path) == _golden()["real_if_retrain"]


def _write() -> None:  # pragma: no cover - regeneration only
    import tempfile

    out: dict[str, Any] = {"retrain": {}, "entry": {}}
    for group, cases in (("retrain", RETRAIN_CASES), ("entry", ENTRY_CASES)):
        for case, fn in sorted(cases.items()):
            with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
                out[group][case] = fn(mp, Path(tmp))
    with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
        out["real_if_retrain"] = real_if_retrain(mp, Path(tmp))
    GOLDEN.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
    print(f"wrote {GOLDEN}")


if __name__ == "__main__":  # pragma: no cover
    if "--write" in sys.argv:
        _write()
