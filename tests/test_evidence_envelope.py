"""The envelope every tool that mints evidence shares (R25.5).

The records each tool mints are pinned by ``tests/test_evidence_minting_goldens.py``;
this module pins the envelope itself: the session window, what ``record`` and
``unevaluable`` add to the fixed header, and that the old private names became
the shared ones (an ``is`` test each).
"""

from __future__ import annotations

import ast
import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import src.analysis.behavior_residual_evidence as behavior_residual_evidence
import src.analysis.candidate_promotion as candidate_promotion
import src.analysis.change_evaluation as change_evaluation
import src.analysis.compare_evidence as compare_evidence
import src.analysis.delivery_evidence as delivery_evidence
import src.analysis.fuel_pressure_droop as fuel_pressure_droop
import src.analysis.twin_evidence as twin_evidence
from src.evidence.envelope import EvidenceEnvelope, session_window
from src.evidence.ledger import MemoryLedger
from src.evidence.records import (
    Conditions,
    Evidence,
    Provenance,
    Quantity,
    Result,
    SourceRef,
    VehicleIdentity,
)
from src.storage.parquet_writer import write_records_to_parquet
from src.telemetry import TelemetryRecord

T0 = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
NOW = datetime(2030, 1, 1, tzinfo=UTC)
VALUES = {"x": Quantity(value=1.0, unit="1")}
MINTERS = (
    behavior_residual_evidence,
    candidate_promotion,
    change_evaluation,
    compare_evidence,
    delivery_evidence,
    twin_evidence,
)


def _session(root: Path, name: str = "2026-11-02T093000", seconds: int = 5) -> Path:
    records = [
        TelemetryRecord(
            timestamp=T0 + timedelta(seconds=s),
            source="obd",
            channel="RPM",
            value=800.0,
            unit="rpm",
        )
        for s in range(seconds)
    ]
    out = root / name
    write_records_to_parquet(records, out)
    return out


def _ledger(tmp_path: Path) -> MemoryLedger:
    return MemoryLedger(tmp_path / "memory.jsonl", vehicle="truck")


def _envelope(ledger: MemoryLedger, **changes: object) -> EvidenceEnvelope:
    base: dict[str, object] = {
        "ledger": ledger,
        "session": "2026-11-02T093000",
        "window": (T0, T0 + timedelta(seconds=4)),
        "vehicle": VehicleIdentity(profile="truck", vin=None, program_id=None, calibration=None),
        "provenance": Provenance(
            producer="envelope-test", producer_kind="tool", version="1", code_version="a" * 64
        ),
        "conditions": Conditions(regime="all conditions", vehicle_state=None),
        "subject": "envelope-test:subject",
        "channels": ("obd:RPM",),
        "inputs": {"session_files": "b" * 64},
        "policy": {"rule": "none"},
        "timestamp_basis": "acquired",
        "labels": {"kind": "base"},
        "flags": ("flag",),
        "now": NOW,
    }
    return EvidenceEnvelope(**{**base, **changes})  # type: ignore[arg-type]


def _evaluated(envelope: EvidenceEnvelope, **kw: Any) -> str:
    return envelope.record(Result(status="evaluated"), values=VALUES, **kw)


def _evidence(ledger: MemoryLedger, evidence_id: str) -> Evidence:
    record = ledger.resolve_evidence(evidence_id).record
    assert isinstance(record, Evidence)
    return record


# -- the window a session spans ---------------------------------------------------------


def test_a_sessions_window_is_its_footers_first_and_last_timestamp(tmp_path: Path) -> None:
    start, end = session_window(_session(tmp_path))
    assert (start, end) == (T0, T0 + timedelta(seconds=4))
    assert start.tzinfo is not None and start.utcoffset() == timedelta(0)


def test_a_session_without_footers_takes_the_start_its_name_carries(tmp_path: Path) -> None:
    empty = tmp_path / "2026-11-02T093000"
    empty.mkdir()
    assert session_window(empty) == (T0, T0)


def test_a_session_with_neither_is_refused_by_name(tmp_path: Path) -> None:
    empty = tmp_path / "scratch"
    empty.mkdir()
    with pytest.raises(ValueError, match="scratch: no footer timestamps and no parseable start"):
        session_window(empty)


def test_the_window_is_one_function_the_three_minters_share() -> None:
    assert EvidenceEnvelope.session_window is session_window
    for module in (compare_evidence, delivery_evidence, twin_evidence):
        assert module.session_window is session_window
        assert not hasattr(module, "_session_window")
    assert not hasattr(delivery_evidence, "_Minter")


# -- record, and the refusal ------------------------------------------------------------


def test_a_record_carries_the_envelope_and_its_result(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    stored = _evidence(
        ledger,
        _envelope(ledger).record(
            Result(status="evaluated", residual=Quantity(value=1.5, unit="percent")),
            values={"x": Quantity(value=2.0, unit="1")},
            n=7,
            extra={"sign": "+"},
        ),
    )
    assert (stored.valid_from, stored.valid_to) == (T0, T0 + timedelta(seconds=4))
    (source,) = stored.sources
    assert (source.session, source.channels, source.n_samples) == (
        "2026-11-02T093000",
        ("obd:RPM",),
        7,
    )
    assert (source.window_start, source.window_end) == (stored.valid_from, stored.valid_to)
    assert stored.quality.n_observations == 7
    assert (stored.quality.timestamp_basis, stored.quality.flags) == ("acquired", ("flag",))
    assert stored.labels == {"kind": "base", "sign": "+"}
    assert list(stored.values) == ["x"]
    assert stored.recorded_at == NOW


def test_extra_labels_are_merged_over_the_envelopes(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    stored = _evidence(
        ledger,
        _envelope(ledger).record(
            Result(status="evaluated"), values=VALUES, extra={"kind": "extra", "more": "1"}
        ),
    )
    assert stored.labels == {"kind": "extra", "more": "1"}
    assert list(stored.labels) == ["kind", "more"]


def test_a_source_can_count_other_samples_than_the_result_observations(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    stored = _evidence(
        ledger,
        _evaluated(_envelope(ledger), n=3, n_samples=900),
    )
    assert stored.quality.n_observations == 3
    assert stored.sources[0].n_samples == 900


def test_a_record_may_state_its_own_window_and_validity(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    inner = (T0 + timedelta(seconds=1), T0 + timedelta(seconds=2))
    stored = _evidence(
        ledger,
        _evaluated(_envelope(ledger), n=1, window=inner),
    )
    assert (stored.valid_from, stored.valid_to) == inner
    assert (stored.sources[0].window_start, stored.sources[0].window_end) == inner
    # An alarm is valid for the time it was raised and rests on the whole drive.
    alarm = (T0 + timedelta(seconds=3), T0 + timedelta(seconds=4))
    stored = _evidence(ledger, _evaluated(_envelope(ledger, valid=alarm, subject="other")))
    assert (stored.valid_from, stored.valid_to) == alarm
    assert stored.sources[0].window_start == T0


def test_a_record_resting_on_several_sources_states_them(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    sources = tuple(
        SourceRef(
            session=name,
            window_start=T0,
            window_end=T0 + timedelta(seconds=1),
            channels=("obd:RPM",),
            n_samples=5,
        )
        for name in ("2026-11-02T093000", "2026-11-03T093000")
    )
    envelope = _envelope(
        ledger, session=None, channels=(), window=None, sources=sources, valid=(T0, None)
    )
    stored = _evidence(ledger, _evaluated(envelope, n=2))
    assert stored.sources == sources
    assert (stored.valid_from, stored.valid_to) == (T0, None)


def test_an_envelope_that_names_no_source_or_validity_is_refused(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    with pytest.raises(ValueError, match="session and window"):
        _envelope(ledger, window=None).record(Result(status="evaluated"))
    with pytest.raises(ValueError, match="session and window"):
        _envelope(ledger, session=None).record(Result(status="evaluated"))
    sources = (
        SourceRef(session="s", window_start=T0, window_end=T0, channels=("a",), n_samples=1),
    )
    with pytest.raises(ValueError, match="window or `valid`"):
        _envelope(ledger, window=None, sources=sources).record(Result(status="evaluated"))


def test_a_refusal_has_no_values_and_names_which_kind_of_empty_it_is(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    kinded = _evidence(
        ledger,
        _envelope(ledger).unevaluable("missing_input", "never captured", "not_captured"),
    )
    assert kinded.result.status == "unevaluable" and kinded.result.reason == "missing_input"
    assert kinded.result.detail == "never captured" and kinded.result.residual is None
    assert kinded.values == {} and kinded.quality.n_observations == 0
    assert kinded.labels == {"kind": "base", "empty_kind": "not_captured"}
    # A tool that does not say which kind of empty leaves the label off, as it always did.
    plain = _evidence(
        ledger, _envelope(ledger, subject="plain").unevaluable("refused", "too few pairs")
    )
    assert "empty_kind" not in plain.labels
    extra = _evidence(
        ledger,
        _envelope(ledger, subject="extra").unevaluable(
            "refused", "named", "refused", extra={"refusal": "wrong_program"}
        ),
    )
    assert extra.labels == {"kind": "base", "refusal": "wrong_program", "empty_kind": "refused"}


def test_a_derived_envelope_leaves_the_base_alone(tmp_path: Path) -> None:
    ledger = _ledger(tmp_path)
    base = _envelope(ledger)
    derived = dataclasses.replace(base, inputs={**base.inputs, "pairs": "c" * 64}, flags=())
    assert base.inputs == {"session_files": "b" * 64} and base.flags == ("flag",)
    with pytest.raises(dataclasses.FrozenInstanceError):
        base.subject = "changed"  # type: ignore[misc]
    stored = _evidence(ledger, _evaluated(derived))
    assert set(stored.input_hashes) == {"session_files", "pairs"}


# -- the producing code is part of the record's version ---------------------------------


@pytest.mark.parametrize("module", MINTERS, ids=lambda m: m.__name__.rsplit(".", 1)[1])
def test_every_minters_code_version_covers_the_envelope(module: object) -> None:
    """The envelope shapes every record, so changing it must change their ``code_version``
    (the hash of the producing modules' source): the old ``_Minter`` was inside the hashed
    module, and moving it out must not leave its source unhashed."""
    source = Path(module.__file__).read_text()  # type: ignore[attr-defined]
    calls = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "code_version"
    ]
    assert calls, "a minter states its code_version"
    for call in calls:
        assert any(isinstance(a, ast.Name) and a.id == "envelope_module" for a in call.args)


# -- the old private names are the new ones ---------------------------------------------


def test_the_droop_arithmetic_keeps_its_old_names_for_the_tests_that_use_them() -> None:
    assert delivery_evidence._median_se is fuel_pressure_droop.median_se
    assert delivery_evidence._non_overlapping is fuel_pressure_droop.non_overlapping
    assert delivery_evidence.CLOSED_LOOP_STATUS is fuel_pressure_droop.CLOSED_LOOP_STATUS
    assert not hasattr(delivery_evidence, "_long")
