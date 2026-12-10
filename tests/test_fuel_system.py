"""The fuel-system declaration the pressure across the injector rests on (M01.14).

Every field is required, and the combinations the droop evidence could not
compute are refused by the schema, by name, rather than at mint time.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from src.analysis.fuel_system import FUEL_SYSTEM_FILE, FuelSystemDeclaration, load_fuel_system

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


def test_the_xterra_declaration_loads() -> None:
    declared = load_fuel_system(XTERRA)
    assert declared.regulator == "returnless"
    assert declared.rail_sensor_reference == "ambient"
    assert declared.injector_model_compensates == "vacuum"
    assert declared.manifold_pressure.source == "ambient_upper_bound"
    assert declared.manifold_pressure.baro_max_age_s is None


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
