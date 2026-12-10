"""A02's harness as the post-retrain gates run it (R27.9).

Both gates after a retrain score the fresh artifacts with
``scripts/evaluate_detectors.py`` on the evaluation holdout: the benchmark gate
(:func:`src.models.benchmark_gate.run_benchmark_gate`) with every realistic
fault injected, the alert-budget gate
(:func:`src.models.alert_budget.run_alert_budget_gate`) on clean rows only.
This module builds that harness's argv and reads its report back; how the
harness process is started is the caller's (:attr:`GateHarness.run`), since
the harness is a CLI in ``scripts/`` and the library never imports a script.

:class:`GateArtifacts` names what the gates score: where this run's artifacts
were trained (an alert-role source's staging directory, before the budget gate
publishes it), never the served ones.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.models.manifest import manifest_path_for
from src.preprocessing.derived_store import on_the_pi

#: The benchmark gate's injection seed: fixed, so two retrains of the same
#: holdout inject the same windows and their reports are comparable.
BENCHMARK_SEED = 42


@dataclass(frozen=True)
class GateHarness:
    """How to run A02's harness for one retrain."""

    #: ``--config`` and ``--bindings`` as the retrain was given them.
    config_path: str
    bindings_path: str
    #: The trainers' feature-frame cache; the harness's evaluation frames go
    #: beside it. ``None`` (``--no-feature-cache``) leaves the harness default.
    feature_cache: Path | None
    #: The derived session frames' directory, ``None`` without one.
    derived_dir: Path | None
    #: ``--compute-target``: ``pi`` scores as on the Pi wherever it runs.
    compute_target: str | None
    profile: str | None
    #: Runs the harness with an argv; its exit code.
    run: Callable[[list[str]], int]


@dataclass(frozen=True)
class GateArtifacts:
    """What this retrain wrote, where the gates score it."""

    #: The IF binary (``model.joblib``) in the directory it trained into.
    if_model: Path
    #: The sequence binary in the directory it trained into (it may not exist).
    sequence_artifact: Path
    #: ``lstm_autoencoder`` / ``tcn_autoencoder``.
    sequence_model_type: str
    #: The sequence artifact was set aside (A02.3: no alert level).
    sequence_set_aside: bool


def evaluate_on_drives(
    harness: GateHarness,
    evaluation_sessions: Sequence[Path],
    *,
    if_model: Path,
    sequence_model: Path | None,
    out: Path,
    injections: bool = False,
) -> dict[str, Any]:
    """A02's harness on the evaluation drives; returns its JSON report.

    Never the A02.5 baselines or the A04.1 shift test: neither gate reads
    them. ``injections=False`` (the alert-budget gate) scores clean rows only;
    ``injections=True`` (the benchmark gate) also sweeps every realistic fault
    at the harness's default severities and repetitions, with a fixed seed.
    Raises ``RuntimeError`` when the harness exits non-zero.
    """
    argv = [
        *(str(path) for path in evaluation_sessions),
        "--config",
        harness.config_path,
        "--bindings",
        harness.bindings_path,
        "--if-model",
        str(if_model),
        "--baselines",
        "--no-shift-test",
        "--seed",
        str(BENCHMARK_SEED),
        "--out",
        str(out),
    ]
    if not injections:
        argv += ["--faults", "--injections-per-drive", "0"]
    if harness.feature_cache is not None:
        # Beside the trainers' feature-frame cache (the harness's default when
        # that is the default too), so a test run's cache stays in its tree.
        argv += ["--cache-dir", str(harness.feature_cache.parent / "evaluation_frames")]
    on_pi = on_the_pi() or harness.compute_target == "pi"
    if on_pi:
        # The harness's score cache is laptop-only and refuses on the Pi
        # (P01's rules): a Pi-side retrain scores its gates afresh (P02.5).
        argv.append("--no-score-cache")
    derived = harness.derived_dir
    # The derived store refuses to build on the Pi too, and a refused load
    # is a skipped session: the gate would score nothing. Reduce in memory.
    argv += ["--no-derived-store"] if derived is None or on_pi else ["--derived-dir", str(derived)]
    if harness.profile:
        argv += ["--profile", harness.profile]
    argv += (
        ["--no-sequence"] if sequence_model is None else ["--sequence-model", str(sequence_model)]
    )
    code = harness.run(argv)
    if code != 0:
        raise RuntimeError(f"evaluate_detectors exited {code}")
    report: dict[str, Any] = json.loads(out.read_text())
    return report


def sequence_alert_level(artifact: Path | None) -> dict[str, Any] | None:
    """The ``thresholds.alert_budget`` record in ``artifact``'s manifest."""
    if artifact is None:
        return None
    try:
        manifest = json.loads(manifest_path_for(artifact).read_text())
    except (OSError, json.JSONDecodeError):
        return None
    record = (manifest.get("thresholds") or {}).get("alert_budget")
    return dict(record) if isinstance(record, dict) else None
