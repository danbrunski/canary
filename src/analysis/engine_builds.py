"""Which engine a session was recorded on: its induction and its fuel system.

Both change when the engine does, so neither can be read as "the vehicle's".
A supercharger fitted in December does not make September's drives boosted, and
judging a boosted drive by the engine before it reads the pressure lost to boost
as zero. :meth:`EngineBuilds.for_session` is the only way to either fact, and it
takes a session, so a caller cannot ask for an undated one by mistake.

A vehicle whose engine changed declares a fuel system per build
(``fuel_system.yaml`` ``schema_version: 2``), each naming hardware
configurations of its simulator contract (``engine_sim_contract.yaml``). The
contract's in-service periods are what dates them; nothing here or in
``fuel_system.yaml`` states a date. A session is placed by
:func:`~src.vehicle.tune_revisions.session_dated_at`, the rule that places it on
a flash. A session that cannot be placed is refused by name
(:data:`BuildRefusalReason`), never given the nearest build.

A vehicle with no dated declaration has one build for every session: the
profile's undated ``induction`` parameter and its ``schema_version: 1`` fuel
system, if any.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from src.analysis.fuel_system import (
    FUEL_SYSTEM_FILE,
    BuildFuelSystem,
    FuelSystemByBuild,
    FuelSystemFacts,
    load_fuel_system,
)
from src.analysis.sim_contract import CONTRACT_FILE, HardwareConfiguration, load_contract
from src.refusal import ReasonedRefusal
from src.vehicle.tune_revisions import session_dated_at

__all__ = [
    "BuildRefusalReason",
    "EngineBuild",
    "EngineBuildRefusalError",
    "EngineBuilds",
    "Induction",
    "delivery_labels",
    "load_engine_builds",
]

Induction = Literal["undeclared", "naturally_aspirated", "forced"]

#: * ``session_date_unresolved``: neither stored samples nor the directory name
#:   date the session;
#: * ``engine_build_changeover``: it started when no configuration was in
#:   service (between two builds);
#: * ``engine_build_not_declared``: its configuration has no entry in
#:   ``fuel_system.yaml``.
BuildRefusalReason = Literal[
    "session_date_unresolved", "engine_build_changeover", "engine_build_not_declared"
]


class EngineBuildRefusalError(ReasonedRefusal, ValueError):
    """The engine a session ran on cannot be told (``reason``: a
    :data:`BuildRefusalReason`)."""


@dataclass(frozen=True)
class EngineBuild:
    """The engine one session was recorded on."""

    #: The contract's configuration id; ``None`` when the declaration is undated.
    hardware_configuration: str | None
    induction: Induction
    fuel_system: FuelSystemFacts | None

    @property
    def declared_by(self) -> str:
        """Who says so, for a refusal's text."""
        if self.hardware_configuration is None:
            return "the vehicle profile"
        return f"hardware configuration {self.hardware_configuration}"


@dataclass(frozen=True)
class EngineBuilds:
    """The vehicle's engine builds. Plain data, so it pickles into the analysis
    child. Construct with :meth:`undated`, :meth:`by_build` or
    :func:`load_engine_builds`."""

    #: The one build of a vehicle with no dated declaration.
    _undated: EngineBuild | None = EngineBuild(None, "undeclared", None)
    _configurations: tuple[HardwareConfiguration, ...] = ()
    _declared: Mapping[str, BuildFuelSystem] = field(default_factory=dict)

    @classmethod
    def undated(cls, *, induction: Induction, fuel_system: FuelSystemFacts | None) -> EngineBuilds:
        """One build for every session, whenever it was recorded."""
        return cls(_undated=EngineBuild(None, induction, fuel_system))

    @classmethod
    def by_build(
        cls, declaration: FuelSystemByBuild, configurations: tuple[HardwareConfiguration, ...]
    ) -> EngineBuilds:
        """``declaration``'s entries dated by the contract's ``configurations``.

        An entry naming a configuration the contract does not have is refused:
        nothing would date it. A configuration without an entry is allowed (the
        contract may gain a build first); its sessions are refused."""
        declared = {name: b for b in declaration.builds for name in b.hardware_configurations}
        stray = sorted(set(declared) - {c.id for c in configurations})
        if stray:
            raise ValueError(
                f"{FUEL_SYSTEM_FILE} names hardware configurations {CONTRACT_FILE} does not "
                f"declare: {stray}"
            )
        return cls(_undated=None, _configurations=configurations, _declared=declared)

    @property
    def dated(self) -> bool:
        """Whether sessions are told apart by when they were recorded."""
        return self._undated is None

    def for_session(self, session: Path) -> EngineBuild:
        """The build ``session`` (its directory) was recorded on.

        Raises :class:`EngineBuildRefusalError` when that cannot be told."""
        if self._undated is not None:
            return self._undated
        started = session_dated_at(Path(session))
        if started is None:
            raise EngineBuildRefusalError(
                "session_date_unresolved",
                f"{Path(session).name} has neither a stored timestamp nor a start time in its "
                "name, and this vehicle's engine changed during its record",
            )
        found = next((c for c in self._configurations if c.covers(started)), None)
        if found is None:
            raise EngineBuildRefusalError(
                "engine_build_changeover",
                f"{Path(session).name} started {started.isoformat()}, when no hardware "
                f"configuration was in service ({CONTRACT_FILE}: {self._periods()}); which "
                "engine recorded it is not known",
            )
        build = self._declared.get(found.id)
        if build is None:
            raise EngineBuildRefusalError(
                "engine_build_not_declared",
                f"{Path(session).name} was recorded on hardware configuration {found.id}, which "
                f"has no entry in {FUEL_SYSTEM_FILE}",
            )
        return EngineBuild(found.id, build.induction, build)

    def _periods(self) -> str:
        return "; ".join(
            f"{c.id} "
            f"{'the start' if c.in_service_from is None else c.in_service_from.isoformat()} to "
            f"{'now' if c.in_service_until is None else c.in_service_until.isoformat()}"
            for c in self._configurations
        )


#: What a delivery error (commanded against measured mixture) leaves out, by the
#: engine it was recorded on. The residual has no pressure term yet (supercharger
#: build plan, P5), so every reader is told what a lean figure can contain.
DELIVERY_LIMITATIONS: dict[str, str] = {
    "naturally_aspirated": (
        "no fuel-pressure term: a fall in the pressure across the injector reads as a lean error"
    ),
    "forced": (
        "boosted engine, no fuel-pressure term: unless the regulator follows manifold pressure, "
        "boost lowers the pressure across the injector, so a lean error can be that loss. By "
        "itself it is not a MAF or injector-constant error"
    ),
    "undeclared": (
        "no fuel-pressure term, and the engine's induction is not declared: on a boosted "
        "engine a lean error can be pressure lost across the injector"
    ),
    "unresolved": (
        "no fuel-pressure term, and which engine recorded the session is not known: on a "
        "boosted engine a lean error can be pressure lost across the injector"
    ),
}


def delivery_labels(builds: EngineBuilds, session: Path) -> dict[str, str]:
    """The engine behind a delivery error on ``session``, and what the number
    leaves out (:data:`DELIVERY_LIMITATIONS`). A session whose engine cannot be
    told is labelled ``unresolved`` rather than refused: the comparison itself
    does not depend on the engine, only its reading does."""
    try:
        build = builds.for_session(session)
    except EngineBuildRefusalError:
        return {"induction": "unresolved", "limitations": DELIVERY_LIMITATIONS["unresolved"]}
    labels = {
        "induction": str(build.induction),
        "limitations": DELIVERY_LIMITATIONS[build.induction],
    }
    if build.hardware_configuration is not None:
        labels["hardware_configuration"] = build.hardware_configuration
    return labels


def load_engine_builds(profile_data: Path, *, induction: Induction) -> EngineBuilds:
    """The builds declared in a profile's data directory.

    ``induction`` is the profile's undated vehicle parameter. It is used only
    without a dated declaration, which states each build's own."""
    path = profile_data / FUEL_SYSTEM_FILE
    if not path.exists():
        return EngineBuilds.undated(induction=induction, fuel_system=None)
    declaration = load_fuel_system(path)
    if not isinstance(declaration, FuelSystemByBuild):
        return EngineBuilds.undated(induction=induction, fuel_system=declaration)
    if not (profile_data / CONTRACT_FILE).exists():
        raise ValueError(
            f"{path} declares a fuel system per hardware configuration, but {profile_data} has "
            f"no {CONTRACT_FILE} to date them"
        )
    contract, _sha256 = load_contract(profile_data)
    return EngineBuilds.by_build(declaration, tuple(contract.hardware_configurations))
