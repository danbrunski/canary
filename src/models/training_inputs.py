"""Which rows train: the shared screening every detector retrain goes through (R27.9).

``scripts/retrain.py`` used to decide this itself (``_prepare_inputs``), so any
other caller of :func:`~src.models.training_entry.train_isolation_forest` got
an unscreened frame and recorded no policy. The decision lives here now; the
script maps :class:`TrainingInputsError` to its report and exit code.

:func:`prepare_training_inputs` builds, once for every requested trainer:

* the **shared training frame**, whenever a screen applies to it (both
  trainers, feedback labels, or the quarantine screen), with
  quarantine-tier cells masked out (:func:`apply_quarantine_exclusion`) and
  operator-labelled anomalies dropped (the feedback-label policy);
* the **calibration frame** of the held-out sessions, one frame for every
  detector, and the IF's copy of it with the feedback policy applied, beside
  the ``calibration_policy`` record the IF manifest carries (A04.3);
* the **feature policy** for the vehicle profile the artifacts are written
  for, and the **disposition summary** the ledger records
  (:func:`compute_disposition_summary`).

Captures never reach it: session discovery skips ``_``-prefixed recordings,
and the trainers refuse a named non-default-profile one
(``evaluation_corpus.refuse_non_default_profile_sessions``). Sessions from both
sides of a corpus boundary are refused before any frame is built
(``evaluation_corpus.refuse_corpus_across_boundary``).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from src.behavior.accepted_baselines import AcceptedBaselines, load_accepted_baselines
from src.config import CanaryConfig
from src.features.feature_build import build_feature_frame, disposition_screen_frames
from src.features.feature_policy import (
    FeaturePolicy,
    candidate_feature_columns,
    resolve_feature_policy,
)
from src.models.evaluation_corpus import (
    MIN_CALIBRATION_HOLDOUT_SESSIONS,
    refuse_corpus_across_boundary,
)
from src.models.feedback import AnomalyFeedback
from src.models.golden_baselines import (
    GoldenBaselines,
    golden_baselines_path,
    read_golden_baselines,
)
from src.models.retraining_policy import (
    RetrainingFeedbackReport,
    apply_retraining_feedback_policy,
)
from src.models.training_disposition import classify_dispositions, compute_quarantine_mask
from src.preprocessing.quality_gate import apply_quarantine_gate

log = logging.getLogger(__name__)

#: Fallback margin on each side of a labelled event timestamp when the event
#: has no explicit window (``retrain.py --feedback-window-seconds``; the CLIs
#: without that flag use it as is).
DEFAULT_FEEDBACK_WINDOW_SECONDS = 30.0


class TrainingInputsError(Exception):
    """A shared screening step failed, so no requested trainer can run.

    The message names the step (``"preprocessing: …"``, ``"feedback policy
    excluded every training row"``); a CLI reports it against every requested
    trainer. ``feedback_report`` is the training frame's feedback report when
    that step had run.
    """

    def __init__(
        self, message: str, *, feedback_report: RetrainingFeedbackReport | None = None
    ) -> None:
        super().__init__(message)
        self.feedback_report = feedback_report


@dataclass
class TrainingInputs:
    """What the trainers are handed, built once for both."""

    feature_policy: FeaturePolicy
    feature_kwargs: dict[str, Any]
    calibration_kwargs: dict[str, Any]
    if_calibration_kwargs: dict[str, Any]
    calibration_policy: dict[str, Any]
    quarantined_cells: dict[str, pd.Index] | None
    feedback_report: RetrainingFeedbackReport | None
    disposition_summary: dict[str, Any] | None


def prepare_training_inputs(
    sessions: Sequence[Path],
    calibration_sessions: Sequence[Path],
    config: CanaryConfig,
    *,
    evaluation_sessions: Sequence[Path],
    train_isolation_forest: bool,
    train_sequence: bool,
    bindings_path: Path,
    profile_slug: str | None,
    feature_cache_dir: Path | None,
    rebuild_feature_cache: bool,
    feedback_labels: Mapping[str, AnomalyFeedback],
    feedback_window_seconds: float,
    quarantine_exclusion: bool,
    ledger_path: Path,
    disposition_summary: bool,
) -> TrainingInputs:
    """The shared training and calibration frames, screened once for every
    requested trainer: quarantine exclusion, the feedback-label policy, the
    IF's calibration policy and the disposition summary.

    ``config`` is profile-scoped; ``profile_slug`` is the vehicle the
    artifacts are written for (the feature policy reads its serving profile).
    ``ledger_path`` locates the golden baselines the quarantine screen
    anchors on. Raises :class:`TrainingInputsError` when a shared step fails.

    ``evaluation_sessions`` are the ones the caller scores the result on. No
    frame is built from them here; they are asked for because they must be on
    the same side of a corpus boundary as the rest
    (:class:`~src.models.evaluation_corpus.CorpusBoundaryError`).
    """
    refuse_corpus_across_boundary(
        (*sessions, *calibration_sessions, *evaluation_sessions),
        config,
        purpose="train the detectors",
    )
    any_trainer_requested = train_isolation_forest or train_sequence
    # The shared frame is where the quarantine screen and the feedback policy
    # are applied, so it is built whenever either applies -- not only when both
    # trainers run. An IF-only retrain (--skip-sequence) used to hand the
    # trainer an unscreened frame: the 2026-09-23 A06.3 candidate IF lost 0
    # rows to quarantine where the same corpus, both trainers, lost 369 of 709.
    needs_shared_feature_frame = any_trainer_requested and (
        (train_isolation_forest and train_sequence) or bool(feedback_labels) or quarantine_exclusion
    )
    labels = dict(feedback_labels)
    shared_feature_frame = None
    feedback_report: RetrainingFeedbackReport | None = None
    if needs_shared_feature_frame:
        try:
            shared_feature_frame = build_feature_frame(
                sessions,
                config,
                bindings_path=bindings_path,
                cache_dir=feature_cache_dir,
                force_rebuild=rebuild_feature_cache,
            )
        except Exception as exc:  # noqa: BLE001 - preprocessing is shared by both trainers
            log.exception("feature frame build failed", extra={"error": str(exc)})
            raise TrainingInputsError(f"preprocessing: {exc}") from exc

    # One calibration frame for every detector, built HERE — before either
    # trainer holds its matrices. Each trainer used to rebuild it privately
    # (uncached), so the sequence trainer decoded the holdout sessions a second
    # time with the full window dataset resident; on 2026-09-20 that second
    # build died silently twice and the LSTM was re-run on ONE holdout while
    # the IF kept three. Sharing the frame makes "same holdout set, pooled"
    # true by construction rather than by two code paths agreeing.
    calibration_kwargs: dict[str, Any] = {}
    if calibration_sessions and any_trainer_requested:
        try:
            calibration_kwargs["calibration_frame"] = build_feature_frame(
                calibration_sessions,
                config,
                bindings_path=bindings_path,
                cache_dir=feature_cache_dir,
                force_rebuild=rebuild_feature_cache,
            )
        except Exception as exc:  # noqa: BLE001 - shared by both trainers
            log.exception("calibration feature frame build failed", extra={"error": str(exc)})
            raise TrainingInputsError(f"calibration preprocessing: {exc}") from exc
    if calibration_sessions and len(calibration_sessions) < MIN_CALIBRATION_HOLDOUT_SESSIONS:
        log.warning(
            "calibrating on %d held-out session(s); %d are needed for thresholds that "
            "reflect more than one drive's conditions (recorded in the manifests)",
            len(calibration_sessions),
            MIN_CALIBRATION_HOLDOUT_SESSIONS,
            extra={"calibration_sessions": [s.name for s in calibration_sessions]},
        )

    # Trainability policy (binding confidence / model_feature opt-outs, DIDs the
    # serving profile actually polls) resolved once against the SAME vehicle
    # profile the artifacts are written for.
    feature_policy = resolve_feature_policy(
        config, profile_slug=profile_slug, bindings_path=bindings_path
    )

    quarantine_excluded: dict[str, int] | None = None
    quarantined_cells: dict[str, pd.Index] | None = None
    if shared_feature_frame is not None and quarantine_exclusion:
        shared_feature_frame, quarantine_excluded, quarantined_cells = apply_quarantine_exclusion(
            shared_feature_frame, config, ledger_path=ledger_path
        )

    if shared_feature_frame is not None and labels:
        try:
            shared_feature_frame, feedback_report = apply_retraining_feedback_policy(
                shared_feature_frame,
                labels,
                fallback_margin_seconds=feedback_window_seconds,
            )
        except Exception as exc:  # noqa: BLE001 - label policy is a retrain gate
            log.exception("feedback label policy failed", extra={"error": str(exc)})
            raise TrainingInputsError(
                f"feedback policy: {exc}", feedback_report=feedback_report
            ) from exc
        if shared_feature_frame.empty:
            msg = "feedback policy excluded every training row"
            log.error(msg)
            raise TrainingInputsError(msg, feedback_report=feedback_report)
        log.info(
            "applied feedback retraining policy",
            extra=feedback_report.to_dict(),
        )

    if_calibration_kwargs, calibration_policy = _if_calibration(
        calibration_kwargs,
        labels,
        feedback_window_seconds=feedback_window_seconds,
        feedback_report=feedback_report,
    )

    feature_kwargs = (
        {"feature_frame": shared_feature_frame}
        if shared_feature_frame is not None
        else {
            "feature_cache_dir": feature_cache_dir,
            "rebuild_feature_cache": rebuild_feature_cache,
        }
    )

    summary: dict[str, Any] | None = None
    if disposition_summary and any_trainer_requested:
        summary = compute_disposition_summary(sessions, config, bindings_path=bindings_path)
    if quarantine_excluded is not None and summary is not None:
        # Task 3.6: per-channel counts of cells actually masked out of the
        # training matrix, alongside the informational screen above (the
        # two are computed from different frame representations — see
        # `apply_quarantine_exclusion`'s docstring — so this is reported
        # as its own key rather than folded into `totals`).
        summary["excluded"] = quarantine_excluded

    return TrainingInputs(
        feature_policy=feature_policy,
        feature_kwargs=feature_kwargs,
        calibration_kwargs=calibration_kwargs,
        if_calibration_kwargs=if_calibration_kwargs,
        calibration_policy=calibration_policy,
        quarantined_cells=quarantined_cells,
        feedback_report=feedback_report,
        disposition_summary=summary,
    )


def _if_calibration(
    calibration_kwargs: Mapping[str, Any],
    feedback_labels: Mapping[str, AnomalyFeedback],
    *,
    feedback_window_seconds: float,
    feedback_report: RetrainingFeedbackReport | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The IF's calibration kwargs and the ``calibration_policy`` its manifest records.

    A04.3: the IF's calibration rows go through the same feedback-label
    policy as training — an operator-labelled anomaly is not nominal, and a
    threshold cut over it is too high. Quarantine is deliberately NOT
    applied: serve-time scoring never quarantines, and a threshold must be
    cut on the population the served detector actually scores. Both facts
    are recorded in the IF manifest (``calibration.policy``). The filtered
    frame goes to the IF only: the sequence trainer keeps the frame it had,
    because its manifest has nowhere to record the policy (yet).
    """
    if_calibration_kwargs = dict(calibration_kwargs)
    calibration_policy: dict[str, Any] = {
        "quarantine": {
            "applied": False,
            "reason": "serve-time scoring does not quarantine; thresholds are cut on the "
            "population the served detector scores",
        },
        "feedback_labels": {"applied": False, "reason": "no feedback labels"},
    }
    if calibration_kwargs.get("calibration_frame") is not None and feedback_labels:
        try:
            if_calibration_kwargs["calibration_frame"], calibration_feedback = (
                apply_retraining_feedback_policy(
                    calibration_kwargs["calibration_frame"],
                    dict(feedback_labels),
                    fallback_margin_seconds=feedback_window_seconds,
                )
            )
        except Exception as exc:  # noqa: BLE001 - label policy is a retrain gate
            log.exception("calibration feedback label policy failed", extra={"error": str(exc)})
            raise TrainingInputsError(
                f"calibration feedback policy: {exc}", feedback_report=feedback_report
            ) from exc
        calibration_policy["feedback_labels"] = {
            "applied": True,
            "excluded_rows": calibration_feedback.excluded_rows,
            "excluded_labels": calibration_feedback.excluded_labels,
        }
    return if_calibration_kwargs, calibration_policy


def apply_quarantine_exclusion(
    feature_frame: pd.DataFrame,
    config: CanaryConfig,
    *,
    ledger_path: Path,
) -> tuple[pd.DataFrame, dict[str, int], dict[str, pd.Index]]:
    """Mask Quarantine-tier cells out of the actual training matrix (Task 3.6,
    online-training-strategy.md).

    The disposition report has screened this corpus since Phase 1 (1.4/1.5)
    without ever acting on what it found — the table's "Quarantine ->
    train: No" was aspirational until now. This screens ``feature_frame``
    directly (the frame the trainers are about to fit on, not a second,
    separately-decoded representation of the same sessions — no
    cross-pipeline cell alignment to get wrong) and excludes matching cells
    the same cell-level way the Reject tier already does
    (``quality_gate.apply_quarantine_gate``): NaN, never a row drop.

    Golden-anchored (Task 3.7): when the isolation-forest model type has a
    declared golden run with frozen baselines on disk, screens against
    those instead of this window's own statistics — the fix for the
    self-referential blind spot the 2026-07-20 review identified. Falls
    back to window-local screening (Phase 1 behavior) when no golden
    baselines are on disk, exactly like ``classify_dispositions`` always
    has.

    Best-effort: any failure (schema surprise, empty frame) returns
    ``feature_frame`` unchanged with empty counts rather than blocking the
    retrain — masking bad cells is a quality improvement, not something the
    retrain can't proceed without.
    """
    try:
        overrides: AcceptedBaselines | None = None
        if config.daemon.accepted_baselines.exists():
            overrides = load_accepted_baselines(config.daemon.accepted_baselines)

        golden_baselines: GoldenBaselines | None = None
        sidecar = golden_baselines_path(ledger_path, "isolation_forest")
        golden_baselines = read_golden_baselines(sidecar)

        channels = candidate_feature_columns(feature_frame)
        mask = compute_quarantine_mask(
            feature_frame,
            channels=channels,
            overrides=overrides,
            golden_baselines=golden_baselines,
        )
        masked_frame, result = apply_quarantine_gate(feature_frame, mask)
        if result.reject_counts:
            log.info(
                "quarantine exclusion applied to training matrix",
                extra={"excluded_counts": result.reject_counts},
            )
        # A04.3: which cells, so the IF can count the rows they cost per mode.
        cells = {str(c): mask.index[mask[c].to_numpy()] for c in mask.columns if mask[c].any()}
        return masked_frame, dict(result.reject_counts), cells
    except Exception as exc:  # noqa: BLE001 — best-effort, see docstring
        log.warning("quarantine exclusion skipped: %s", exc)
        return feature_frame, {}, {}


def compute_disposition_summary(
    sessions: Sequence[Path],
    config: CanaryConfig,
    *,
    bindings_path: Path,
) -> dict[str, Any] | None:
    """Best-effort disposition summary for this run's training sessions.

    The same regime-gate -> data-quality-gate -> four-tier classify screen
    `scripts/disposition_report.py` runs standalone (reused via
    `feature_build.disposition_screen_frames`, not reimplemented), applied
    here so a real retrain run finally populates `TrainingRunRecord.dispositions`
    (Task 1.4 added the schema field with the note "populated in Phase 3"; this is that wiring).
    Feeds the champion/challenger promotion gate's contamination sanity check
    (Task 3.3).

    Never raises: a screen failure (e.g. an unreadable session, a decode
    error) must not block the retrain itself — it just means this run's
    ledger record carries `dispositions=None` (unverifiable, not itself a red
    flag; `build_run_record_from_manifest`'s docstring already documents that
    absence).
    """
    try:
        overrides = None
        if config.daemon.accepted_baselines.exists():
            overrides = load_accepted_baselines(config.daemon.accepted_baselines)
        framed_parts, reject_counts = disposition_screen_frames(
            list(sessions), config, bindings_path=bindings_path
        )
        if not framed_parts:
            return None
        combined = pd.concat(framed_parts, ignore_index=True)
        channels = candidate_feature_columns(combined)
        summary = classify_dispositions(
            combined, reject_counts=reject_counts, channels=channels, overrides=overrides
        )
        return summary.to_dict()
    except Exception as exc:  # noqa: BLE001 — best-effort, see docstring
        log.warning("disposition summary skipped: %s", exc)
        return None


__all__ = [
    "DEFAULT_FEEDBACK_WINDOW_SECONDS",
    "TrainingInputs",
    "TrainingInputsError",
    "apply_quarantine_exclusion",
    "compute_disposition_summary",
    "prepare_training_inputs",
]
