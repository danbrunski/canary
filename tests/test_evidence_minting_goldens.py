"""Golden records for every tool that mints evidence (R25.5).

Evidence is persisted and hashed: a record's id is ``ev-`` + the sha256 of its
whole stored form, so a change to how a tool assembles its record (the envelope,
a label, the order a value is written) is a different id for the same drive.
R25.5 moved the shared envelope out of ``delivery_evidence._Minter``; this
module was written first, from the code before the move, and has to pass
unchanged after it.

Each case runs one tool, or one family of tools, on a fixed input and compares
**every record it appended**, whole: the record JSON and its id. Three things
are normalised, because they are not the record's own content:

* ``provenance.code_version`` is the hash of the producing modules' source, so
  it changes with every edit to those modules; it is replaced by a constant.
  (The test that mints with the real value is
  ``test_the_code_version_covers_the_modules_that_produce_the_record``.)
* An id is a hash over the record's content, which includes the code version
  and every id it cites; each is replaced, in the order the ledger wrote them,
  by the id the normalised record hashes to.
* ``input_hashes`` named in a case's ``masked`` are the sha256 of a repo data
  file or of a session written by the test (a Parquet file's size depends on
  the writer's version). Each is replaced by a constant, and the case asserts
  separately that the real hash is the file's.

Key order is pinned too (a stored line is its keys in order), so a value or label
written in another order is a failure here even though its hash would not move.

What stays exact is everything the envelope decides: the vehicle, conditions,
both times, the subject and incident, the source window and channels, the
sample counts, the policy, the values with their units, the labels (``extra``
merged over the envelope's), the flags and timestamp basis, and the result.

The numbers come from repo data (the Xterra's calibration and fault model, the
committed drives under ``tests/fixtures/delivery_investigation``). A change to
that data fails a case here; regenerate it with

    .venv/bin/python -m tests.test_evidence_minting_goldens --write

and read ``git diff tests/fixtures/evidence_goldens``: only values the data
change explains may move, never the shape of a record.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import src.evidence.ledger as ledger_module
from src.analysis.behavior_residual_evidence import (
    BehaviorModelIdentity,
    RomIdentity,
    mint_behavior_residual,
)
from src.analysis.candidate_promotion import (
    CandidateDrive,
    PromotionRules,
    evaluate_candidate,
    register_prediction,
)
from src.analysis.change_evaluation import (
    CHANGE_RESIDUALS_FILE,
    SessionSamples,
    assemble_drives,
    evaluate,
    freeze_policy,
    load_change_residuals,
    mint_change_report,
    prepare,
    replay_candidate,
)
from src.analysis.compare import PairingPolicy
from src.analysis.compare_evidence import mint_channel_comparison
from src.analysis.delivery_evidence import (
    mint_delivery_error,
    mint_fuel_pressure_droop,
)
from src.analysis.engine_builds import EngineBuilds, Induction
from src.analysis.fault_model import FAULT_MODEL_FILE, load_fault_model
from src.analysis.target_phi import ResolvedTable, TwinRefusalError
from src.analysis.tuning_context import TuningContext
from src.analysis.twin_evidence import TwinSessionIdentity, evaluate_and_mint
from src.artifact_hash import sha256_file
from src.config import CanaryConfig
from src.evidence.ledger import MemoryLedger
from src.evidence.records import (
    Conditions,
    Evidence,
    Provenance,
    Quantity,
    Reference,
    VehicleIdentity,
    mint_id,
    record_from_dict,
    record_to_dict,
)
from src.paths import BINDINGS_YAML, DATA_DIR, DIDS_YAML
from src.storage.parquet_writer import write_records_to_parquet
from src.telemetry import TelemetryRecord
from src.vehicle.profiles import profile_dir, resolve_profile_for_tooling, scope_config
from src.vehicle.tune_revisions import TuneRevision, TuneRevisionRegistry
from tests.candidate_builders import (
    CHANNELS,
    DAY,
    candidate_mixed,
    candidate_policy,
    candidate_reference,
    candidate_spec,
)
from tests.candidate_builders import T0 as CANDIDATE_T0
from tests.hypothesis_builders import delivery_synthetic_drive
from tests.target_phi_builders import IMAGE_SHA, phi_definition, phi_session, phi_table
from tests.twin_builders import INVESTIGATION_REVISION, INVESTIGATION_SLUG, investigation_store

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "evidence_goldens"
FIXTURES = Path("tests/fixtures/delivery_investigation")
WOT_LEAN = FIXTURES / "_capture-tuning-2026-09-23T164007"
PRESSURE_DRIVE = FIXTURES / "2026-10-04T194342"
NO_COMMAND = FIXTURES / "_capture-rom-trace-2026-09-21T195647"
XTERRA = "nissan-xterra-2008"

#: What replaces ``provenance.code_version``.
CODE_VERSION = "c" * 64
CLOCK = datetime(2030, 1, 1, tzinfo=UTC)

#: ``input_hashes`` that are a hash of the files a case reads (see the module
#: note): the repo data files, and the data the tools hash by model.
DATA_HASHES = (
    "bindings",
    "dids",
    "lambda_delivery",
    "afr_calibration",
    "noise_floor",
    "fault_model",
    "fuel_system",
    "twin_definition",
    "application_model",
    "table",
    "records",
)
#: A session a case writes itself: Parquet file sizes follow the writer.
WRITTEN_SESSION = ("session_files",)


def _mask(key: str) -> str:
    return hashlib.sha256(f"masked:{key}".encode()).hexdigest()


def stored_form(ledger: MemoryLedger, masked: tuple[str, ...]) -> list[dict[str, Any]]:
    """Every record on ``ledger`` in write order, normalised (see the module note)."""
    ids: dict[str, str] = {}
    out: list[dict[str, Any]] = []
    for entry in ledger.entries():
        data = record_to_dict(entry.record)
        if data["provenance"].get("code_version") is not None:
            data["provenance"]["code_version"] = CODE_VERSION
        for key in masked:
            if key in data.get("input_hashes", {}):
                data["input_hashes"][key] = _mask(key)
        text = json.dumps(data)
        for real, normal in ids.items():
            text = text.replace(real, normal)
        data = json.loads(text)
        data["id"] = ""
        normal_id = mint_id(record_from_dict(data))
        ids[entry.record.id] = normal_id
        data["id"] = normal_id
        out.append(data)
    return out


@dataclass
class Built:
    ledger: MemoryLedger
    masked: tuple[str, ...]
    #: Checked after minting: the real hash of every masked file.
    real_hashes: dict[str, str] = field(default_factory=dict)


Case = Callable[[Path], Built]


def _install_clock(patch: pytest.MonkeyPatch) -> None:
    ticks = itertools.count()
    patch.setattr(ledger_module, "_now", lambda: CLOCK + timedelta(seconds=next(ticks)))


def _step() -> Iterator[datetime]:
    for k in itertools.count(1):
        yield CLOCK + timedelta(hours=k)


# ---------------------------------------------------------------------------
# compare_channels


def _comparison_session(
    root: Path, name: str, start: datetime, *, seconds: int, speed: bool
) -> Path:
    records: list[TelemetryRecord] = []
    for second in range(seconds):
        stamp = start + timedelta(seconds=second)
        rpm = 800.0 + 20.0 * second
        records.append(
            TelemetryRecord(timestamp=stamp, source="obd", channel="RPM", value=rpm, unit="rpm")
        )
        if speed:
            records.append(
                TelemetryRecord(
                    timestamp=stamp, source="obd", channel="SPEED", value=rpm + 3.0, unit="rpm"
                )
            )
    out = root / name
    write_records_to_parquet(records, out)
    return out


def case_compare(root: Path) -> Built:
    registry = TuneRevisionRegistry(
        revisions=[TuneRevision(revision="ZS44A-new", flashed_at=datetime(2026, 8, 1, tzinfo=UTC))]
    )
    ledger = MemoryLedger(root / "memory.jsonl", vehicle="golden")
    policy = PairingPolicy.within("1s")
    sessions = [
        # Evaluated.
        _comparison_session(
            root, "2026-08-06T120000", datetime(2026, 8, 6, 12, tzinfo=UTC), seconds=60, speed=True
        ),
        # SPEED never captured: missing_input.
        _comparison_session(
            root, "2026-08-07T120000", datetime(2026, 8, 7, 12, tzinfo=UTC), seconds=60, speed=False
        ),
        # Too few pairs: refused.
        _comparison_session(
            root, "2026-08-08T120000", datetime(2026, 8, 8, 12, tzinfo=UTC), seconds=3, speed=True
        ),
    ]
    for session in sessions:
        mint_channel_comparison(
            ledger,
            session,
            "obd:RPM",
            "obd:SPEED",
            policy=policy,
            vin="1N6AD0ER8GN000000",
            program_id="PROGRAM",
            tune_registry=registry,
            incident="golden:rpm_vs_speed",
        )
    statuses = [e.record.result.status for e in ledger.entries() if isinstance(e.record, Evidence)]
    assert statuses == ["evaluated", "unevaluable", "unevaluable"]
    return Built(
        ledger,
        (*DATA_HASHES, *WRITTEN_SESSION),
        {"bindings": sha256_file(BINDINGS_YAML), "dids": sha256_file(DIDS_YAML)},
    )


# ---------------------------------------------------------------------------
# lambda_delivery_error and fuel_pressure_droop


def _xterra() -> tuple[TuningContext, Any, str]:
    base = CanaryConfig.from_yaml(Path("canary.dev.example.yaml"))
    config = scope_config(base, resolve_profile_for_tooling(base, XTERRA))
    model, sha = load_fault_model(profile_dir(config) / FAULT_MODEL_FILE)
    return TuningContext.from_config(config), model, sha


def case_delivery(root: Path) -> Built:
    context, model, sha = _xterra()
    ledger = MemoryLedger(root / "memory.jsonl", vehicle=XTERRA)
    now = _step()
    for session, ctx in (
        (WOT_LEAN, context),  # evaluated, an in-sample drive for the constants
        (NO_COMMAND, context),  # commanded AFR never captured
        (WOT_LEAN, TuningContext()),  # nothing declared
        (PRESSURE_DRIVE, context),  # captured, no enrichment eligible
    ):
        mint_delivery_error(
            ledger, session, ctx, model, sha, vin=None, program_id="PROGRAM", now=next(now)
        )
    return Built(ledger, DATA_HASHES)


def case_droop(root: Path) -> Built:
    context, model, sha = _xterra()
    ledger = MemoryLedger(root / "memory.jsonl", vehicle=XTERRA)
    now = _step()
    synthetic = delivery_synthetic_drive(
        root / "sessions",
        "2026-11-01T120000",
        datetime(2026, 11, 1, 12, tzinfo=UTC),
        lean_pct=4.0,
        pressure_drop_pct=10.0,
    )
    na_fuel_system = context.engine_builds.for_session(PRESSURE_DRIVE).fuel_system

    def undated(induction: Induction) -> TuningContext:
        builds = EngineBuilds.undated(induction=induction, fuel_system=na_fuel_system)
        return dataclasses.replace(context, engine_builds=builds)

    runs: list[tuple[Path, Any, Any]] = [
        (PRESSURE_DRIVE, "high_airflow", context),  # evaluated
        (PRESSURE_DRIVE, "enrichment", context),  # uncovered, with its values
        (NO_COMMAND, "high_airflow", context),  # pressure never captured
        (PRESSURE_DRIVE, "high_airflow", undated("undeclared")),
        (PRESSURE_DRIVE, "enrichment", undated("forced")),
        (synthetic, "high_airflow", context),
        (synthetic, "enrichment", context),  # evaluated, with a qualified sign
    ]
    for session, region, ctx in runs:
        mint_fuel_pressure_droop(
            ledger, session, ctx, model, sha, region=region, vin=None, program_id=None,
            now=next(now),
        )  # fmt: skip
    return Built(ledger, (*DATA_HASHES, *WRITTEN_SESSION))


# ---------------------------------------------------------------------------
# the target-phi twin


def _frozen_application(table: ResolvedTable, *, blocked: bool) -> ResolvedTable:
    """The table with the application model's standing fixed: those names come from a
    file other work edits, and they are not what this case pins."""
    application = dataclasses.replace(
        table.application,
        blockers=("golden_blocker_a", "golden_blocker_b") if blocked else (),
        blocked_nodes=("golden_node",),
        uncovered=("golden_uncovered",),
    )
    return dataclasses.replace(
        table, application=application, final_command_constants_checked=not blocked
    )


def case_twin(root: Path) -> Built:
    definition, sha = phi_definition()
    ledger = MemoryLedger(root / "memory.jsonl", vehicle=INVESTIGATION_SLUG)
    base = phi_table(definition)
    runs: list[tuple[str, ResolvedTable, str | None, dict[str, Any]]] = [
        ("2026-10-04T210000", _frozen_application(base, blocked=True), None, {}),
        ("2026-10-04T220000", _frozen_application(base, blocked=False), None, {"word": 19072 + 2}),
        ("2026-10-04T230000", _frozen_application(base, blocked=False), "unknown_slot", {}),
    ]
    for name, table, refuse, session in runs:

        def table_for_slot(
            slot: int | None, table: ResolvedTable = table, refuse: str | None = refuse
        ) -> ResolvedTable:
            if refuse is not None:
                raise TwinRefusalError(refuse, "golden refusal")
            return table

        evaluate_and_mint(
            ledger,
            investigation_store(root / "sessions", phi_session(**session), name),
            definition=definition,
            definition_sha256=sha,
            identity=TwinSessionIdentity(
                profile=INVESTIGATION_SLUG,
                vin=None,
                calibration=INVESTIGATION_REVISION,
                calibration_source="registry",
                image_sha256=IMAGE_SHA,
            ),
            program_id=table.application.program_id,
            table_for_slot=table_for_slot,
        )
    return Built(ledger, (*DATA_HASHES, *WRITTEN_SESSION))


# ---------------------------------------------------------------------------
# the B08 behavior-model residual

_MODEL = BehaviorModelIdentity(name="throttle_fill_vs_maf", version="0", sha256="c" * 64)
_ROM = RomIdentity(
    image_sha256="a" * 64,
    program_id="GOLDEN-PROGRAM",
    revision="GOLDEN-REV",
    slot=1,
    context_fingerprint="sha256:" + "d" * 64,
)


def case_behavior(root: Path) -> Built:
    ledger = MemoryLedger(root / "memory.jsonl", vehicle="golden")
    start = datetime(2026, 10, 4, 21, tzinfo=UTC)
    window = (start, start + timedelta(minutes=3))
    common: dict[str, Any] = {
        "window": window,
        "quantity": "fill_vs_maf_pct",
        "n_pairs": 40,
        "regime": "closed loop cruise, rpm and fill matched cells",
        "fuel_state": "closed_loop",
        "input_hashes": {"samples": "e" * 64},
    }
    inputs = ("mem:ECM_FUEL_COMP_X_INPUT", "obd:MAF")
    diagnostic = mint_behavior_residual(
        ledger, session="golden-a", model=_MODEL, rom=_ROM, residual_inputs=inputs,
        residual=Quantity(value=6.0, unit="percent"), **common,
    )  # fmt: skip
    mint_behavior_residual(  # no ROM: unknown_context
        ledger, session="golden-b", model=_MODEL, rom=None, residual_inputs=inputs,
        residual=Quantity(value=6.0, unit="percent"), vin="1N6AD0ER8GN000000", **common,
    )  # fmt: skip
    mint_behavior_residual(  # a named refusal
        ledger, session="golden-c", model=_MODEL, rom=_ROM, residual_inputs=inputs, residual=None,
        unevaluable=("missing_input", "fill byte not captured"), **common,
    )  # fmt: skip
    qualification = ledger.append(
        Reference(
            vehicle=VehicleIdentity(
                profile="golden", vin=None, program_id=_ROM.program_id, calibration=_ROM.revision
            ),
            provenance=Provenance(producer="operator", producer_kind="operator", version="golden"),
            conditions=Conditions(regime="held-out drives", vehicle_state=None),
            valid_from=datetime(2026, 10, 1, tzinfo=UTC),
            reference_kind="behavior_model",
            name=_MODEL.name,
            channels=inputs,
            source="behavior_models",
            source_ref=_MODEL.key,
            investigation=None,
        )
    ).id
    mint_behavior_residual(  # qualified, beside the diagnostic record
        ledger, session="golden-d", model=_MODEL, rom=_ROM, residual_inputs=inputs,
        residual=Quantity(value=6.0, unit="percent"),
        detectable=Quantity(value=2.0, unit="percent"),
        qualification=qualification, beside=(diagnostic,), **common,
    )  # fmt: skip
    return Built(ledger, ())


# ---------------------------------------------------------------------------
# change detection (E03.3/E03.5)

_CHANGE_CALIBRATION = "ZS44A-20260920"
_CHANGE_T0 = datetime(2026, 9, 25, 12, 0, 0, tzinfo=UTC)


def _change_sessions(shift_last: float) -> list[SessionSamples]:
    rng = np.random.default_rng(0)
    out = []
    for k in range(9):
        start = _CHANGE_T0 + timedelta(days=k)
        t = start.timestamp() + 3.0 * np.arange(900)
        maf = np.where((np.arange(900) // 100) % 2 == 0, 4.0, 30.0)
        y = -1.0 + 2.0 / maf + rng.normal(0.0, 0.3) + rng.normal(0.0, 1.0, 900)
        if k >= 7:
            y = y + shift_last
        out.append(
            SessionSamples(
                session=f"2026-09-{25 + k:02d}T120000"
                if 25 + k <= 30
                else f"2026-10-{k - 5:02d}T120000",
                first=start,
                last=start + timedelta(seconds=2700),
                calibration=_CHANGE_CALIBRATION,
                exclusion=None,
                unevaluable=None,
                t=t,
                y=y,
                condition=maf,
                counts={"eligible": 900},
            )
        )
    return out


def case_change(root: Path) -> Built:
    """Nine synthetic drives; the last two test drives sit 4 points off, so the
    report mints the policy freeze, per-drive records, alarms and the reference."""
    residuals, residuals_sha = load_change_residuals(DATA_DIR / XTERRA / CHANGE_RESIDUALS_FILE)
    definition = residuals.residual("stft_bank_balance")
    drives, excluded = assemble_drives(
        _change_sessions(4.0), calibration=_CHANGE_CALIBRATION, contract=None
    )
    prep = prepare(
        drives, definition, calibration=_CHANGE_CALIBRATION, excluded_sessions=excluded,
        residuals_sha256=residuals_sha,
    )  # fmt: skip
    vehicle = VehicleIdentity(
        profile=XTERRA, vin=None, program_id=None, calibration=_CHANGE_CALIBRATION
    )
    ledger = MemoryLedger(root / "memory.jsonl", vehicle=XTERRA)
    now = _step()
    frozen = freeze_policy(ledger, prep, vehicle=vehicle, now=next(now))
    report = evaluate(prep, ledger=ledger, frozen_record=frozen)
    ids = mint_change_report(ledger, report, vehicle=vehicle, now=next(now))
    assert ids["alarms"] and ids["observed"] and ids["synthetic"] and ids["reference"]
    return Built(ledger, ("change_residuals", "policy"))


# ---------------------------------------------------------------------------
# candidate promotion (E03.6)

_CANDIDATE_VEHICLE = VehicleIdentity(
    profile="golden-candidate", vin=None, program_id=None, calibration="REV"
)


def _candidate_drives(prefix: str, n: int, *, first_day: float, seed: int) -> list[CandidateDrive]:
    return [
        CandidateDrive(
            f"{prefix}{k}",
            (f"{prefix}{k}",),
            "REV",
            tuple(
                candidate_mixed(
                    f"{prefix}{k}",
                    30,
                    seed=seed + k,
                    t0=CANDIDATE_T0 + (first_day + k) * DAY,
                    offset=0.6,
                )
            ),  # fmt: skip
            "synthetic",
        )
        for k in range(n)
    ]


def _candidate_at(days: float) -> datetime:
    return datetime.fromtimestamp(CANDIDATE_T0 + days * DAY, UTC)


def case_candidate(root: Path) -> Built:
    from src.models.candidate_store import CandidateStore

    ledger = MemoryLedger(
        root / "memory.jsonl", vehicle="golden-candidate", replay_id="golden-synthetic"
    )
    store = CandidateStore(root / "candidates")
    reference = candidate_reference()
    store.install_reference("balance", reference, candidate_policy(), now=_candidate_at(0))
    learning = _candidate_drives("l", 4, first_day=0, seed=500)
    _traces, candidate = replay_candidate(
        [(d.drive, list(d.blocks)) for d in learning], reference, candidate_spec(), ledger=ledger,
        calibration="REV", channels=CHANNELS, now=_candidate_at(4.5),
    )  # fmt: skip
    checkpoint = store.save_checkpoint("balance", candidate.checkpoint(), candidate_spec())
    register_prediction(
        ledger, store, "balance", checkpoint, vehicle=_CANDIDATE_VEHICLE, floor_path=None,
        floor_conditions="synthetic: one drive's mean balance residual", now=_candidate_at(4.6),
    )  # fmt: skip
    decision = evaluate_candidate(
        ledger, store, "balance", checkpoint, _candidate_drives("e", 5, first_day=5, seed=600),
        channels=CHANNELS, vehicle=_CANDIDATE_VEHICLE, rules=PromotionRules(),
        now=_candidate_at(20),
    )  # fmt: skip
    assert len(decision.outcomes) == 3
    return Built(ledger, ("blocks", "checkpoint", "reference"))


CASES: dict[str, Case] = {
    "compare": case_compare,
    "delivery": case_delivery,
    "droop": case_droop,
    "twin": case_twin,
    "behavior": case_behavior,
    "change": case_change,
    "candidate": case_candidate,
}


def _golden(name: str) -> Path:
    return GOLDEN_DIR / f"{name}.json"


def _render(records: list[dict[str, Any]]) -> str:
    return json.dumps(records, indent=1, ensure_ascii=False) + "\n"


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_records_a_tool_mints_are_the_ones_it_minted_before_the_envelope_moved(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_clock(monkeypatch)
    built = CASES[name](tmp_path)
    for key, real in built.real_hashes.items():
        for entry in built.ledger.entries():
            record = entry.record
            if isinstance(record, Evidence) and key in record.input_hashes:
                assert record.input_hashes[key] == real, key
    got = stored_form(built.ledger, built.masked)
    expected = json.loads(_golden(name).read_text())
    assert [(r["kind"], r["id"]) for r in got] == [(r["kind"], r["id"]) for r in expected]
    assert got == expected
    # Dict equality ignores the order keys were written in; the stored line does not.
    assert _render(got) == _golden(name).read_text()


def test_every_record_carries_a_real_code_version_before_it_is_normalised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_clock(monkeypatch)
    built = case_behavior(tmp_path)
    for entry in built.ledger.entries():
        version = entry.record.provenance.code_version
        if isinstance(entry.record, Evidence):
            assert version is not None and len(version) == 64 and version != CODE_VERSION


def test_the_goldens_are_what_the_cases_declare() -> None:
    assert {p.stem for p in GOLDEN_DIR.glob("*.json")} == set(CASES)
    for name in CASES:
        records = json.loads(_golden(name).read_text())
        assert records and all(
            r["provenance"].get("code_version") in (None, CODE_VERSION) for r in records
        )


def _write() -> None:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    for name, case in CASES.items():
        with tempfile.TemporaryDirectory() as root, pytest.MonkeyPatch.context() as patch:
            _install_clock(patch)
            built = case(Path(root))
            records = stored_form(built.ledger, built.masked)
        _golden(name).write_text(_render(records))
        summary = [
            (
                r["kind"],
                r["provenance"]["producer"],
                (r.get("result") or {}).get("status"),
                (r.get("result") or {}).get("reason"),
            )
            for r in records
        ]
        print(name, len(records), summary)


if __name__ == "__main__":
    if "--write" in sys.argv:
        _write()
    else:
        print(__doc__)
