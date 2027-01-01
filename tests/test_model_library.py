"""A model file and the scikit-learn that wrote it (D03.74)."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from src.columns import MODE_COLUMN, SESSION_COLUMN, TIMESTAMP_COLUMN
from src.config import CanaryConfig, IsolationForestConfig
from src.control.models import artifact_path, publish_model_artifact
from src.models.isolation_forest import (
    fit_isolation_forest,
    load_isolation_forest_model,
    save_isolation_forest_model,
)
from src.models.manifest import manifest_path_for, scikit_learn_version
from src.paths import REPO_ROOT


def _rewrite(path: Path, **change: Any) -> None:
    sidecar = manifest_path_for(path)
    manifest = json.loads(sidecar.read_text())
    for key, value in change.items():
        manifest.pop(key) if value is None else manifest.update({key: value})
    sidecar.write_text(json.dumps(manifest))


@pytest.fixture
def saved(tmp_path: Path) -> Path:
    path = tmp_path / "model.joblib"
    rng = np.random.default_rng(42)
    frame = pd.DataFrame(
        {
            SESSION_COLUMN: "session-a",
            TIMESTAMP_COLUMN: pd.date_range("2026-05-11", periods=200, freq="1s", tz="UTC"),
            MODE_COLUMN: "idle",
            "obd:RPM": rng.normal(800.0, 12.0, 200),
        }
    )
    config = IsolationForestConfig(
        enabled=True,
        n_estimators=5,
        contamination=0.05,
        min_training_drives_per_mode=1,
        min_calibration_drives_per_mode=1,
    )
    trained = fit_isolation_forest(frame, config, feature_columns=["obd:RPM"])
    save_isolation_forest_model(trained, path)
    return path


def test_the_manifest_names_the_version_and_the_model_loads(saved: Path) -> None:
    manifest = json.loads(manifest_path_for(saved).read_text())
    assert manifest["scikit_learn"] == scikit_learn_version()
    assert load_isolation_forest_model(saved).manifest.scikit_learn == scikit_learn_version()


def test_another_version_is_refused_before_the_file_is_read(saved: Path) -> None:
    _rewrite(saved, scikit_learn="0.1.2")
    saved.write_bytes(b"not a pickle")
    with pytest.raises(ValueError, match=r"scikit-learn 0\.1\.2") as refused:
        load_isolation_forest_model(saved)
    assert scikit_learn_version() in str(refused.value)


def test_an_older_manifest_names_none_and_still_loads(saved: Path) -> None:
    _rewrite(saved, scikit_learn=None)
    load_isolation_forest_model(saved)


def test_an_unreadable_older_file_says_what_is_probably_wrong(
    saved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import joblib

    def load(_path: Path) -> Any:
        raise TypeError("__cinit__() takes exactly 4 positional arguments (3 given)")

    _rewrite(saved, scikit_learn=None)
    monkeypatch.setattr(joblib, "load", load)
    with pytest.raises(ValueError, match="another version probably wrote it"):
        load_isolation_forest_model(saved)


def test_an_upload_from_another_version_changes_nothing(
    saved: Path, tmp_path: Path, daemon_config: CanaryConfig
) -> None:
    config = daemon_config
    config.daemon.models_dir = tmp_path / "served"
    manifest = json.loads(manifest_path_for(saved).read_text())
    body = base64.b64encode(saved.read_bytes()).decode()
    with pytest.raises(ValueError, match=r"scikit-learn 0\.1\.2"):
        publish_model_artifact(
            config,
            model_type="isolation_forest",
            artifact_b64=body,
            manifest={**manifest, "scikit_learn": "0.1.2"},
        )
    assert not (tmp_path / "served").exists()
    publish_model_artifact(
        config, model_type="isolation_forest", artifact_b64=body, manifest=manifest
    )
    load_isolation_forest_model(artifact_path(config, "isolation_forest"))


def test_every_computer_installs_the_same_version() -> None:
    """A Pi installs from ``pyproject.toml``, the laptop from ``constraints-dev.txt``."""
    pin = re.search(r'"scikit-learn==([\d.]+)"', (REPO_ROOT / "pyproject.toml").read_text())
    lock = re.search(
        r"^scikit-learn==([\d.]+)$", (REPO_ROOT / "constraints-dev.txt").read_text(), re.M
    )
    assert pin is not None and lock is not None
    assert pin[1] == lock[1]
