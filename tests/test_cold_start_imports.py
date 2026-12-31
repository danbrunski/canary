"""S01.2 / S01.3 — nothing on the path to recording imports what recording
doesn't need.

A cold boot on the Pi reads every imported module off the SD card before the
event loop starts the collectors. On 2026-09-22 the ``py-spy`` trace showed
torch (620 MB on disk) arriving at t ~ 33-40 s, through ``src.daemon.runtime``
-> ``replay_control`` -> ``alerts.emitter`` -> ``src.models`` (whose package
``__init__`` imported everything) -> ``models.inference`` ->
``lstm_autoencoder``, whose class bases import ``torch.nn``. Nothing needed it
to record.

Each check runs in a fresh interpreter: the test process has long since
imported all of these, so an in-process ``sys.modules`` check would pass or
fail for reasons unrelated to the import graph under test.
"""

from __future__ import annotations

import subprocess
import sys

import pytest
import yaml

from src.paths import REPO_ROOT
from tests.configs import daemon_test_config

#: What the daemon runs on the main thread before the collector tasks do: the
#: CLI entry point, the daemon facade, the collectors, and ``build_components``
#: exactly as ``run_daemon`` calls it (models deferred to the poller) — with
#: both detectors enabled, so their managers are built. ``{config}`` is a
#: config file under the test's tmp dir.
_RECORDING_PATH_IMPORTS = (
    "import src.main\n"
    "import src.daemon\n"
    "import src.daemon.runtime\n"
    "from src.collection.collectors import default_collectors\n"
    "from pathlib import Path\n"
    "from src.config import CanaryConfig\n"
    "from src.daemon import build_components\n"
    "config = CanaryConfig.from_yaml(Path({config!r}))\n"
    "components = build_components(config, load_models=False)\n"
    "assert set(components.model_managers) == {{'isolation_forest', 'lstm_autoencoder'}}, "
    "components.model_managers\n"
    "default_collectors(config)\n"
)


def _modules_loaded_by(imports: str) -> set[str]:
    result = subprocess.run(
        [sys.executable, "-c", f"import sys\n{imports}print('\\n'.join(sorted(sys.modules)))\n"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return set(result.stdout.split())


@pytest.fixture(scope="module")
def recording_path_modules(tmp_path_factory: pytest.TempPathFactory) -> set[str]:
    # The property under test is "torch is installed and still not imported".
    # Without torch, build_components skips the sequence detector ("enabled but
    # torch unavailable"), so the both-managers premise cannot hold and the
    # import check proves nothing. CI does not install the `ml` extra; this
    # errored all 18 dependent tests there on 2026-09-23.
    pytest.importorskip("torch")
    tmp = tmp_path_factory.mktemp("cold_start")
    # Both detectors on: their managers are what used to import the IF loader.
    config = daemon_test_config(
        tmp, models={"isolation_forest": {"enabled": True}, "lstm_autoencoder": {"enabled": True}}
    )
    config_path = tmp / "canary.yaml"
    config_path.write_text(yaml.safe_dump(config.model_dump(mode="json"), sort_keys=False))
    return _modules_loaded_by(_RECORDING_PATH_IMPORTS.format(config=str(config_path)))


def test_recording_path_does_not_import_torch(recording_path_modules: set[str]) -> None:
    """S01.2: torch arrives with the first sequence-model load, in a thread."""
    assert "torch" not in recording_path_modules


def test_models_package_imports_nothing_eagerly() -> None:
    """S01.2: any ``src.models.*`` import executes the package ``__init__``."""
    loaded = _modules_loaded_by("import src.models\n")
    assert not {name for name in loaded if name.startswith("src.models.")}
    assert "torch" not in loaded


def test_models_package_lazy_reexports_still_resolve() -> None:
    import src.models as models

    assert models.SEQUENCE_BACKENDS is not None
    assert models.SequenceInferenceEngine.__name__ == "SequenceInferenceEngine"
    with pytest.raises(AttributeError):
        _ = models.not_a_model_export


def test_sequence_inference_module_does_not_import_torch() -> None:
    """S01.2: ``lstm_autoencoder`` is imported by the loader, never by
    ``models.inference`` at module level."""
    loaded = _modules_loaded_by("import src.models.inference\n")
    assert "torch" not in loaded
    assert "src.models.lstm_autoencoder" not in loaded


#: S01.3 — modules moved off the path to recording, each with where it now
#: loads. Laptop, warm, min of 7 (`import src.daemon` after `import src.main`):
#: 2,746 ms and 2,198 modules before, 161 ms and 1,063 modules after.
_MOVED_OFF_THE_RECORDING_PATH = {
    # The dashboard API tree: built in serve_in_background's thread.
    "src.dashboard.api": "server._build_app",
    "fastapi": "server._build_app",
    "uvicorn": "server._build_app",
    # The pandas feature pipeline, decode layer and scoring worker: in the
    # thread that builds the live source.
    "src.daemon.inference": "runtime.build_live_feature_source",
    "src.features.live": "runtime.build_live_feature_source",
    "src.features.feature_pipeline": "runtime.build_live_feature_source",
    # R14: the pipeline's owners load with it, never earlier.
    "src.features.feature_transform": "runtime.build_live_feature_source",
    "src.features.feature_policy": "runtime.build_live_feature_source",
    "src.features.feature_build": "runtime.build_live_feature_source",
    "src.features.session_resampling": "runtime.build_live_feature_source",
    # Isolation Forest: the emitter wanted five column names from it.
    "src.models.isolation_forest": "the model poller's thread",
    # Since R26.6 nothing at serve time loads pdfplumber at all (the FSM scraper
    # is src.signals.fsm_extract; test_runtime_dependencies pins it); it stays
    # listed so a regression is still refused at cold start.
    "pdfplumber": "the model poller's thread",
    "sklearn": "the model poller's thread",
    # The trip-end digest and its analysis modules: imported in a thread
    # when a trip ends.
    "src.control.trip_end": "runtime.handle_trip_end_off_loop",
    "src.analysis.digest": "runtime.handle_trip_end_off_loop",
    # The ROM simulator: the ROM library took two small helpers from the editor
    # (D03.46, found on the bench Pi). They are in src.analysis.rom_slots now.
    "src.analysis.rom_editor": "server._build_app",
    "src.analysis.paired_scenarios": "server._build_app",
    "src.analysis.twin_runner": "server._build_app",
    # The preprocessing package used to import every submodule eagerly.
    "src.preprocessing.anomaly_injection": "first use",
    # ...and the IF loader, via build_components' model managers, pulled in
    # normalization with the rest of the feature pipeline.
    "src.preprocessing.normalization": "components._load_isolation_forest",
    "pdfminer": "the model poller's thread",
    # The ELM327 transport's library: only that transport imports it now.
    "obd": "collectors (elm327 branch) / src.collection.obd_collector",
    "pint": "collectors (elm327 branch) / src.collection.obd_collector",
    # ntfy pushes: the client is built in a thread at the first push.
    "httpx": "notifier._new_client",
}


def test_capture_lifetime_imports_nothing_from_src() -> None:
    """``tx_gate`` imports it, and ``src.main`` imports ``tx_gate``. D03.69 once
    imported ``src.decode.dids`` here for two string constants, which loaded
    pandas: ``import src.main`` went from 0.15 s and 361 modules to 0.44 s and
    809 (verifier, 2026-11-12)."""
    loaded = _modules_loaded_by("import src.collection.capture_lifetime\n")
    assert {name for name in loaded if name.startswith("src")} == {
        "src",
        "src.collection",
        "src.collection.capture_lifetime",
    }
    assert "pandas" not in loaded


@pytest.mark.parametrize("module", sorted(_MOVED_OFF_THE_RECORDING_PATH))
def test_recording_path_does_not_import(module: str, recording_path_modules: set[str]) -> None:
    """S01.3: each module moved off the path stays off it."""
    assert module not in recording_path_modules, (
        f"{module} is imported before recording again; it belongs in "
        f"{_MOVED_OFF_THE_RECORDING_PATH[module]}"
    )


def test_preprocessing_package_lazy_reexports_still_resolve() -> None:
    import src.preprocessing as preprocessing
    from src.features import feature_pipeline
    from src.preprocessing import ResampleConfig

    assert ResampleConfig is preprocessing.ResampleConfig
    assert feature_pipeline.__name__ == "src.features.feature_pipeline"
    with pytest.raises(AttributeError):
        _ = preprocessing.not_a_preprocessing_export


def test_daemon_package_lazy_reexports_still_resolve() -> None:
    import src.daemon as daemon
    from src.daemon import inference

    assert daemon.build_live_feature_source is inference.build_live_feature_source
    assert daemon._score_and_emit is inference._score_and_emit
    with pytest.raises(AttributeError):
        _ = daemon.not_a_daemon_export
