"""Compatibility path for :mod:`src.models.training_disposition` (R27.9).

The four-tier disposition classifier moved to ``src.models`` so the training
entries can apply it (``src.models.training_inputs``) without importing up a
layer. Import from ``src.models.training_disposition``; this module re-exports
the same objects.
"""

from __future__ import annotations

from src.models.training_disposition import (
    DEFAULT_BASELINE_SIGMA,
    DEFAULT_DISCRETE_MAX_UNIQUE_FRACTION,
    DEFAULT_DISCRETE_MAX_UNIQUE_VALUES,
    MIN_BASELINE_SAMPLES,
    ChannelDisposition,
    DispositionSummary,
    classify_dispositions,
    compute_golden_baselines,
    compute_quarantine_mask,
    robust_spread,
)

__all__ = [
    "DEFAULT_BASELINE_SIGMA",
    "DEFAULT_DISCRETE_MAX_UNIQUE_FRACTION",
    "DEFAULT_DISCRETE_MAX_UNIQUE_VALUES",
    "MIN_BASELINE_SAMPLES",
    "ChannelDisposition",
    "DispositionSummary",
    "classify_dispositions",
    "compute_golden_baselines",
    "compute_quarantine_mask",
    "robust_spread",
]
