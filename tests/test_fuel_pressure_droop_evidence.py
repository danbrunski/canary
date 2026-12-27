"""Fuel-pressure droop evidence: the pressure across the injector, its
refusals and its standard error (M01.14).

``mint_fuel_pressure_droop`` forms the injector's flow loss from the pressure
across it, as the vehicle's fuel-system declaration says to (regulator, rail
sensor reference, injector-model compensation, manifold source). Every record
states what its manifold pressure was; a profile that does not say whether the
engine can boost, or declares no fuel system, is refused; a forced-induction
profile is refused without a manifold-pressure channel and evaluated with one.
The standard error is checked against a Monte Carlo of the case that made it
wrong: overlapping windows.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
import pytest

import src.analysis.delivery_evidence as delivery_evidence
from src.analysis.delivery_evidence import (
    DROOP_LIMITATIONS,
    DROOP_TOOL_VERSION,
    MANIFOLD_PRESSURE_SPECS,
    _median_se,
    _non_overlapping,
    mint_fuel_pressure_droop,
)
from src.analysis.engine_builds import EngineBuilds, Induction
from src.analysis.fault_model import FAULT_MODEL_FILE, FaultModel, load_fault_model
from src.analysis.fuel_system import (
    FUEL_SYSTEM_FILE,
    FuelSystemByBuild,
    FuelSystemFacts,
    load_fuel_system,
)
from src.analysis.sim_contract import load_contract
from src.analysis.tuning_context import TuningContext
from src.config import CanaryConfig, ProfilesConfig
from src.evidence import Evidence, MemoryLedger
from src.signals.series import window_means
from src.vehicle.profiles import profile_dir, resolve_profile_for_tooling, scope_config
from src.vehicle.profiles.model import read_registry_file
from tests.hypothesis_builders import delivery_synthetic_drive

FIXTURES = Path("tests/fixtures/delivery_investigation")
PRESSURE_DRIVE = FIXTURES / "2026-10-04T194342"
NO_COMMAND = FIXTURES / "_capture-rom-trace-2026-09-21T195647"
PROFILE = "nissan-xterra-2008"
NOW = datetime(2026, 11, 13, tzinfo=UTC)


@pytest.fixture(scope="module")
def xterra() -> tuple[TuningContext, FaultModel, str]:
    base = CanaryConfig.from_yaml(Path("canary.dev.example.yaml"))
    config = scope_config(base, resolve_profile_for_tooling(base, PROFILE))
    model, sha = load_fault_model(profile_dir(config) / FAULT_MODEL_FILE)
    return TuningContext.from_config(config), model, sha


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[MemoryLedger]:
    yield MemoryLedger(tmp_path / "memory.jsonl", vehicle=PROFILE)


def _mint(
    ledger: MemoryLedger,
    xterra: tuple[TuningContext, FaultModel, str],
    session: Path = PRESSURE_DRIVE,
    *,
    region: delivery_evidence.DroopRegion = "high_airflow",
    induction: Induction | None = None,
    fuel_system: FuelSystemFacts | None | Literal["keep"] = "keep",
) -> Evidence:
    """``induction`` / ``fuel_system`` judge the session by an undated
    declaration instead of the Xterra's dated builds."""
    context, model, sha = xterra
    if induction is not None or fuel_system != "keep":
        context = dataclasses.replace(
            context,
            engine_builds=EngineBuilds.undated(
                induction="naturally_aspirated" if induction is None else induction,
                fuel_system=_na_fuel_system(xterra) if fuel_system == "keep" else fuel_system,
            ),
        )
    evidence_id = mint_fuel_pressure_droop(
        ledger, session, context, model, sha, region=region, vin=None, program_id=None, now=NOW
    )
    record = ledger.resolve_evidence(evidence_id).record
    assert isinstance(record, Evidence)
    return record


def _na_fuel_system(xterra: tuple[TuningContext, FaultModel, str]) -> FuelSystemFacts:
    declared = xterra[0].engine_builds.for_session(PRESSURE_DRIVE).fuel_system
    assert declared is not None
    return declared


def test_the_profile_states_the_engine_of_the_build_in_service(
    xterra: tuple[TuningContext, FaultModel, str],
) -> None:
    profiles = {p.slug: p for p in read_registry_file(ProfilesConfig().registry_path)}
    contract, _ = load_contract(Path("data") / PROFILE)
    now = [c for c in contract.hardware_configurations if c.in_service_until is None]
    declared = load_fuel_system(Path("data") / PROFILE / FUEL_SYSTEM_FILE)
    assert isinstance(declared, FuelSystemByBuild) and len(now) == 1
    current = [b for b in declared.builds if now[0].id in b.hardware_configurations]
    assert [b.induction for b in current] == ["forced"]
    # The undated parameter and the build in service must not disagree.
    assert profiles[PROFILE].parameters.induction == current[0].induction
    # Another operator's truck: its owner has not said, so it is not assumed.
    assert profiles["nissan-xterra-2013"].parameters.induction == "undeclared"
    assert xterra[0].engine_builds.dated
    assert TuningContext().engine_builds.for_session(PRESSURE_DRIVE).induction == "undeclared"


def test_every_droop_record_states_its_fuel_system_and_manifold_pressure(
    ledger: MemoryLedger, xterra: tuple[TuningContext, FaultModel, str]
) -> None:
    assert DROOP_TOOL_VERSION == "5"
    evaluated = _mint(ledger, xterra)
    uncovered = _mint(ledger, xterra, region="enrichment")
    missing = _mint(ledger, xterra, NO_COMMAND)
    assert evaluated.result.status == "evaluated"
    assert uncovered.result.reason == "uncovered"
    assert missing.result.reason == "missing_input"
    for record in (evaluated, uncovered, missing):
        assert record.labels["limitations"] == DROOP_LIMITATIONS["ambient_upper_bound"]
        assert record.labels["induction"] == "naturally_aspirated"
        assert record.labels["hardware_configuration"] == "na_stock_injectors_2026_10"
        assert record.labels["fuel_system"] == (
            "regulator returnless; rail sensor reads against ambient; injector model "
            "compensates vacuum; manifold pressure ambient_upper_bound"
        )
        assert "manifold_pressure_spec" not in record.labels
    assert "upper bound" in DROOP_LIMITATIONS["ambient_upper_bound"]
    # At ambient manifold the flow loss is the gauge ratio's, bit for bit.
    values = evaluated.values
    ratio = 1.0 - values["droop"].value / 100.0
    assert values["implied_fuel_flow_change"].value == pytest.approx(
        -100.0 * (1.0 - np.sqrt(ratio)), abs=1e-12
    )


def test_the_dev_xterra_declares_a_returnless_rail_and_a_vacuum_only_injector_model(
    xterra: tuple[TuningContext, FaultModel, str],
) -> None:
    fuel_system = _na_fuel_system(xterra)
    assert fuel_system.regulator == "returnless"
    assert fuel_system.rail_sensor_reference == "ambient"
    assert fuel_system.injector_model_compensates == "vacuum"
    assert fuel_system.manifold_pressure.source == "ambient_upper_bound"
    assert TuningContext().engine_builds.for_session(PRESSURE_DRIVE).fuel_system is None


def test_an_undeclared_induction_is_refused_before_anything_is_read(
    ledger: MemoryLedger, xterra: tuple[TuningContext, FaultModel, str]
) -> None:
    record = _mint(ledger, xterra, induction="undeclared")
    assert record.result.status == "unevaluable"
    assert record.result.reason == "unknown_context"
    assert record.labels["empty_kind"] == "not_declared"
    assert "declares no induction" in (record.result.detail or "")
    assert record.labels["limitations"] == DROOP_LIMITATIONS["ambient_upper_bound"]


def test_an_undeclared_fuel_system_is_refused_before_anything_is_read(
    ledger: MemoryLedger, xterra: tuple[TuningContext, FaultModel, str]
) -> None:
    record = _mint(ledger, xterra, fuel_system=None)
    assert record.result.status == "unevaluable"
    assert record.result.reason == "unknown_context"
    assert record.labels["empty_kind"] == "not_declared"
    assert "declares no fuel system" in (record.result.detail or "")
    assert record.labels["fuel_system"] == "undeclared"
    assert record.labels["limitations"] == DROOP_LIMITATIONS["undeclared"]


def _recorded(xterra: tuple[TuningContext, FaultModel, str]) -> FuelSystemFacts:
    declared = _na_fuel_system(xterra)
    manifold = declared.manifold_pressure.model_copy(
        update={"source": "recorded", "baro_max_age_s": 10.0}
    )
    return declared.model_copy(update={"manifold_pressure": manifold})


def test_forced_induction_without_a_manifold_pressure_is_refused_by_name(
    ledger: MemoryLedger, xterra: tuple[TuningContext, FaultModel, str]
) -> None:
    # The 2026-10-04 drive is the NA truck: no MAP channel was recorded.
    regions: tuple[delivery_evidence.DroopRegion, ...] = ("high_airflow", "enrichment")
    for region in regions:
        # Ambient is no bound under boost, whatever the session recorded.
        record = _mint(ledger, xterra, region=region, induction="forced")
        assert record.result.status == "unevaluable" and record.result.reason == "refused"
        detail = record.result.detail or ""
        assert detail.startswith("forced_induction_without_manifold_pressure")
        assert "ambient_upper_bound" in detail
        assert record.labels["induction"] == "forced"
        # A recorded source, on a session with no manifold channel.
        record = _mint(
            ledger, xterra, region=region, induction="forced", fuel_system=_recorded(xterra)
        )
        detail = record.result.detail or ""
        assert detail.startswith("forced_induction_without_manifold_pressure")
        assert all(spec in detail for spec in MANIFOLD_PRESSURE_SPECS)
        assert record.labels["limitations"] == DROOP_LIMITATIONS["recorded"]


def _renamed(root: Path, name: str) -> Path:
    """The boosted-era stand-in: the synthetic drive, named and stamped at ``name``."""
    start = datetime.strptime(name[-17:], "%Y-%m-%dT%H%M%S").replace(tzinfo=UTC)
    return delivery_synthetic_drive(root, name, start, lean_pct=4.0, pressure_drop_pct=10.0)


def test_a_supercharged_session_is_refused_with_no_caller_saying_so(
    ledger: MemoryLedger, xterra: tuple[TuningContext, FaultModel, str], tmp_path: Path
) -> None:
    """SYNTHETIC drive, the Xterra's own declarations: the same drive reads a
    flow loss on the engine before the supercharger and is refused on the one after,
    by its date alone. A manifold channel lifts the refusal."""
    before = _mint(ledger, xterra, _renamed(tmp_path, "2026-11-01T120000"), region="enrichment")
    assert before.result.status == "evaluated"
    assert before.labels["hardware_configuration"] == "na_stock_injectors_aeromotive_pump_2026_10"
    boosted = _renamed(tmp_path, "_capture-tuning-2026-12-27T120000")
    regions: tuple[delivery_evidence.DroopRegion, ...] = ("high_airflow", "enrichment")
    for region in regions:
        after = _mint(ledger, xterra, boosted, region=region)
        assert after.result.status == "unevaluable" and after.result.reason == "refused"
        assert after.result.detail.startswith(
            "forced_induction_without_manifold_pressure: hardware configuration "
            "supercharged_2026_12 declares induction forced"
        )
        assert after.labels["induction"] == "forced"
        assert after.labels["hardware_configuration"] == "supercharged_2026_12"
        assert after.labels["limitations"] == DROOP_LIMITATIONS["recorded"]
    _with_manifold(boosted, boost_kpa=38.0)
    measured = _mint(ledger, xterra, boosted, region="enrichment")
    assert measured.result.status == "evaluated", measured.result.detail
    assert measured.values["manifold_uncompensated"].value == pytest.approx(38.0)


def test_a_session_whose_engine_is_not_known_is_refused_by_name(
    ledger: MemoryLedger, xterra: tuple[TuningContext, FaultModel, str], tmp_path: Path
) -> None:
    record = _mint(ledger, xterra, _renamed(tmp_path, "2026-12-10T120000"))
    assert record.result.status == "unevaluable"
    assert record.result.reason == "unknown_context"
    assert record.result.detail.startswith("engine_build_changeover")
    assert record.labels["induction"] == record.labels["fuel_system"] == "unresolved"
    assert record.labels["limitations"] == DROOP_LIMITATIONS["unresolved"]
    assert "hardware_configuration" not in record.labels
    assert not record.values
    # With no date at all there is no window either, so no record is minted
    # (``session_window``); ``EngineBuilds.for_session`` refuses it as
    # session_date_unresolved (tests/test_engine_builds.py).
    nameless = tmp_path / "bench-notes"
    nameless.mkdir()
    with pytest.raises(ValueError, match="needs the window it rests on"):
        _mint(ledger, xterra, nameless)


def _with_manifold(session: Path, *, boost_kpa: float, baro_kpa: float = 80.0) -> Path:
    """SYNTHETIC: add Mode 01 MAP and baro to a :func:`delivery_synthetic_drive`
    session, on its own rounds: ``boost_kpa`` over baro at WOT (open loop, phi
    1.17), 35 kPa at idle and 55 kPa at cruise."""
    path = session / "telemetry-00000.parquet"
    frame = pd.read_parquet(path)
    rows = frame[(frame["channel"] == "FUEL_STATUS")].copy()
    phi = frame[frame["channel"] == "COMMANDED_EQUIV_RATIO"]["value_number"].to_numpy()
    maf = frame[frame["channel"] == "MAF"]["value_number"].to_numpy()
    manifold = np.where(phi > 1.1, baro_kpa + boost_kpa, np.where(maf < 10.0, 35.0, 55.0))
    extra = []
    for channel, values in (("INTAKE_PRESSURE", manifold), ("BAROMETRIC_PRESSURE", baro_kpa)):
        added = rows.copy()
        added["channel"] = channel
        added["unit"] = "kPa"
        added["value_number"] = np.broadcast_to(values, len(rows)).astype(float)
        extra.append(added)
    out = pd.concat([frame, *extra]).sort_values("timestamp", kind="stable")
    out.to_parquet(path, index=False)
    return session


def test_forced_induction_with_a_recorded_manifold_counts_the_boost_as_lost_flow(
    ledger: MemoryLedger, xterra: tuple[TuningContext, FaultModel, str], tmp_path: Path
) -> None:
    """SYNTHETIC: 38 kPa of boost at WOT on a rail that holds 350 kPa (and one
    drooping 5.7 %, to 330). The injector model compensates vacuum only, so the
    flow loss is sqrt((P - 38) / 350): 5.6 %, and 8.7 % drooping, where the gauge
    ratio read 0 % and 2.9 % (the M01.14 figures). Idle and cruise vacuum enter
    neither: the injector model compensates them."""
    expected = {
        0.0: 1.0 - np.sqrt(312.0 / 350.0),
        100.0 * 20.0 / 350.0: 1.0 - np.sqrt(292.0 / 350.0),
    }
    for drop, loss in expected.items():
        session = _with_manifold(
            delivery_synthetic_drive(
                tmp_path / f"drop-{drop:.2f}",
                "2026-11-01T120000",
                datetime(2026, 11, 1, 12, tzinfo=UTC),
                lean_pct=4.0,
                pressure_drop_pct=drop,
            ),
            boost_kpa=38.0,
        )
        record = _mint(
            ledger,
            xterra,
            session,
            region="enrichment",
            induction="forced",
            fuel_system=_recorded(xterra),
        )
        assert record.result.status == "evaluated", record.result.detail
        assert record.labels["manifold_pressure_spec"] == "obd:INTAKE_PRESSURE"
        assert record.labels["limitations"] == DROOP_LIMITATIONS["recorded"]
        assert "obd:INTAKE_PRESSURE" in record.sources[0].channels
        assert "obd:BAROMETRIC_PRESSURE" in record.sources[0].channels
        assert record.values["manifold_uncompensated"].value == pytest.approx(38.0)
        assert record.values["manifold_compensated"].value == pytest.approx(0.0)
        residual = record.result.residual
        assert residual is not None
        # 0.5 kPa of rail noise per 100 Hz sample, medians over ~100 window means.
        assert residual.value == pytest.approx(100.0 * loss, abs=0.05)
        gauge_loss = 100.0 * (1.0 - np.sqrt(1.0 - drop / 100.0))
        assert residual.value > gauge_loss + 5.0


def test_non_overlapping_windows_share_no_pressure_sample() -> None:
    times = np.array([0.0, 0.1, 0.5, 0.51, 1.2, 1.0])
    kept = _non_overlapping(times, 0.25)
    # 0.0 kept; 0.1 and 0.5 overlap it (0.5 shares the edge sample); 0.51 is
    # clear; 1.0 overlaps 0.51; 1.2 is clear of 0.51 by 0.69 s.
    assert sorted(times[kept].tolist()) == [0.0, 0.51, 1.2]
    assert _median_se(np.array([0.0, 0.1]), np.array([1.0, 2.0]), 0.25) == float("inf")


def test_median_se_is_calibrated_on_overlapping_windows() -> None:
    """SYNTHETIC Monte Carlo: 100 Hz rail pressure with AR(1) noise (phi 0.6,
    sd 2 kPa innovations), 60 s per drive, 590 MAF reads at uniform random
    times (10 Hz) each taking the +-0.25 s window mean. Across 300 drives the
    spread of the median is the truth the standard error must predict.

    Measured 2026-11-13 (seed 11): empirical sd of the median 0.0771 kPa; the
    old all-reads SE averaged 0.0355 (1/2.17 of it, the "about 2x too tight"
    of M01.14); the non-overlapping SE 0.0875 (1.14x, conservative because the
    median still uses the reads between the kept windows). The same setup at
    4 and 15 Hz read 1.69x and 2.62x too tight before, 1.03x and 1.11x after.
    """
    rng = np.random.default_rng(11)
    drives, rate_hz, span_s, dt = 300, 10.0, 60.0, 0.01
    pt = np.arange(0.0, span_s, dt)
    noise = rng.normal(0.0, 1.0, (drives, len(pt)))
    for i in range(1, len(pt)):
        noise[:, i] += 0.6 * noise[:, i - 1]
    pressure = 350.0 + 2.0 * noise
    n_reads = int(rate_hz * (span_s - 1.0))
    medians, old, new = [], [], []
    for d in range(drives):
        at = np.sort(rng.uniform(0.5, span_s - 0.5, n_reads))
        means, count = window_means(pt, pressure[d], at, 0.25)
        assert (count > 0).all()
        medians.append(float(np.median(means)))
        old.append(1.2533 * float(np.std(means, ddof=1)) / np.sqrt(len(means)))
        new.append(_median_se(at, means, 0.25))
    truth = float(np.std(medians, ddof=1))
    assert truth / float(np.mean(old)) > 1.8  # the old error: about 2x too tight
    assert 0.9 <= float(np.mean(new)) / truth <= 1.3  # calibrated, slightly conservative


def test_an_absolute_rail_sensor_is_made_gauge_with_the_paired_baro(
    ledger: MemoryLedger, xterra: tuple[TuningContext, FaultModel, str], tmp_path: Path
) -> None:
    """SYNTHETIC: the flat-rail boosted drive with the rail logged absolute
    (gauge + 80 kPa baro): the same 5.6 % loss once baro is taken off."""
    session = _with_manifold(
        delivery_synthetic_drive(
            tmp_path,
            "2026-11-01T120000",
            datetime(2026, 11, 1, 12, tzinfo=UTC),
            lean_pct=4.0,
            pressure_drop_pct=0.0,
        ),
        boost_kpa=38.0,
    )
    path = session / "telemetry-00000.parquet"
    frame = pd.read_parquet(path)
    rail = frame["channel"] == "FUEL_PRESSURE"
    frame.loc[rail, "value_number"] = frame.loc[rail, "value_number"] + 80.0
    frame.to_parquet(path, index=False)
    absolute = _recorded(xterra).model_copy(update={"rail_sensor_reference": "absolute"})
    record = _mint(
        ledger, xterra, session, region="enrichment", induction="forced", fuel_system=absolute
    )
    assert record.result.status == "evaluated", record.result.detail
    residual = record.result.residual
    assert residual is not None
    assert residual.value == pytest.approx(100.0 * (1.0 - np.sqrt(312.0 / 350.0)), abs=0.05)
    assert record.values["pressure_low_airflow"].value == pytest.approx(350.0, abs=0.2)
