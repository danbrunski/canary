"""The fuel-system declaration the pressure across the injector rests on (M01.14).

Every field is required, and the combinations the droop evidence could not
compute are refused by the schema, by name, rather than at mint time.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from src.analysis.fuel_system import (
    FUEL_SYSTEM_FILE,
    FuelSystemByBuild,
    FuelSystemDeclaration,
    load_fuel_system,
)
from src.yaml_load import YamlModelError

XTERRA = Path("data/nissan-xterra-2008") / FUEL_SYSTEM_FILE


def _declaration(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": 1,
        "regulator": "returnless",
        "regulator_evidence": "test",
        "rail_sensor_reference": "ambient",
        "rail_sensor_evidence": "test",
        "injector_model_compensates": "vacuum",
        "injector_model_evidence": "test",
        "manifold_pressure": {"source": "ambient_upper_bound", "evidence": "test"},
    }
    base.update(changes)
    return base


def _build(*ids: str, induction: str = "naturally_aspirated", **changes: Any) -> dict[str, Any]:
    facts = _declaration(**changes)
    del facts["schema_version"]
    return {"hardware_configurations": list(ids), "induction": induction, **facts}


def test_the_xterra_declaration_loads() -> None:
    declared = load_fuel_system(XTERRA)
    assert isinstance(declared, FuelSystemByBuild)
    before, boosted = declared.builds
    for build in (before, boosted):
        assert build.regulator == "returnless"
        assert build.rail_sensor_reference == "ambient"
        assert build.injector_model_compensates == "vacuum"
    assert before.induction == "naturally_aspirated"
    assert before.manifold_pressure.source == "ambient_upper_bound"
    assert before.manifold_pressure.baro_max_age_s is None
    assert boosted.induction == "forced"
    assert boosted.manifold_pressure.source == "recorded"


def test_an_undated_declaration_still_loads(tmp_path: Path) -> None:
    path = tmp_path / FUEL_SYSTEM_FILE
    path.write_text(yaml.safe_dump(_declaration()))
    assert isinstance(load_fuel_system(path), FuelSystemDeclaration)
    path.write_text(yaml.safe_dump({**_declaration(), "schema_version": 3}))
    with pytest.raises(YamlModelError, match="schema_version"):
        load_fuel_system(path)


@pytest.mark.parametrize("field", ["hardware_configurations", "induction", "regulator"])
def test_every_fact_of_a_build_is_required(field: str) -> None:
    build = _build("a")
    del build[field]
    with pytest.raises(ValidationError, match=field):
        FuelSystemByBuild.model_validate({"schema_version": 2, "builds": [build]})


@pytest.mark.parametrize(
    ("builds", "match"),
    [
        ([_build("a", "b"), _build("b")], "more than one entry"),
        ([_build("a", induction="forced")], "ambient is no bound"),
        ([_build("a", induction="undeclared")], "induction"),
        ([_build()], "hardware_configurations"),
        ([_build("a", induction="forced", regulator="manifold_referenced")], "count it twice"),
    ],
)
def test_builds_that_would_be_misread_are_refused(builds: list[dict[str, Any]], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        FuelSystemByBuild.model_validate({"schema_version": 2, "builds": builds})


@pytest.mark.parametrize(
    "field",
    [
        "regulator",
        "regulator_evidence",
        "rail_sensor_reference",
        "injector_model_compensates",
        "manifold_pressure",
    ],
)
def test_every_fact_is_required(field: str) -> None:
    data = _declaration()
    del data[field]
    with pytest.raises(ValidationError, match=field):
        FuelSystemDeclaration.model_validate(data)


@pytest.mark.parametrize(
    ("changes", "match"),
    [
        (
            {"regulator": "manifold_referenced"},
            "count it twice",
        ),
        (
            {"injector_model_compensates": "nothing"},
            "reference's own manifold vacuum",
        ),
        (
            {"rail_sensor_reference": "absolute"},
            "absolute rail sensor needs baro",
        ),
        (
            {"manifold_pressure": {"source": "recorded", "evidence": "x"}},
            "needs baro_max_age_s",
        ),
        (
            {
                "manifold_pressure": {
                    "source": "ambient_upper_bound",
                    "baro_max_age_s": 5.0,
                    "evidence": "x",
                }
            },
            "reads no baro",
        ),
    ],
)
def test_combinations_that_cannot_be_computed_are_refused(
    changes: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        FuelSystemDeclaration.model_validate(_declaration(**changes))


def test_a_recorded_manifold_allows_every_regulator_and_reference() -> None:
    recorded = {"source": "recorded", "baro_max_age_s": 5.0, "evidence": "x"}
    for changes in (
        {"regulator": "manifold_referenced", "injector_model_compensates": "nothing"},
        {"injector_model_compensates": "nothing"},
        {"rail_sensor_reference": "absolute"},
        {"injector_model_compensates": "vacuum_and_boost"},
    ):
        FuelSystemDeclaration.model_validate(_declaration(manifold_pressure=recorded, **changes))
