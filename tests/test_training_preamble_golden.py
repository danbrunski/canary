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
* **holdouts and the post-retrain gates** (R27.9, second half; 19 runs through
  ``retrain.main`` with placeholder artifacts and a fake A02 harness): the
  holdout refusals and exit codes, the harness argv, every report and verdict
  written, the published or set-aside artifacts and their sidecars, stderr and
  the log records of the modules the code lives in.
* **train_anomaly_model.py and sequence_bakeoff.py** (``SCRIPT_CASES``,
  ``tests/fixtures/training_scripts_inputs_golden.json``): what they train on
  since they go through ``prepare_training_inputs`` (R27.9, operator decision
  2026-12-09). This one pins a deliberate change, not a move.

Regenerate only on purpose, by a change meant to move a row or a number::

    .venv/bin/python -m tests.test_training_preamble_golden --write --write-scripts
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("torch")

from scripts import _cli, retrain, sequence_bakeoff, train_anomaly_model  # noqa: E402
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
# Holdouts and the post-retrain gates (R27.9, second half)
# ---------------------------------------------------------------------------

#: Loggers whose records the gate cases pin (level and message, never the
#: logger's name): the script's and the library modules the holdout and gate
#: code lives in.
_GATE_LOGGERS = frozenset(
    {
        "scripts.retrain",
        "src.models.evaluation_corpus",
        "src.models.benchmark_gate",
        "src.models.alert_budget",
        "src.models.gate_harness",
        "src.models.publish",
    }
)
#: Wall-clock stamps in report, verdict and set-aside names.
_STAMP = re.compile(r"\d{8}T\d{6}Z|\d{8}-\d{6}")
#: Every directory under ``_retrain`` that is a cache, not an output.
_GATE_CACHES = frozenset({"feature_frames", "derived_sessions", "evaluation_frames", "analyses"})


def _stamped(value: Any, tmp: Path) -> Any:
    """:func:`_unclocked`, with the wall clock's stamps and verdict time removed."""
    if isinstance(value, dict):
        return {
            _STAMP.sub("<stamp>", str(k)): _stamped(v, tmp)
            for k, v in value.items()
            if k not in _CLOCK_KEYS and k != "evaluated_at"
        }
    if isinstance(value, list):
        return [_stamped(v, tmp) for v in value]
    if isinstance(value, str):
        return _STAMP.sub("<stamp>", _unrooted(value, tmp))
    return value


def _log_records(text: str, tmp: Path) -> list[list[str]]:
    records: list[list[str]] = []
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        record = json.loads(line)
        if record.get("logger") in _GATE_LOGGERS:
            records.append(
                [record["level"], _STAMP.sub("<stamp>", _unrooted(record["message"], tmp))]
            )
    return records


def _json_or_text(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return {"unreadable": path.read_text()}


def _artifact_bytes(kind: str) -> bytes:
    return f"golden-{kind}".encode()


@contextmanager
def _gate_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp: Path,
    *,
    benchmark: dict[str, Any] | None = None,
    budget: dict[str, Any] | None = None,
    harness_exit: int = 0,
    level: str = "set",
) -> Iterator[dict[str, Any]]:
    """Trainers that write placeholder artifacts, a fake A02 harness, and a
    sequence alert level that is set (``level="set"``) or refused."""
    from scripts import evaluate_detectors
    from src.artifact_hash import sha256_file_or_none
    from src.models.budget_level import BudgetHoldoutTooSmallError

    seen: dict[str, Any] = {"trainers": {}, "ledger": [], "harness": []}

    def _record(kind: str, artifact: str) -> Callable[..., None]:
        def _train(*args: Any, **kwargs: Any) -> None:
            positional = list(args)
            if kind == "sequence":
                positional.pop(0)
            sessions, _config, out_dir = positional
            seen["trainers"][kind] = _plain(
                {
                    "sessions": [Path(s).name for s in sessions],
                    "out_dir": out_dir,
                    "calibration_sessions": [
                        Path(s).name for s in kwargs.get("calibration_sessions") or ()
                    ],
                    "evaluation_sessions": [
                        Path(s).name for s in kwargs.get("evaluation_sessions") or ()
                    ],
                },
                tmp,
            )
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            (Path(out_dir) / artifact).write_bytes(_artifact_bytes(kind))
            (Path(out_dir) / "model.manifest.json").write_text("{}")

        return _train

    def _ledger(_ledger: Any, out_dir: Path, status: str, *_a: Any, **kwargs: Any) -> None:
        seen["ledger"].append(
            _plain(
                {
                    "out_dir": _STAMP.sub("<stamp>", str(out_dir)),
                    "status": status,
                    "benchmark": _STAMP.sub(
                        "<stamp>", str(kwargs.get("detector_benchmark_report_path"))
                    ),
                },
                tmp,
            )
        )

    def _harness(argv: Sequence[str]) -> int:
        argv = list(argv)
        seen["harness"].append([_STAMP.sub("<stamp>", _unrooted(a, tmp)) for a in argv])
        if harness_exit:
            return harness_exit
        parsed = evaluate_detectors.parse_args(argv)  # the gates' argv is valid harness input
        injections = "--injections-per-drive" not in argv
        report = json.loads(json.dumps((benchmark if injections else budget) or {}))
        artifacts = {"isolation_forest": {"sha256": sha256_file_or_none(parsed.if_model)}}
        if parsed.sequence_model is not None:
            artifacts["sequence"] = {"sha256": sha256_file_or_none(parsed.sequence_model)}
        report.setdefault("artifacts", artifacts)
        Path(parsed.out).write_text(json.dumps(report))
        return 0

    def _set_level(artifact: Path, *_a: Any, **_k: Any) -> Any:
        if level != "set":
            raise BudgetHoldoutTooSmallError("golden: too little engine time to set a level")
        manifest = Path(artifact).with_suffix(".manifest.json")
        record = {"level": 1.5, "budget_per_engine_hour": 1.0, "sessions": ["golden"]}
        manifest.write_text(json.dumps({"thresholds": {"alert_budget": record}}))
        return type(
            "_Level",
            (),
            {"level": 1.5, "achieved_per_engine_hour": 0.5, "engine_hours": 2.0, "sessions": ()},
        )()

    monkeypatch.setattr(
        training_entry, "train_isolation_forest", _record("isolation_forest", "model.joblib")
    )
    monkeypatch.setattr(training_entry, "train_sequence_detector", _record("sequence", "model.pt"))
    monkeypatch.setattr(retrain, "_ingest_ledger", _ledger)
    monkeypatch.setattr(retrain, "run_evaluate_detectors", _harness)
    monkeypatch.setattr(retrain, "build_feature_frame", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(retrain, "set_artifact_budget_level", _set_level)
    yield seen


def _gate_image(
    monkeypatch: pytest.MonkeyPatch,
    tmp: Path,
    *extra: str,
    config: Path | None = None,
    **gate: Any,
) -> dict[str, Any]:
    with _gate_run(monkeypatch, tmp, **gate) as seen:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = retrain.main(
                retrain_argv(
                    tmp,
                    "--config",
                    str(config or config_path(tmp)),
                    "--sessions-root",
                    str(tmp / "sessions"),
                    "--skip-quarantine-exclusion",
                    "--skip-disposition-summary",
                    "--device",
                    "cpu",
                    *extra,
                )
            )
    retrained = tmp / "_retrain"
    analyses = retrained / "analyses"
    outputs = sorted(
        p
        for p in retrained.rglob("*")
        if p.is_file() and p.relative_to(retrained).parts[0] not in _GATE_CACHES
    )
    sidecars = {
        _STAMP.sub("<stamp>", str(p.relative_to(retrained))): json.loads(p.read_text())
        for p in outputs
        if p.name.endswith(".alert-budget.json")
    }
    return _json_dict(
        {
            "exit_code": code,
            "report": [_STAMP.sub("<stamp>", line) for line in _report_lines(out.getvalue(), tmp)],
            "stderr": [
                _STAMP.sub("<stamp>", _unrooted(line, tmp)) for line in err.getvalue().splitlines()
            ],
            "logs": _log_records(out.getvalue(), tmp),
            "trainers": seen["trainers"],
            "ledger": seen["ledger"],
            "harness": seen["harness"],
            "analyses": _stamped(
                {
                    p.name: _json_or_text(p)
                    for p in sorted(analyses.glob("*.json"))
                    if analyses.is_dir()
                },
                tmp,
            ),
            "outputs": [_STAMP.sub("<stamp>", str(p.relative_to(retrained))) for p in outputs],
            "sidecars": _stamped(sidecars, tmp),
        }
    )


def _alert_config(tmp: Path, sequence: str = "evidence") -> Path:
    return write_isolated_config(
        tmp,
        "example",
        name="canary.golden-alert.yaml",
        models={"roles": {"isolation_forest": "alert", "sequence": sequence}},
    )


def _quiet_budget() -> dict[str, Any]:
    return {
        "detectors": ["isolation_forest"],
        "roles": {"isolation_forest": "alert"},
        "drives": [
            {
                "drive": f"d{i}",
                "cross_era": False,
                "engine_hours": 1.0,
                "detectors": {
                    "isolation_forest": {
                        "false_alarm_episodes": 0,
                        "rows": 100,
                        "withheld_rows": 0,
                    }
                },
            }
            for i in range(5)
        ],
        "false_alarms": {"isolation_forest": {"false_alarms_per_engine_hour": {"high": 0.0}}},
    }


def _flooding_budget() -> dict[str, Any]:
    report = _quiet_budget()
    report["drives"] = report["drives"][:1]
    report["drives"][0]["detectors"]["isolation_forest"]["false_alarm_episodes"] = 12
    report["false_alarms"]["isolation_forest"]["false_alarms_per_engine_hour"]["high"] = None
    return report


def _benchmark(recall: dict[str, float | None]) -> dict[str, Any]:
    from tests.builders import evaluation_report

    return evaluation_report(recall, {"isolation_forest": 0.0, "lstm_autoencoder": 0.0})


GATE_CASES: dict[str, Callable[[pytest.MonkeyPatch, Path], dict[str, Any]]] = {}


def _gate_case(fn: Callable[[pytest.MonkeyPatch, Path], dict[str, Any]]) -> Any:
    GATE_CASES[fn.__name__.removeprefix("_gate_")] = fn
    return fn


def _gate_corpus(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Path]:
    drives = corpus(monkeypatch, tmp)
    patch_holdout_readers(monkeypatch)
    return drives


@_gate_case
def _gate_holdout_same_session_both_sides(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    drives = _gate_corpus(monkeypatch, tmp)
    one = str(drives[_name(1)])
    return _gate_image(
        monkeypatch, tmp, "--all", "--calibration-sessions", one, "--evaluation-sessions", one
    )


@_gate_case
def _gate_holdout_drive_split_across_sides(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    """A session five minutes after drive 1 ends is the same physical drive."""
    drives = _gate_corpus(monkeypatch, tmp)
    follow_on = _follow_on(tmp, 1)
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--calibration-sessions",
        str(drives[_name(1)]),
        "--evaluation-sessions",
        str(follow_on),
    )


def _follow_on(tmp: Path, day: int) -> Path:
    """A session five minutes after drive ``day`` ends: the same physical drive."""
    start = _BASE + timedelta(days=day, seconds=_ROWS + 60)
    name = start.strftime("%Y-%m-%dT%H%M%S")
    return _drive(tmp / "sessions", name, start, seed=77, spiked=False, extra=False)


@_gate_case
def _gate_holdout_takes_the_rest_of_its_drive(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    drives = _gate_corpus(monkeypatch, tmp)
    _follow_on(tmp, 1)
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--calibration-sessions",
        str(drives[_name(1)]),
        "--skip-sequence",
        "--skip-benchmark",
    )


@_gate_case
def _gate_holdout_since_window_too_small(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(monkeypatch, tmp, "--since", _name(6)[:10])


@_gate_case
def _gate_holdout_in_sample_fallback(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    drives = _gate_corpus(monkeypatch, tmp)
    return _gate_image(
        monkeypatch,
        tmp,
        str(drives[_name(1)]),
        str(drives[_name(2)]),
        "--skip-sequence",
        "--skip-benchmark",
    )


@_gate_case
def _gate_holdout_calibration_named_evaluation_picked(
    monkeypatch: pytest.MonkeyPatch, tmp: Path
) -> Any:
    drives = _gate_corpus(monkeypatch, tmp)
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--calibration-sessions",
        str(drives[_name(3)]),
        "--skip-sequence",
        "--skip-benchmark",
    )


@_gate_case
def _gate_benchmark_first_run_with_sequence(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    """Both trainers, auto holdouts, no prior report: nothing to regress against."""
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(monkeypatch, tmp, "--all", benchmark=_benchmark({"isolation_forest": 0.5}))


@_gate_case
def _gate_benchmark_sequence_set_aside(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    """No alert level: the sequence artifact is refused and not scored."""
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(
        monkeypatch, tmp, "--all", benchmark=_benchmark({"isolation_forest": 0.5}), level="refused"
    )


@_gate_case
def _gate_benchmark_regression_against_priors(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    """A grid-era report and a newer one of other drives are passed over; the
    newest comparable one graded a cell this run did not: exit 1."""
    _gate_corpus(monkeypatch, tmp)
    analyses = tmp / "_retrain" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "benchmark-20260101-000000.json").write_text(
        json.dumps({"generated_at": "20260101-000000", "table": [], "cells": []})
    )
    prior = _benchmark({"isolation_forest": 1.0})
    (analyses / "benchmark-20260102-000000.json").write_text(json.dumps(prior))
    (analyses / "benchmark-20990101-000000.json").write_text(json.dumps({**prior, "drives": []}))
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--skip-sequence",
        benchmark=_benchmark({"isolation_forest": None}),
    )


@_gate_case
def _gate_benchmark_only_incomparable_priors(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    _gate_corpus(monkeypatch, tmp)
    analyses = tmp / "_retrain" / "analyses"
    analyses.mkdir(parents=True)
    (analyses / "benchmark-20260101-000000.json").write_text(
        json.dumps({"generated_at": "20260101-000000", "table": [], "cells": []})
    )
    (analyses / "benchmark-20260102-000000.json").write_text("not json")
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--skip-sequence",
        benchmark=_benchmark({"isolation_forest": 0.5}),
    )


@_gate_case
def _gate_benchmark_explicit_baseline(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    """``--benchmark-baseline`` wins over discovery, at a looser tolerance."""
    _gate_corpus(monkeypatch, tmp)
    baseline = tmp / "baseline.json"
    baseline.write_text(json.dumps(_benchmark({"isolation_forest": 0.6})))
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--skip-sequence",
        "--benchmark-baseline",
        str(baseline),
        "--benchmark-tolerance",
        "0.5",
        benchmark=_benchmark({"isolation_forest": 0.5}),
    )


@_gate_case
def _gate_benchmark_no_evaluation_holdout(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--skip-sequence",
        "--no-calibration-holdout",
        benchmark=_benchmark({"isolation_forest": 0.5}),
    )


@_gate_case
def _gate_benchmark_harness_fails(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(monkeypatch, tmp, "--all", "--skip-sequence", harness_exit=3)


@_gate_case
def _gate_budget_within(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--skip-sequence",
        "--skip-benchmark",
        config=_alert_config(tmp),
        budget=_quiet_budget(),
    )


@_gate_case
def _gate_budget_refused(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--skip-sequence",
        config=_alert_config(tmp),
        benchmark=_benchmark({"isolation_forest": 0.5}),
        budget=_flooding_budget(),
    )


@_gate_case
def _gate_budget_override(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--skip-sequence",
        "--skip-benchmark",
        "--accept-alert-budget",
        "golden bench drive",
        config=_alert_config(tmp),
        budget=_flooding_budget(),
    )


@_gate_case
def _gate_budget_harness_fails(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--skip-sequence",
        "--skip-benchmark",
        config=_alert_config(tmp),
        harness_exit=2,
    )


@_gate_case
def _gate_budget_no_evaluation_holdout(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        "--skip-sequence",
        "--no-calibration-holdout",
        config=_alert_config(tmp),
        budget=_quiet_budget(),
    )


@_gate_case
def _gate_budget_both_alert_role(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Any:
    """Both alert role, an LSTM: the harness scores the staged sequence binary
    too, and the verdict records its alert level (A02.3)."""
    _gate_corpus(monkeypatch, tmp)
    return _gate_image(
        monkeypatch,
        tmp,
        "--all",
        config=_alert_config(tmp, sequence="alert"),
        benchmark=_benchmark({"isolation_forest": 0.5}),
        budget=_quiet_budget(),
    )


# ---------------------------------------------------------------------------
# train_anomaly_model.py and sequence_bakeoff.py: screened since R27.9
# ---------------------------------------------------------------------------
#
# R27.9: what ``train_anomaly_model.py`` and ``sequence_bakeoff.py`` train on, pinned.
#
# Both CLIs used to call their trainer on an unscreened frame: no quarantine
# exclusion, no feedback-label screening, and (the IF) no ``calibration_policy``
# in the manifest. Operator decision 2026-12-09 (R27.9): they train through
# ``src.models.training_inputs.prepare_training_inputs``, as ``retrain.py``
# does. That is a deliberate change of what they train on, so the change was
# measured (the before/after numbers are in R27.9's checklist entry) and the new
# behaviour is pinned here against
# ``tests/fixtures/training_scripts_inputs_golden.json``.
#
# The corpus is this module's: eight drives
# (one spiked, so the quarantine screen has cells to mask; one quarantined and
# one tiny, which the holdout picker skips), a ``_capture-`` recording, an
# ``_archive/`` drive and a telemetry-less directory discovery must skip, and
# operator feedback labels on five drives.
#
# * **train_anomaly_model** (discovery, in-sample calibration): what reaches
#   ``fit_isolation_forest`` (the training frame by cell hash, the calibration
#   frame, quarantined cells, calibration policy), the published manifest
#   (clock fields removed) and the model's per-mode scores on the unscreened
#   frame of the same drives.
# * **sequence_bakeoff** (each backbone; explicit evaluation drive, auto-carved
#   calibration): what reaches the sequence fit (window dataset, calibration
#   dataset, scaler, feature spec). The fit itself is stopped there: torch
#   training is not the question.
#
# Regenerate on purpose with ``--write-scripts``.


SCRIPTS_GOLDEN = Path(__file__).parent / "fixtures" / "training_scripts_inputs_golden.json"


def _isolated_state(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> None:
    """The operator's feedback labels and the ledger beside them, in ``tmp``."""
    feedback = write_feedback(
        tmp / "control" / "anomaly_feedback.jsonl",
        [
            (_name(1), 40, 70, "true_positive"),
            (_name(5), 10, 30, "ignored"),
            (_name(4), 200, 210, "false_positive"),
            (_name(3), 0, 15, "true_positive"),
            (_name(6), 50, 80, "true_positive"),
        ],
    )
    for script in (train_anomaly_model, sequence_bakeoff):
        monkeypatch.setattr(script, "FEEDBACK_PATH", feedback, raising=False)
        monkeypatch.setattr(
            script, "LEDGER_PATH", tmp / "control" / "training_runs.jsonl", raising=False
        )


def _if_config(tmp: Path) -> Path:
    """The per-mode drive floors (A04.4) at 1: in-sample calibration on the
    synthetic corpus would otherwise refuse a mode, and nothing would fit."""
    return write_isolated_config(
        tmp,
        "example",
        name="canary.golden-if.yaml",
        models={
            "isolation_forest": {
                "min_training_drives_per_mode": 1,
                "min_calibration_drives_per_mode": 1,
            }
        },
    )


def _lines(text: str, tmp: Path) -> list[str]:
    return [_unrooted(line, tmp) for line in text.splitlines() if not line.startswith("{")]


def train_anomaly_model_image(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> dict[str, Any]:
    import joblib

    corpus(monkeypatch, tmp)
    patch_holdout_readers(monkeypatch)
    _isolated_state(monkeypatch, tmp)
    seen: dict[str, Any] = {}
    from src.models.isolation_forest import fit_isolation_forest as real_fit

    def _fit(features: Any, if_config: Any, **kwargs: Any) -> Any:
        seen.update(
            features=frame_image(features),
            calibration=_jsonable_kwargs(kwargs, tmp),
        )
        return real_fit(features, if_config, **kwargs)

    monkeypatch.setattr(training_entry, "fit_isolation_forest", _fit)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = train_anomaly_model.main(
            [
                "--sessions-root",
                str(tmp / "sessions"),
                "--config",
                str(_if_config(tmp)),
                "--out",
                str(tmp / "if"),
                "--log-level",
                "ERROR",
            ]
        )
    image: dict[str, Any] = {
        "exit_code": code,
        "stdout": _lines(out.getvalue(), tmp),
        "stderr": _lines(err.getvalue(), tmp),
        "fit": seen,
    }
    artifact = tmp / "if" / "model.joblib"
    if artifact.exists():
        manifest = json.loads((tmp / "if" / "model.manifest.json").read_text())
        loaded = joblib.load(artifact)
        names = [_name(day) for day, _seed, _spiked in _DRIVES]
        frame = _frames(tmp, scoped(tmp), names)
        columns = manifest["schema"]["feature_columns"]
        matrix = frame.reindex(columns=columns).dropna()
        image["manifest"] = _unclocked(manifest, tmp)
        image["scores"] = {
            str(mode): _sha(
                np.ascontiguousarray(
                    estimator.score_samples(matrix.to_numpy(dtype=np.float64))
                ).tobytes()
            )
            for mode, estimator in sorted(loaded["models"].items())
        }
    return _json_dict(image)


def _jsonable_kwargs(kwargs: dict[str, Any], tmp: Path) -> Any:
    rest = dict(kwargs)
    for clocked in ("fitted_at", "feature_spec"):
        rest.pop(clocked, None)
    return _plain(rest, tmp)


def sequence_bakeoff_image(
    monkeypatch: pytest.MonkeyPatch, tmp: Path, backbone: str
) -> dict[str, Any]:
    drives = corpus(monkeypatch, tmp)
    patch_holdout_readers(monkeypatch)
    _isolated_state(monkeypatch, tmp)
    seen = _capture_sequence(monkeypatch, tmp)
    monkeypatch.setattr(sequence_bakeoff, "configure_torch_threads", lambda: None)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), pytest.raises(_StopError):
        sequence_bakeoff.main(
            [
                "--sessions-root",
                str(tmp / "sessions"),
                "--config",
                str(config_path(tmp)),
                "--evaluate",
                str(drives[_name(7)]),
                "--backbones",
                backbone,
                "--out",
                str(tmp / "bakeoff"),
                "--accept-thin-calibration",
                "golden corpus",
                "--device",
                "cpu",
                "--log-level",
                "ERROR",
            ]
        )
    return _json_dict({"stderr": _lines(err.getvalue(), tmp), "fit": seen})


SCRIPT_CASES: dict[str, Callable[[pytest.MonkeyPatch, Path], dict[str, Any]]] = {
    "train_anomaly_model": train_anomaly_model_image,
    "sequence_bakeoff_lstm": lambda mp, tmp: sequence_bakeoff_image(mp, tmp, "lstm"),
    "sequence_bakeoff_tcn": lambda mp, tmp: sequence_bakeoff_image(mp, tmp, "tcn"),
}


@pytest.mark.parametrize("case", sorted(SCRIPT_CASES))
def test_the_training_scripts_train_on_the_screened_golden_inputs(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not SCRIPTS_GOLDEN.exists():  # pragma: no cover - regeneration only
        raise AssertionError(f"{SCRIPTS_GOLDEN} missing; generate it with --write-scripts")
    assert SCRIPT_CASES[case](monkeypatch, tmp_path) == json.loads(SCRIPTS_GOLDEN.read_text())[case]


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


@pytest.mark.parametrize("case", sorted(GATE_CASES))
def test_retrain_holdouts_and_gates_match_the_golden(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert GATE_CASES[case](monkeypatch, tmp_path) == _golden()["gates"][case]


def test_a_real_if_retrain_stages_the_golden_artifact_and_ledger_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert real_if_retrain(monkeypatch, tmp_path) == _golden()["real_if_retrain"]


def _write() -> None:  # pragma: no cover - regeneration only
    import tempfile

    out: dict[str, Any] = {"retrain": {}, "entry": {}, "gates": {}}
    for group, cases in (
        ("retrain", RETRAIN_CASES),
        ("entry", ENTRY_CASES),
        ("gates", GATE_CASES),
    ):
        for case, fn in sorted(cases.items()):
            with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
                out[group][case] = fn(mp, Path(tmp))
    with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
        out["real_if_retrain"] = real_if_retrain(mp, Path(tmp))
    GOLDEN.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
    print(f"wrote {GOLDEN}")


def _write_scripts() -> None:  # pragma: no cover - regeneration only
    import tempfile

    out: dict[str, Any] = {}
    for case, fn in sorted(SCRIPT_CASES.items()):
        with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
            out[case] = fn(mp, Path(tmp))
    SCRIPTS_GOLDEN.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
    print(f"wrote {SCRIPTS_GOLDEN}")


if __name__ == "__main__":  # pragma: no cover
    if "--write" in sys.argv:
        _write()
    if "--write-scripts" in sys.argv:
        _write_scripts()
