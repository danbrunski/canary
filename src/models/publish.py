"""Staging and publishing a retrained artifact behind the alert-budget gate (A06.5).

An alert-role artifact trains into a ``_staging-<name>`` sibling of the
directory the daemon serves from, and reaches the served directory only
through the alert-budget gate: the daemon's ``ModelManager`` can never
hot-swap an artifact the gate then refuses. The verdict travels with the
binary (operator decision 2026-09-23): models reach the Pi by scp and
``data/analyses`` never does, so the daemon serves an ``alert`` role only
beside an accepted verdict that names this artifact's sha256
(:mod:`src.models.role_gate` is the reader).

:func:`run_alert_budget_gate` measures what the gate decides on: A02's harness
on the evaluation drives, clean rows only, for the alert-role artifacts this
run trained (moved out of ``scripts/retrain.py``, R27.9).

``scripts/retrain.py`` is the one caller; the rules live here so they are not
a script's private functions.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.artifact_hash import sha256_file_or_none
from src.config import CanaryConfig
from src.models.alert_budget import (
    ALERT_BUDGET_VERDICT_SUFFIX,
    AlertBudgetCheck,
    alert_role_sources,
    check_alert_budget,
    evaluation_drives,
    file_sha256,
    verdict_record,
    write_verdict,
)
from src.models.gate_harness import (
    GateArtifacts,
    GateHarness,
    evaluate_on_drives,
    sequence_alert_level,
)

log = logging.getLogger(__name__)

#: The event source each retrained artifact publishes under
#: (``DetectorRolesConfig.by_source``): both sequence backbones fill the one
#: ``lstm_autoencoder`` slot.
ISOLATION_FOREST_SOURCE = "isolation_forest"
SEQUENCE_SOURCE = "lstm_autoencoder"

#: Prefix of the directory a refused artifact is set aside in, beside the
#: served one. ``_``-prefixed, so neither the ModelManager nor training
#: discovery reads it.
REFUSED_PREFIX = "_refused-alert-budget-"
#: Prefix of the directory a sequence artifact is set aside in when no alert
#: level could be set from the evaluation holdout (A02.3, ``budget_level``).
UNBUDGETED_PREFIX = "_refused-unbudgeted-"


def staging_dir(served: Path) -> Path:
    """Where an alert-role artifact trains before the budget gate: a
    ``_``-prefixed sibling of the served directory, which neither the
    ModelManager nor training discovery reads. Emptied first, so a stale
    artifact from an earlier run can never be the one that gets published."""
    staging = served.parent / f"_staging-{served.name}"
    if staging.exists():
        shutil.rmtree(staging)
    return staging


def sequence_artifact_name(config: CanaryConfig, sequence_model_type: str) -> str:
    """The sequence binary's file name (``model.pt``) for ``sequence_model_type``."""
    if sequence_model_type == "tcn_autoencoder":
        return Path(config.daemon.tcn_artifact).name
    return Path(config.daemon.lstm_artifact).name


def artifact_name(config: CanaryConfig, source: str, sequence_model_type: str) -> str:
    """The binary a gated source's verdict names (``model.joblib`` / ``model.pt``)."""
    if source == ISOLATION_FOREST_SOURCE:
        return Path(config.daemon.isolation_forest_artifact).name
    return sequence_artifact_name(config, sequence_model_type)


def write_artifact_verdict(check: AlertBudgetCheck, source: str, artifact: Path) -> None:
    """The gate's verdict for ``source``, beside ``artifact`` and naming its sha256."""
    if not artifact.exists():
        log.warning("no artifact at %s to write an alert-budget verdict beside", artifact)
        return
    write_verdict(
        artifact,
        verdict_record(check, source=source, artifact_path=artifact, sha256=file_sha256(artifact)),
    )


def publish_staged(staged: Path, served: Path) -> None:
    """Move a gated artifact into the served directory: the alert-budget
    verdict first, then the binaries, the manifest last. A poller then never
    pairs a new manifest with an old binary, and never sees the new binary
    without its verdict (which would serve it as evidence until the next
    poll)."""
    served.mkdir(parents=True, exist_ok=True)

    def order(path: Path) -> int:
        if path.name.endswith(ALERT_BUDGET_VERDICT_SUFFIX):
            return 0
        return 2 if path.name.endswith(".manifest.json") else 1

    files = sorted(staged.iterdir(), key=order)
    for path in files:
        path.replace(served / path.name)
    staged.rmdir()


def set_aside_refused(staged: Path, served: Path, *, prefix: str = REFUSED_PREFIX) -> Path:
    """Keep a refused artifact for inspection, out of every served path.
    ``prefix`` names the refusal and must start with ``_`` so nothing reads it."""
    if not prefix.startswith("_"):
        raise ValueError(f"a set-aside prefix must start with '_': {prefix!r}")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = served.parent / f"{prefix}{stamp}-{served.name}"
    staged.replace(target)
    return target


def run_alert_budget_gate(
    config: CanaryConfig,
    evaluation_sessions: Sequence[Path],
    *,
    harness: GateHarness,
    artifacts: GateArtifacts,
    published: Sequence[str],
    analyses_dir: Path,
    override_reason: str | None = None,
) -> AlertBudgetCheck:
    """A06.5 — at most 1 alert per engine-hour on the evaluation drives, as a
    refusal (:mod:`src.models.alert_budget`). Only alert-role artifacts are
    held to it; with both detectors ``evidence`` (the operator's 2026-09-23
    decision) it returns "not required" without scoring anything.

    Unlike the benchmark gate, a failure here is not "gate didn't run": an
    alert-role artifact that could not be measured has not shown the budget,
    and is refused like one that failed it. The report and the verdict are
    written to ``analyses_dir``.
    """
    roles = config.models.roles.by_source()
    if not alert_role_sources(roles, published):
        return check_alert_budget(
            None,
            roles_by_source=roles,
            published_sources=published,
            override_reason=override_reason,
            forward_every_n_ticks=config.models.sequence_forward_every_n_ticks,
        )
    if_model = artifacts.if_model
    sequence_model: Path | None = None
    missing: str | None = None
    if artifacts.sequence_model_type == "lstm_autoencoder":
        candidate = artifacts.sequence_artifact
        sequence_model = candidate if candidate.exists() else None
    elif roles.get(SEQUENCE_SOURCE) == "alert" and SEQUENCE_SOURCE in published:
        missing = (
            "A02's harness scores LSTM sequence artifacts only, "
            f"not {artifacts.sequence_model_type}"
        )
    if not evaluation_sessions:
        missing = (
            "no evaluation holdout (a corpus too small to spare one, or --no-calibration-holdout)"
        )
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out = analyses_dir / f"alert-budget-{stamp}.json"
    report: dict[str, Any] | None = None
    if missing is None:
        try:
            analyses_dir.mkdir(parents=True, exist_ok=True)
            report = evaluate_on_drives(
                harness,
                evaluation_sessions,
                if_model=if_model,
                sequence_model=sequence_model,
                out=out,
            )
        except Exception as exc:  # noqa: BLE001 — unmeasured is refused below, not a crash
            log.exception("alert-budget evaluation failed", extra={"error": str(exc)})
            missing = f"the evaluation failed: {exc}"
    expected = {
        "isolation_forest": sha256_file_or_none(if_model)
        if ISOLATION_FOREST_SOURCE in published
        else None,
        "sequence": sha256_file_or_none(sequence_model)
        if sequence_model is not None and SEQUENCE_SOURCE in published
        else None,
    }
    check = check_alert_budget(
        report,
        roles_by_source=roles,
        published_sources=published,
        override_reason=override_reason,
        missing_report_reason=missing,
        expected_artifacts=expected,
        report_path=str(out) if report is not None else None,
        # A06.6: the report must have scored the sequence detector at the
        # cadence this config serves it at.
        forward_every_n_ticks=config.models.sequence_forward_every_n_ticks,
    )
    extra: dict[str, Any] = {"evaluation_drives": evaluation_drives(report)}
    if SEQUENCE_SOURCE in published:
        # A02.3: the sequence level was chosen on these drives; a sequence
        # verdict here is in-sample to that level, and the record says so.
        level = sequence_alert_level(artifacts.sequence_artifact)
        if level is not None:
            extra["sequence_alert_level"] = level
    check = dataclasses.replace(check, extra=extra)
    verdict_path = out.with_name(f"{out.stem}-verdict.json")
    try:
        analyses_dir.mkdir(parents=True, exist_ok=True)
        verdict_path.write_text(json.dumps(check.to_dict(), indent=2, sort_keys=True) + "\n")
    except OSError as exc:
        log.warning("cannot write the alert-budget verdict %s: %s", verdict_path, exc)
    return check


__all__ = [
    "ISOLATION_FOREST_SOURCE",
    "REFUSED_PREFIX",
    "SEQUENCE_SOURCE",
    "UNBUDGETED_PREFIX",
    "artifact_name",
    "publish_staged",
    "run_alert_budget_gate",
    "sequence_artifact_name",
    "set_aside_refused",
    "staging_dir",
    "write_artifact_verdict",
]
