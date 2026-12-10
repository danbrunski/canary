"""Investigation memory: evidence, investigations, predictions, interventions
and outcomes (E01, docs/roadmap/tasks/archive/E01-evidence-and-memory.md).

:mod:`.records` holds the contracts, :mod:`.ledger` the per-vehicle
append-only store that mints ids, resolves and queries them (E01.3),
:mod:`.interventions` the bridge from the flash history and vehicle ledger
(E01.4), and :mod:`.cards` the deterministic investigation cards (E01.5). Pydantic + stdlib only:
layer 1 (``tests/test_layering.py``), so the live tick and stored-data
analyses share one implementation.

:mod:`.envelope` (R25.5) is the one exception to "pydantic + stdlib only": it is what
the tools that mint evidence from a stored session share, and it reads the session's
Parquet footers, so it is not imported here. A tool that mints evidence imports it
directly.
"""

from __future__ import annotations

from src.evidence.cards import InvestigationCard, investigation_card, render_text
from src.evidence.floors import FloorVerificationError, verify_floor
from src.evidence.ledger import (
    ANY,
    CorruptRecordError,
    CrossVehicleReferenceError,
    ForeignSupersessionError,
    LedgerEntry,
    MemoryLedger,
    MemoryQuery,
    MemoryReferenceError,
    OutcomeAssessment,
    OutcomeRuleError,
    PredictionOrder,
    ReplayIsolationError,
    SyntheticIsolationError,
    UnknownRecordError,
    UnscopedMemoryError,
    memory_ledger_for,
    replay_memory_path,
)
from src.evidence.records import (
    AFFECTS_ALL,
    MEMORY_SCHEMA,
    UNEVALUABLE_REASONS,
    AnyRecord,
    Conditions,
    Evidence,
    Hypothesis,
    Intervention,
    Investigation,
    NoiseFloorRef,
    Outcome,
    Prediction,
    Provenance,
    Quality,
    Quantity,
    Reference,
    Result,
    Retraction,
    SourceRef,
    VehicleIdentity,
    WhatIf,
    WhatIfPoint,
    content_key,
    mint_id,
    record_from_dict,
    record_to_dict,
    recurrence_key,
)

__all__ = [
    "AFFECTS_ALL",
    "ANY",
    "MEMORY_SCHEMA",
    "UNEVALUABLE_REASONS",
    "AnyRecord",
    "Conditions",
    "CorruptRecordError",
    "CrossVehicleReferenceError",
    "Evidence",
    "FloorVerificationError",
    "ForeignSupersessionError",
    "Hypothesis",
    "Intervention",
    "Investigation",
    "InvestigationCard",
    "LedgerEntry",
    "MemoryLedger",
    "MemoryQuery",
    "MemoryReferenceError",
    "NoiseFloorRef",
    "Outcome",
    "OutcomeAssessment",
    "OutcomeRuleError",
    "PredictionOrder",
    "Prediction",
    "Provenance",
    "Quality",
    "Quantity",
    "Reference",
    "ReplayIsolationError",
    "SyntheticIsolationError",
    "Result",
    "Retraction",
    "SourceRef",
    "UnknownRecordError",
    "UnscopedMemoryError",
    "VehicleIdentity",
    "WhatIf",
    "WhatIfPoint",
    "content_key",
    "investigation_card",
    "mint_id",
    "memory_ledger_for",
    "record_from_dict",
    "record_to_dict",
    "recurrence_key",
    "render_text",
    "verify_floor",
    "replay_memory_path",
]
