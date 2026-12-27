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
generic. That file has two forms, told apart by ``schema_version``:

* **1** (:class:`FuelSystemDeclaration`): one fuel system, undated. The
  engine's induction is the profile's undated vehicle parameter.
* **2** (:class:`FuelSystemByBuild`): one entry per physical build, for a
  vehicle whose engine changed. Each entry names the hardware configurations of
  the vehicle's simulator contract it describes and states that build's
  ``induction``. It carries no date: the contract's in-service periods are the
  one place a build is dated, and :mod:`src.analysis.engine_builds` joins the
  two.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, RootModel, model_validator

from src.strict_model import FrozenStrictModel
from src.yaml_load import load_yaml_model

__all__ = [
    "FUEL_SYSTEM_FILE",
    "BuildFuelSystem",
    "Compensation",
    "FuelSystemByBuild",
    "FuelSystemDeclaration",
    "FuelSystemFacts",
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
    at ambient is the largest the reads allow: an upper bound. It is no bound
    on a forced-induction engine: :class:`BuildFuelSystem` does not load with
    it, and the droop evidence refuses an undated profile that says both.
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


class FuelSystemFacts(FrozenStrictModel):
    """The fuel-system facts the pressure across the injector rests on."""

    regulator: Regulator
    regulator_evidence: str = Field(min_length=1)
    rail_sensor_reference: RailSensorReference
    rail_sensor_evidence: str = Field(min_length=1)
    injector_model_compensates: Compensation
    injector_model_evidence: str = Field(min_length=1)
    manifold_pressure: ManifoldPressureDeclaration

    @model_validator(mode="after")
    def _computable(self) -> FuelSystemFacts:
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


class FuelSystemDeclaration(FuelSystemFacts):
    """``schema_version: 1``: the vehicle's one fuel system, undated."""

    schema_version: Literal[1]


class BuildFuelSystem(FuelSystemFacts):
    """The fuel system of one physical build, with that build's induction."""

    #: Ids in the contract's ``hardware_configurations``, whose in-service
    #: periods date this entry. Several when a change (a pump) left every fact
    #: here as it was.
    hardware_configurations: tuple[str, ...] = Field(min_length=1)
    #: No ``undeclared`` here: a dated build states which it is.
    induction: Literal["naturally_aspirated", "forced"]

    @model_validator(mode="after")
    def _no_ambient_bound_under_boost(self) -> BuildFuelSystem:
        if self.induction == "forced" and self.manifold_pressure.source == "ambient_upper_bound":
            raise ValueError(
                "on a forced-induction build ambient is no bound on manifold pressure: declare "
                "manifold_pressure source recorded (a session without the channel is then "
                "refused by name)"
            )
        return self


class FuelSystemByBuild(FrozenStrictModel):
    """``schema_version: 2``: one fuel system per physical build."""

    schema_version: Literal[2]
    builds: tuple[BuildFuelSystem, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _one_entry_per_configuration(self) -> FuelSystemByBuild:
        ids = [name for build in self.builds for name in build.hardware_configurations]
        twice = sorted({name for name in ids if ids.count(name) > 1})
        if twice:
            raise ValueError(f"hardware configurations declared by more than one entry: {twice}")
        return self


class _FuelSystemFile(
    RootModel[
        Annotated[FuelSystemDeclaration | FuelSystemByBuild, Field(discriminator="schema_version")]
    ]
):
    """Either form of the file."""


def load_fuel_system(path: Path) -> FuelSystemDeclaration | FuelSystemByBuild:
    """A profile's ``fuel_system.yaml``, validated, in whichever form it has.

    To read the facts that apply to a session, go through
    :class:`~src.analysis.engine_builds.EngineBuilds`; only it knows which
    build the session ran on."""
    return load_yaml_model(Path(path), _FuelSystemFile).model.root
