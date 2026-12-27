"""Hardware configurations are dated, and no plant pools two of them (E09.11).

Operator, 2026-12-10: the fuel-pump change is a new hardware configuration.
``engine_sim_contract.yaml`` declares each build's period in service; a
recording belongs to the build whose period holds its start time, or to none
in the gap a date-only change leaves. A fuel plant naming a recording from
another build is refused at load (``fuel_plant.load_fuel_plant``) and at
evaluation (``fuel_plant_eval.evaluate``), and a contract parameter fit whose
``fitted_on`` straddles two builds does not validate.
"""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from src.analysis.fuel_plant import (
    FuelPlantRefusalError,
    declared_recordings,
    load_b06,
    load_fuel_plant,
    plant_files,
)
from src.analysis.fuel_plant_eval import build_samples, evaluate
from src.analysis.sim_contract import (
    CONTRACT_FILE,
    SimContract,
    load_contract,
    recording_hardware,
)
from src.yaml_load import load_yaml

PROFILE = Path("data/nissan-xterra-2008")
FIXTURE = Path("tests/fixtures/fuel_plant/_capture-tuning-2026-09-23T142926")
STOCK = "na_stock_injectors_2026_10"
AEROMOTIVE = "na_stock_injectors_aeromotive_pump_2026_10"
MV4_FILE = "fuel_plant_mv4.yaml"


def _contract_raw() -> dict[str, Any]:
    raw: dict[str, Any] = load_yaml((PROFILE / CONTRACT_FILE).read_text())
    return raw


def test_the_supercharged_build_shares_no_plant_with_the_engine_before_it() -> None:
    """Operator, 2026-12-25: supercharger, injectors, pump and throttle body
    fitted. Its first recording is 2026-12-25T230639; the last naturally
    aspirated one is 2026-11-12T064649."""
    contract, _ = load_contract(PROFILE)
    blown = contract.hardware_at(datetime(2026, 12, 25, 23, 6, 39, tzinfo=UTC))
    before = contract.hardware_at(datetime(2026, 11, 12, 6, 46, 49, tzinfo=UTC))
    assert blown is not None and before is not None
    assert (blown.id, before.id) == ("supercharged_2026_12", AEROMOTIVE)
    assert blown.plant_stand_ins == [] and blown.in_service_until is None
    # Only the pump differs between the two older builds, and a point states rail.
    assert before.plant_stand_ins == [STOCK]
    raw = _contract_raw()
    raw["hardware_configurations"][-1]["plant_stand_ins"] = ["no_such_build"]
    with pytest.raises(ValidationError, match="plant_stand_ins"):
        SimContract.model_validate(raw)


def test_the_pump_change_splits_the_builds_by_the_ledger_date() -> None:
    """Vehicle ledger 845f72c1: pump module replaced, occurred_at 2026-10-25
    (a date). The stock build ends at that date's first instant; the
    Aeromotive build starts at the first recording after the change, whose
    neighbour 2026-10-26T003705 reads the stuck 96.08 % FUEL_LEVEL the ledger
    attributes to the new module."""
    contract, _ = load_contract(PROFILE)
    stock, aero = contract.hardware(STOCK), contract.hardware(AEROMOTIVE)
    assert stock.in_service_until == datetime(2026, 10, 25, tzinfo=UTC)
    assert aero.in_service_from == datetime(2026, 10, 26, 0, 31, 59, tzinfo=UTC)
    assert stock.in_service_from is None
    # Its last session directory's start; when the next build began is not known better
    # than "by 2026-12-25", so the weeks between belong to neither.
    assert aero.in_service_until == datetime(2026, 11, 12, 6, 46, 50, tzinfo=UTC)
    assert "845f72c15362401b86605244bb0c417e" in stock.in_service_evidence
    assert "845f72c15362401b86605244bb0c417e" in aero.in_service_evidence
    placed = {
        name: recording_hardware(contract, name)
        for name in (
            "_capture-tuning-2026-09-23T142926",
            "2026-10-10T191803",  # the last recording on the stock pump
            "2026-10-25T120000",  # the gap: no recording exists there
            "2026-10-26T003159",
            "2026-10-26T003705",
            "not-a-session",
        )
    }
    assert placed == {
        "_capture-tuning-2026-09-23T142926": STOCK,
        "2026-10-10T191803": STOCK,
        "2026-10-25T120000": None,
        "2026-10-26T003159": AEROMOTIVE,
        "2026-10-26T003705": AEROMOTIVE,
        "not-a-session": None,
    }


def test_every_declared_plant_sits_inside_its_own_build() -> None:
    """Where the splits fall: fuel-mv-1..3 identification and held-out are all
    stock-pump drives; fuel-mv-4's identification (10-26) and held-out (10-27)
    are all Aeromotive. No split straddles the change."""
    contract, _ = load_contract(PROFILE)
    for version in plant_files(PROFILE):
        plant, _ = load_fuel_plant(PROFILE, version)
        builds = {recording_hardware(contract, n) for n in declared_recordings(plant)}
        assert builds == {plant.hardware_configuration}, version
        expected = AEROMOTIVE if version == "fuel-mv-4" else STOCK
        assert plant.hardware_configuration == expected, version


def _scratch(tmp_path: Path, mutate: dict[str, Any]) -> Path:
    # fuel-mv-1's ledger spent the stock-pump slice; without it the hardware
    # refusal is the one left to see.
    for path in plant_files(PROFILE).values():
        if path.name != "fuel_plant.yaml":
            shutil.copy(path, tmp_path / path.name)
    for name in ("plant_limitations.yaml", "lambda_delivery.yaml", CONTRACT_FILE):
        shutil.copy(PROFILE / name, tmp_path / name)
    raw: dict[str, Any] = load_yaml((PROFILE / MV4_FILE).read_text())
    for key, value in mutate.items():
        section, _, field = key.partition(".")
        if field:
            raw[section][field] = value
        else:
            raw[section] = value
    (tmp_path / MV4_FILE).write_text(json.dumps(raw, default=str))
    return tmp_path


@pytest.mark.parametrize(
    ("mutate", "named"),
    [
        # A stock-pump drive held out against the post-pump plant.
        (
            {"split.held_out": ["_capture-tuning-2026-10-27T154559", FIXTURE.name]},
            FIXTURE.name,
        ),
        # Identification straddling the change.
        (
            {
                "split.identification": [
                    "_capture-tuning-2026-10-26T010515",
                    "_capture-tuning-2026-10-10T171518",
                ]
            },
            "_capture-tuning-2026-10-10T171518",
        ),
        # A recording in the gap belongs to no build.
        ({"split.held_out": ["2026-10-25T120000"]}, "no declared configuration"),
        # The plant re-declared on the stock pump with its post-pump drives.
        ({"hardware_configuration": STOCK}, "_capture-tuning-2026-10-26T010515"),
    ],
)
def test_a_plant_naming_another_builds_recording_is_refused_at_load(
    tmp_path: Path, mutate: dict[str, Any], named: str
) -> None:
    if mutate.get("hardware_configuration") == STOCK:
        mutate = {**mutate, "baseline.hardware_configuration": STOCK}
    scratch = _scratch(tmp_path, mutate)
    with pytest.raises(FuelPlantRefusalError) as refused:
        load_fuel_plant(scratch, "fuel-mv-4")
    assert refused.value.reason == "hardware_configuration_mixed"
    assert named in str(refused.value)


def test_a_plant_without_the_contract_cannot_place_its_recordings(tmp_path: Path) -> None:
    scratch = _scratch(tmp_path, {})
    (scratch / CONTRACT_FILE).unlink()
    with pytest.raises(FuelPlantRefusalError) as refused:
        load_fuel_plant(scratch, "fuel-mv-4")
    assert refused.value.reason == "hardware_undeclared"


def test_evaluate_refuses_another_builds_recording_before_anything_is_scored(
    tmp_path: Path,
) -> None:
    """A profile built in memory skips the load check; evaluate places what it
    is about to score itself. The slice is a stock-pump drive."""
    scratch = _scratch(tmp_path, {})
    mv4, _ = load_fuel_plant(scratch, "fuel-mv-4")
    delay = load_b06(scratch, mv4.delay)
    smuggled = mv4.model_copy(
        update={"split": mv4.split.model_copy(update={"held_out": [FIXTURE.name]})}
    )
    frames = [build_samples(FIXTURE, smuggled, delay)]
    before = (scratch / MV4_FILE).read_bytes()
    with pytest.raises(FuelPlantRefusalError) as refused:
        evaluate(frames, smuggled, delay, sessions_root=FIXTURE.parent, profile_dir=scratch)
    assert refused.value.reason == "hardware_configuration_mixed"
    assert (scratch / MV4_FILE).read_bytes() == before


def _first_fit(raw: dict[str, Any], version: str) -> dict[str, Any]:
    fuel = next(s for s in raw["subsystems"] if s["id"] == "fuel_delivery")
    model = next(m for m in fuel["internal_models"] if m["plant_versions"] == [version])
    fit: dict[str, Any] = model["parameter_fits"][0]
    return fit


def test_a_contract_fit_never_straddles_two_builds() -> None:
    raw = _contract_raw()
    SimContract.model_validate(raw)
    fit = _first_fit(raw, "fuel-mv-4")
    fit["fitted_on"] = [*fit["fitted_on"], "_capture-tuning-2026-09-23T164007"]
    with pytest.raises(ValidationError, match="never pools two builds"):
        SimContract.model_validate(raw)
    # Naming both builds does not make a fit across them legal either: each
    # recording must be on a build the fit names, and the two never overlap.
    fit["hardware_configurations"] = [STOCK, AEROMOTIVE]
    SimContract.model_validate(raw)  # the honest declaration of a pooled fit...
    assert {recording_hardware(load_contract(PROFILE)[0], n) for n in fit["fitted_on"]} == {
        STOCK,
        AEROMOTIVE,
    }  # ...which is visible, by name, in the contract


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"in_service_until": None}, "both in service at once"),
        ({"in_service_until": "2026-10-27T00:00:00Z"}, "before"),
        ({"in_service_until": "2026-10-25T00:00:00"}, "UTC offset"),
        ({"in_service_from": "2026-11-01T00:00:00Z"}, "in service from"),
    ],
)
def test_builds_never_overlap_and_carry_utc_periods(change: dict[str, Any], message: str) -> None:
    raw = _contract_raw()
    stock = next(h for h in raw["hardware_configurations"] if h["id"] == STOCK)
    stock.update(change)
    with pytest.raises(ValidationError, match=message):
        SimContract.model_validate(raw)


def test_a_period_is_required() -> None:
    raw = _contract_raw()
    del raw["hardware_configurations"][0]["in_service_until"]
    with pytest.raises(ValidationError, match="in_service_until"):
        SimContract.model_validate(raw)
