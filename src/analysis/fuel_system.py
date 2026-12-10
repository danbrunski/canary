"""A vehicle's fuel system, as the pressure across its injectors needs it (M01.14).

Injector flow follows the square root of the pressure across the injector,
``dP = rail absolute - manifold``. Three facts decide what a logged rail
pressure says about that, and none of them can be read from a log:

* **the regulator** — ``returnless`` holds the rail against the atmosphere
  (the tank), so the rail gauge pressure stays put while manifold pressure
  moves and ``dP`` moves with it; ``manifold_referenced`` holds the rail
  against the manifold, so ``dP`` stays put and the gauge moves;
* **what the rail sensor reads** — ``ambient`` (gauge: rail minus the
  atmosphere) or ``absolute``;
* **what the ECM's injector model compensates** — ``vacuum`` (it scales the
  pulse for manifold pressure below ambient and cannot represent boost),
  ``vacuum_and_boost``, or ``nothing``. Flow lost to a manifold term the model
  compensates is fuelled for; flow lost to one it does not is a lean.

Plus where the manifold pressure comes from: a ``recorded`` channel, or
``ambient_upper_bound`` on an engine that cannot boost and has no MAP sensor.
Every field is required and has no default, so the droop evidence cannot be
minted on an assumption nobody wrote down; the combinations that cannot be
computed are refused here, by the schema, with the reason.

The vehicle's facts live in its profile's ``fuel_system.yaml``; this module is
generic.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from src.strict_model import FrozenStrictModel
from src.yaml_load import load_yaml_model

__all__ = [
    "FUEL_SYSTEM_FILE",
    "Compensation",
    "FuelSystemDeclaration",
    "ManifoldPressureDeclaration",
    "ManifoldSource",
    "RailSensorReference",
    "Regulator",
    "load_fuel_system",
]

FUEL_SYSTEM_FILE = "fuel_system.yaml"

Regulator = Literal["returnless", "manifold_referenced"]
RailSensorReference = Literal["ambient", "absolute"]
Compensation = Literal["vacuum", "vacuum_and_boost", "nothing"]
ManifoldSource = Literal["recorded", "ambient_upper_bound"]


class ManifoldPressureDeclaration(FrozenStrictModel):
    """Where the manifold side of the pressure across the injector comes from.

    ``recorded``: a manifold absolute pressure channel, paired per read, with
    baro (``obd:BAROMETRIC_PRESSURE``) at most ``baro_max_age_s`` from it.
    ``ambient_upper_bound``: manifold pressure taken as ambient at every read.
    On an engine that cannot boost, manifold pressure is at or below ambient,
    and under a ``vacuum``-compensating injector model the flow loss computed
    at ambient is the largest the reads allow: an upper bound. The droop
    evidence refuses it on a forced-induction profile, where it is not a bound.
    """

    source: ManifoldSource
    baro_max_age_s: float | None = Field(default=None, gt=0.0)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _baro_age_with_recorded_only(self) -> ManifoldPressureDeclaration:
        if self.source == "recorded" and self.baro_max_age_s is None:
            raise ValueError(
                "manifold_pressure source recorded needs baro_max_age_s: a gauge rail "
                "pressure is made absolute with baro read near each manifold read"
            )
        if self.source == "ambient_upper_bound" and self.baro_max_age_s is not None:
            raise ValueError(
                "manifold_pressure source ambient_upper_bound reads no baro, so "
                "baro_max_age_s would say nothing"
            )
        return self


class FuelSystemDeclaration(FrozenStrictModel):
    """The fuel-system facts the pressure across the injector rests on."""

    schema_version: Literal[1]
    regulator: Regulator
    regulator_evidence: str = Field(min_length=1)
    rail_sensor_reference: RailSensorReference
    rail_sensor_evidence: str = Field(min_length=1)
    injector_model_compensates: Compensation
    injector_model_evidence: str = Field(min_length=1)
    manifold_pressure: ManifoldPressureDeclaration

    @model_validator(mode="after")
    def _computable(self) -> FuelSystemDeclaration:
        if self.regulator == "manifold_referenced" and self.injector_model_compensates != "nothing":
            raise ValueError(
                "a manifold_referenced regulator holds the pressure across the injector "
                "itself; an injector model that also compensated manifold pressure would "
                "count it twice. Declare injector_model_compensates: nothing"
            )
        ambient = self.manifold_pressure.source == "ambient_upper_bound"
        if ambient and self.injector_model_compensates == "nothing":
            raise ValueError(
                "with injector_model_compensates: nothing the low-airflow reference's own "
                "manifold vacuum enters the flow ratio, and ambient is not that vacuum (nor a "
                "bound on it): declare manifold_pressure source recorded"
            )
        if ambient and self.rail_sensor_reference == "absolute":
            raise ValueError(
                "an absolute rail sensor needs baro at every read to give the rail's gauge "
                "pressure, and ambient_upper_bound reads none: declare manifold_pressure "
                "source recorded"
            )
        return self

    def describe(self) -> str:
        """One line for an evidence label."""
        return (
            f"regulator {self.regulator}; rail sensor reads against "
            f"{self.rail_sensor_reference}; injector model compensates "
            f"{self.injector_model_compensates}; manifold pressure "
            f"{self.manifold_pressure.source}"
        )


def load_fuel_system(path: Path) -> FuelSystemDeclaration:
    """A profile's ``fuel_system.yaml``, validated."""
    return load_yaml_model(Path(path), FuelSystemDeclaration).model
