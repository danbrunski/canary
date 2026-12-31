"""Controller / plant / scenario contracts for the engine simulator (E07.1).

The simulator couples two models through a scheduler: the **ECU twin** (integer
arithmetic decoded from the firmware, run on the ECU's own task clock) and the
**engine plant** (continuous equations on a solver step). This module is the
schema both sides and every scenario are written against, and the profile's
``engine_sim_contract.yaml`` is one vehicle's instance of it. Nothing here
simulates anything; it decides what a simulation is *allowed* to be.

Every quantity is declared once, with its units, its domain (``ecu`` integers
with width and signedness; ``plant``/``actuator``/``environment``/``driver``
continuous; ``sensor`` the typed boundary from a physical quantity to an ECU
integer, with its sampling, quantisation and delay) and its dependencies, each
``same_step`` or ``previous_step``. Each mode then assigns every quantity
exactly one role -- ``measured_input``, ``prescribed_boundary``,
``inferred_state``, ``predicted_output`` or ``unused`` -- and the schema refuses
what would make a result meaningless rather than documenting it:

- **Hidden same-step cycles.** Among the quantities a mode computes, the
  same-step dependency graph must be acyclic; a loop has to be broken by an
  explicit ``previous_step`` (a declared state, which then needs an initial
  value).
- **Predicted-as-measured.** A measured input or prescribed boundary may not be
  read from a channel that observes a quantity the mode computes (aliases
  included: PID 0x44 reads the command word). The one exception is a mode
  labelled ``score_group: state_estimation`` that names each assimilated
  channel; its scores are a separate group from open-loop prediction.
- **Undeclared inputs.** A computed quantity's dependency must have a role in
  the mode; ``unused`` is not an input.
- **Mode semantics.** ECU replay computes no plant quantity; plant replay
  computes no ECU quantity; a conditional ROM comparison and a coupled rollout
  take no measured input at all (a recording was made under one calibration,
  so it cannot feed both sides of a comparison), and any non-environment
  quantity they hold fixed names the assumption it rests on.
- **Domain boundaries.** An ECU quantity reads only ECU and sensor quantities;
  a plant quantity reads no ECU integer except through an actuator. ECU integer
  arithmetic and the plant's continuous equations cannot be mixed silently.

``subsystems`` (E07.5) declare the plant's stages: every plant and actuator
quantity belongs to exactly one, and a built stage states its bounded
applicability and, when it integrates a state, its step-size refinement and
conservation checks. Every stage names the reference that could validate it
and the measurements still missing; :mod:`src.analysis.engine_dynamics`
derives each stage's standing (nothing here can state that one is validated).

:class:`Scenario` carries the provenance of one run (ECU program, image and
active slot; plant version; hardware configuration; parameter evidence) and
:meth:`Scenario.scenario_hash` is computed from its canonical form, never
supplied. :func:`check_scenario` refuses, by name, a scenario its mode cannot
evaluate -- an unresolved active slot among them.
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from src.analysis.ecu_application import ApplicationModel
from src.artifact_hash import sha256_json
from src.refusal import ReasonedRefusal
from src.session import classify_session_name
from src.strict_model import StrictModel
from src.yaml_load import load_yaml_model

CONTRACT_FILE = "engine_sim_contract.yaml"

Kind = Literal["ecu", "sensor", "actuator", "plant", "environment", "driver"]
Role = Literal[
    "measured_input", "prescribed_boundary", "inferred_state", "predicted_output", "unused"
]
Timing = Literal["same_step", "previous_step"]
ModeKind = Literal["ecu_replay", "plant_replay", "conditional_rom_comparison", "coupled_rollout"]
ScoreGroup = Literal["open_loop", "state_estimation"]
ClockKind = Literal["ecu_time_task", "ecu_crank_event", "solver", "acquisition"]
InitMethod = Literal["observed_checkpoint", "decoded_reset", "prescribed", "steady_state"]
#: What a scenario can vary on purpose through an actuator. Each actuator names
#: the one it is (``ActuatorSpec.control``), so the controls an edit changes are
#: read from the contract graph, never from a table of table names (E07.5 item 8).
Control = Literal["spark", "cam", "lambda", "throttle"]

#: Roles whose value the mode computes.
COMPUTED: frozenset[str] = frozenset({"inferred_state", "predicted_output"})
#: Roles whose value the mode is handed.
SUPPLIED: frozenset[str] = frozenset({"measured_input", "prescribed_boundary"})
#: Kinds held as integers in the ECU's own representation.
INTEGER_KINDS: frozenset[str] = frozenset({"ecu", "sensor"})
#: What each kind may read (a dependency of another kind is refused).
ALLOWED_READS: dict[str, frozenset[str]] = {
    "ecu": frozenset({"ecu", "sensor"}),
    "sensor": frozenset({"plant", "actuator", "environment", "driver"}),
    "actuator": frozenset({"ecu", "actuator", "plant", "environment"}),
    "plant": frozenset({"plant", "actuator", "environment", "driver"}),
    "environment": frozenset({"environment"}),
    "driver": frozenset({"driver"}),
}
#: Kinds a coupled rollout or ROM comparison may hold fixed without stating why.
FREE_BOUNDARY_KINDS: frozenset[str] = frozenset({"environment", "driver"})
#: Modes in which nothing recorded under one calibration may be supplied.
SCENARIO_ONLY_MODES: frozenset[str] = frozenset({"conditional_rom_comparison", "coupled_rollout"})
FOUR_MODES: tuple[str, ...] = (
    "ecu_replay",
    "plant_replay",
    "conditional_rom_comparison",
    "coupled_rollout",
)

_ID = r"^[a-z][a-z0-9_]*$"
_CHANNEL = r"^[a-z]+:[A-Za-z0-9_]+$"


class SimulationRefusalError(ReasonedRefusal, ValueError):
    """A scenario or contract the simulator cannot evaluate; ``reason`` names why."""


# -- units and clocks ---------------------------------------------------------------


class Unit(StrictModel):
    id: str = Field(pattern=r"^[A-Za-z0-9_]+$")
    dimension: str = Field(min_length=1)
    meaning: str = Field(min_length=1)


class Clock(StrictModel):
    id: str = Field(pattern=_ID)
    kind: ClockKind
    #: Fixed period; ``None`` for an event clock or an irregular acquisition.
    period_s: float | None = Field(default=None, gt=0)
    #: Whether ``period_s`` is established. ``unverified``: a stated figure no
    #: decode or measurement has confirmed; a result timed on it says so.
    #: ``measured``: read off a drive, not decoded; ``period_range_s`` is what
    #: the measurement allows.
    period_status: Literal["verified", "unverified", "measured", "chosen"] | None = None
    period_range_s: tuple[float, float] | None = None
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _period(self) -> Clock:
        fixed = self.kind in ("ecu_time_task", "solver")
        if fixed != (self.period_s is not None):
            raise ValueError(
                f"clock {self.id}: a {self.kind} clock "
                f"{'needs' if fixed else 'has no'} fixed period_s"
            )
        if fixed != (self.period_status is not None):
            raise ValueError(f"clock {self.id}: period_status goes with, and only with, period_s")
        if (self.kind == "solver") != (self.period_status == "chosen"):
            raise ValueError(
                f"clock {self.id}: a solver step is chosen; an ECU period is verified or not"
            )
        if (self.period_status == "measured") != (self.period_range_s is not None):
            raise ValueError(
                f"clock {self.id}: period_range_s goes with, and only with, a measured period"
            )
        if self.period_range_s is not None:
            low, high = self.period_range_s
            assert self.period_s is not None
            if not 0 < low <= self.period_s <= high:
                raise ValueError(f"clock {self.id}: {self.period_s} s is outside {low}..{high}")
        return self


class EcuTask(StrictModel):
    #: Index in ``EcuSchedule.task_table``.
    entry: int = Field(ge=0)
    function: int = Field(ge=0)
    name: str = Field(min_length=1)


class EcuSchedule(StrictModel):
    """The order the ECU runs its fuel chain each tick, from the firmware."""

    clock: str
    #: The task table that runs ``tasks`` in this order.
    task_table: int = Field(ge=0)
    tasks: list[EcuTask] = Field(min_length=1)
    #: The task whose internal call order the application model's ``schedule``
    #: lists, and the cycle-start copy before it; both must match the model.
    application_model_task: int = Field(ge=0)
    cycle_start: int = Field(ge=0)
    #: Crank-synchronous work (the ignition chain) runs on this clock.
    event_clock: str | None = None
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _task(self) -> EcuSchedule:
        functions = [t.function for t in self.tasks]
        if len(set(functions)) != len(functions):
            raise ValueError("ecu_schedule: a task runs once per tick")
        if self.application_model_task not in functions:
            raise ValueError("ecu_schedule: application_model_task is not one of the tasks")
        return self


class Solver(StrictModel):
    clock: str
    method: Literal["fixed_step_euler", "rk4"]
    #: Values cross between the twin and the plant only at ECU task boundaries.
    exchange: Literal["ecu_task_boundary"]
    evidence: str = Field(min_length=1)


# -- quantities ---------------------------------------------------------------------


class IntegerRepresentation(StrictModel):
    width: Literal[8, 16, 32]
    signed: bool
    #: RAM address, when the value lives at a known one.
    ram: int | None = Field(default=None, ge=0xFFFF0000, le=0xFFFFFFFF)
    #: Engineering value per count, as text (``12.5 rpm``), or ``relative``.
    scale: str = Field(min_length=1)
    #: How the address, width and scale are known: ``observed`` (decode agrees
    #: with an independent observation), ``code`` (read from the code only) or
    #: ``inferred``.
    confidence: Literal["observed", "code", "inferred"]
    #: What a reader must know about the word (a copy it is observed through,
    #: its lag, which parts are inferred).
    note: str | None = None


class Dependency(StrictModel):
    quantity: str
    timing: Timing


class SensorSpec(StrictModel):
    """How a physical quantity becomes the ECU's integer."""

    measures: str
    sample_clock: str
    #: Engineering units of ``measures`` per count; ``None`` where the ECU's
    #: internal word is not decoded (never a guessed number).
    quantization: float | None = Field(default=None, gt=0)
    #: Response plus acquisition delay; ``None`` while it is not measured.
    delay_s: float | None = Field(default=None, ge=0)
    evidence: str = Field(min_length=1)


class ActuatorSpec(StrictModel):
    """How an ECU command becomes a physical actuation, and its limits."""

    commanded_by: str
    #: The control this actuation is: a claim about changing it needs a
    #: measurement that excites it (``RequiredMeasurement.excites``).
    control: Control
    minimum: float
    maximum: float
    #: Engineering units per second; ``None`` when the response is not rate-limited
    #: in this contract.
    rate_limit_per_s: float | None = Field(default=None, gt=0)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _limits(self) -> ActuatorSpec:
        if not self.minimum < self.maximum:
            raise ValueError(f"actuator limits {self.minimum}..{self.maximum} are empty")
        return self


class Quantity(StrictModel):
    id: str = Field(pattern=_ID)
    kind: Kind
    units: str
    meaning: str = Field(min_length=1)
    integer: IntegerRepresentation | None = None
    depends_on: list[Dependency] = Field(default_factory=list)
    #: Channels that observe this quantity itself: what it is scored against.
    #: None may feed a mode that computes it.
    observed_as: list[str] = Field(default_factory=list)
    #: Channels that read the same or a derived word but are not this quantity
    #: (PID 0x44 reads the command word scaled by the A/F feedback target): never
    #: scored against, and equally never fed to a mode that computes it.
    leak_aliases: list[str] = Field(default_factory=list)
    sensor: SensorSpec | None = None
    actuator: ActuatorSpec | None = None
    #: The application-model node that writes it, for an ECU quantity on a
    #: traced path (E07.2 joins ROM changes to modes through this).
    manifest_node: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> Quantity:
        if (self.kind in INTEGER_KINDS) != (self.integer is not None):
            raise ValueError(
                f"{self.id}: ecu and sensor quantities are integers with a width; "
                "every other kind is continuous"
            )
        if (self.kind == "sensor") != (self.sensor is not None):
            raise ValueError(f"{self.id}: sensor spec is required for, and only for, a sensor")
        if (self.kind == "actuator") != (self.actuator is not None):
            raise ValueError(f"{self.id}: actuator spec is required for, and only for, an actuator")
        if self.manifest_node is not None and self.kind != "ecu":
            raise ValueError(f"{self.id}: only an ecu quantity names a manifest node")
        for channel in (*self.observed_as, *self.leak_aliases):
            if not _matches(_CHANNEL, channel):
                raise ValueError(f"{self.id}: {channel!r} is not a channel spec")
        if set(self.observed_as) & set(self.leak_aliases):
            raise ValueError(f"{self.id}: a channel is either scored or a leak-only alias")
        deps = [d.quantity for d in self.depends_on]
        if len(set(deps)) != len(deps):
            raise ValueError(f"{self.id}: a dependency is listed twice")
        if self.sensor is not None and self.sensor.measures not in deps:
            raise ValueError(f"{self.id}: a sensor depends on what it measures")
        if self.actuator is not None and self.actuator.commanded_by not in deps:
            raise ValueError(f"{self.id}: an actuator depends on its command")
        for dep in self.depends_on:
            if dep.quantity == self.id and dep.timing == "same_step":
                raise ValueError(f"{self.id}: depends on itself in the same step")
        return self

    @property
    def is_state(self) -> bool:
        """It carries its own previous value."""
        return any(d.quantity == self.id for d in self.depends_on)


class Event(StrictModel):
    id: str = Field(pattern=_ID)
    meaning: str = Field(min_length=1)
    evidence: str = Field(min_length=1)


class HardwareParameter(StrictModel):
    id: str = Field(pattern=_ID)
    units: str
    #: ``known``: a hardware fact with evidence; ``identifiable``: fittable from
    #: logs already available; ``requires_measurement``: neither yet.
    status: Literal["known", "identifiable", "requires_measurement"]
    evidence: str = Field(min_length=1)


class HardwareConfiguration(StrictModel):
    """One physical build of the vehicle. Its period is required: a plant is
    identified and scored on recordings from one configuration only, and a
    recording belongs to a configuration by its start time (E09.11, operator
    2026-12-10: the fuel-pump change is a new configuration, never pooled)."""

    id: str = Field(pattern=_ID)
    meaning: str = Field(min_length=1)
    #: In service from this instant (UTC; ``None``: since the start of the
    #: vehicle's record) up to, not including, ``in_service_until`` (``None``:
    #: still fitted). Between two configurations a date-only change leaves a
    #: gap no configuration covers: a recording there belongs to none.
    in_service_from: datetime | None
    in_service_until: datetime | None
    in_service_evidence: str = Field(min_length=1)
    #: Other configurations whose plant may answer simulations of this build:
    #: required, so a new build says ``[]`` until something shows an old plant
    #: still describes it. It never lets a plant be fitted or scored across
    #: builds (``fuel_plant.check_hardware_period``).
    plant_stand_ins: list[str]
    plant_stand_ins_evidence: str = Field(min_length=1)
    parameters: list[HardwareParameter] = Field(min_length=1)

    @model_validator(mode="after")
    def _period(self) -> HardwareConfiguration:
        for name in ("in_service_from", "in_service_until"):
            when = getattr(self, name)
            if when is not None and when.utcoffset() is None:
                raise ValueError(f"hardware {self.id}: {name} needs a UTC offset")
        start, end = self.in_service_from, self.in_service_until
        if start is not None and end is not None and not start < end:
            raise ValueError(f"hardware {self.id}: in service from {start} until {end}")
        return self

    def covers(self, when: datetime) -> bool:
        """Whether a recording starting at ``when`` was made on this build."""
        after = self.in_service_from is None or when >= self.in_service_from
        before = self.in_service_until is None or when < self.in_service_until
        return after and before


# -- plant subsystems (E07.5) ---------------------------------------------------------

#: What a subsystem result may be checked for at every step. Each is
#: implemented by the subsystem's module, which refuses a sample that breaks it.
Invariant = Literal["manifold_at_or_below_ambient"]
#: The shortest time scale a result resolves. ``engine_cycle``: a mean-value
#: model averages over a cycle, so structure finer than one cycle (120/rpm s)
#: is solver output, not a prediction.
TimeResolution = Literal["engine_cycle", "solver_step"]


class ApplicabilityBound(StrictModel):
    """A boundary quantity's range inside which the subsystem's equations are
    claimed to hold. Outside it a result is refused by name, never clipped."""

    quantity: str
    minimum: float
    maximum: float
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _range(self) -> ApplicabilityBound:
        if not self.minimum < self.maximum:
            raise ValueError(f"bound on {self.quantity}: {self.minimum}..{self.maximum} is empty")
        return self


class Applicability(StrictModel):
    hardware_configurations: list[str] = Field(min_length=1)
    bounds: list[ApplicabilityBound] = Field(min_length=1)
    invariants: list[Invariant] = Field(default_factory=list)
    time_resolution: TimeResolution
    evidence: str = Field(min_length=1)


class NumericalCheck(StrictModel):
    """How a built subsystem shows its numbers are converged and conserving.

    ``refinement`` divides the contract's solver step (1 = the step itself);
    the observed order of convergence must be the solver method's theoretical
    order within ``order_tolerance``, the error at the solver step at most
    ``max_relative_error``, and every stored state must follow from the one
    before under the declared equations and method, re-stepped by independent
    code, within ``equation_residual_relative`` (rounding). The subsystem's
    module runs the study; nothing
    here states that it passed."""

    refinement: list[int] = Field(min_length=3)
    order_tolerance: float = Field(gt=0)
    max_relative_error: float = Field(gt=0, lt=1)
    equation_residual_relative: float = Field(gt=0, lt=1)
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _ladder(self) -> NumericalCheck:
        r = self.refinement
        if r[0] != 1 or any(b <= a for a, b in zip(r, r[1:], strict=False)):
            raise ValueError("refinement starts at 1 (the solver step) and strictly increases")
        return self


class MeasurementPlan(StrictModel):
    """When a missing measurement is expected, as an operator decided it. Not
    an availability: the measurement stays unusable until it is logged."""

    decided_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    decided_by: Literal["operator"]
    #: The vehicle change or event it arrives with.
    arrives_with: str = Field(min_length=1)
    #: Where the plan is written down (a roadmap document).
    recorded_in: str = Field(min_length=1)
    #: What it can and cannot validate once it arrives.
    consequence: str = Field(min_length=1)


class RequiredMeasurement(StrictModel):
    """A measurement a subsystem needs before a parameter is identifiable or a
    result can be validated, named before anything is claimed."""

    id: str = Field(pattern=_ID)
    what: str = Field(min_length=1)
    #: Parameters or quantities it would identify or validate.
    identifies: list[str] = Field(min_length=1)
    #: Controls it varies on purpose (``spark``, ``cam``, ``lambda``). A claim
    #: about changing a control needs an available measurement that excites
    #: it: natural closed-loop logs do not.
    excites: list[Control] = Field(default_factory=list)
    #: The roadmap item that delivers it (``H07.10``, ``N01.2``), so an owed
    #: measurement is named where a refusal names it.
    task: str | None = Field(default=None, pattern=r"^[A-Z]\d{2}\.\d+[a-z]?$")
    #: ``planned``: not available, and an operator decision says when it will
    #: be (``plan``); still unavailable for every standing and claim.
    status: Literal["missing", "planned", "partial", "available"]
    plan: MeasurementPlan | None = None
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _plan(self) -> RequiredMeasurement:
        if (self.status == "planned") != (self.plan is not None):
            raise ValueError(
                f"measurement {self.id}: a planned measurement names its plan (the decision, "
                "and the change it comes with), and only a planned one does"
            )
        return self


ReferenceKind = Literal["instrument", "derived", "ecu_computed", "external"]


class ValidationReference(StrictModel):
    """A channel a subsystem's output could be checked against.

    Its lineage -- what it is computed from -- is not stated alone: the
    simulator adds the contract's own dependency graph (an ECU word is computed
    from the sensors it reads) and the derived-channel registry (a ``derived:``
    channel from its inputs). ``derived_from`` adds what neither knows (an
    external instrument's inputs)."""

    id: str = Field(pattern=_ID)
    channel: str = Field(pattern=_CHANNEL)
    measures: str
    kind: ReferenceKind
    derived_from: list[str] = Field(default_factory=list)
    #: ``available``: logged and usable now; ``requires_measurement``: the
    #: instrument or capture does not exist yet (``requires`` names it);
    #: ``not_validated``: it exists but its own validation is owed.
    status: Literal["available", "requires_measurement", "not_validated"]
    requires: str | None = None
    evidence: str = Field(min_length=1)

    @model_validator(mode="after")
    def _requires(self) -> ValidationReference:
        if (self.status == "available") == (self.requires is not None):
            raise ValueError(
                f"reference {self.id}: an unavailable reference names the measurement it "
                "requires (and an available one names none)"
            )
        for item in self.derived_from:
            if not (_matches(_CHANNEL, item) or _matches(_ID, item)):
                raise ValueError(f"reference {self.id}: {item!r} is neither a channel nor an id")
        return self


class SharedInput(StrictModel):
    """An input a reference may share with the subsystem, and why sharing it
    does not make the comparison circular (rpm as the operating-point index)."""

    quantity: str
    justification: str = Field(min_length=1)


class ValidationRecord(StrictModel):
    """One scoring of a subsystem against a reference, as the scoring wrote it."""

    reference: str
    recordings: list[str] = Field(min_length=1)
    verdict: Literal["pass", "fail"]
    scored_on: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    evidence: str = Field(min_length=1)


class ParameterFit(StrictModel):
    """A parameter an internal model identifies from logs: where the fit holds
    and which unresolved errors it carries. Never a measurement of the
    parameter (``kind`` is ``log_fit`` only): a fit from MAF inherits MAF's
    error, and ``inherits`` must name it."""

    parameter: str = Field(pattern=_ID)
    kind: Literal["log_fit"]
    form: str = Field(min_length=1)
    #: The contract quantities the fit reads.
    identified_from: list[str] = Field(min_length=1)
    #: Unresolved hardware parameters (not ``known``) whose error passes into
    #: the fit; each must be declared by the hardware configurations below.
    inherits: list[str] = Field(min_length=1)
    hardware_configurations: list[str] = Field(min_length=1)
    #: Where the fit holds; a sample outside is refused by name.
    bounds: list[ApplicabilityBound] = Field(min_length=1)
    #: The recordings it was fitted on (identification drives only).
    fitted_on: list[str] = Field(min_length=1)
    evidence: str = Field(min_length=1)


class PlantFit(ParameterFit):
    """The scale a plant version is fitted by (E09.8). It is fitted on the
    airflow the ECM reported, so it carries the error of the MAF curve that
    reported it: that curve is named by its bytes, and a run whose base ROM
    holds another says so (``paired_scenarios.plant_curve_statements``)."""

    plant_versions: list[str] = Field(min_length=1)
    #: sha256 of ``maf_transfer_curve`` on the ROMs the recordings ran.
    maf_curve_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class InternalModel(StrictModel):
    """A quantity another stage owns that this stage's implementation computes
    for itself instead of reading from the owner. Declared, never silent: the
    two can disagree, so where they differ and who reconciles them is stated.
    The implementation module must list the same quantities in its
    ``COMPUTES_INTERNALLY`` (``engine_dynamics.check_internal_models``)."""

    quantity: str
    #: The subsystem that owns ``quantity`` in the contract.
    owner: str
    #: The implementation's plant versions that compute it this way (each the
    #: implementation's own version or one of its ``other_plant_versions``).
    plant_versions: list[str] = Field(min_length=1)
    modes: list[str] = Field(min_length=1)
    model: str = Field(min_length=1)
    #: Where this model and the owner's give different answers.
    differs: str = Field(min_length=1)
    #: What reconciles them (a plant_version, a task item). Exactly one of
    #: ``owed_by`` / ``reconciled_by``.
    owed_by: str | None = None
    #: How the versions above reconciled it. A reconciled model holds every
    #: invariant of its owner's applicability (declared here, and checked
    #: against the code by ``engine_dynamics.check_internal_models``).
    reconciled_by: str | None = None
    #: Owner invariants this model enforces on every sample.
    invariants: list[Invariant] = Field(default_factory=list)
    #: Parameters this model fits from logs, with their bounds.
    parameter_fits: list[ParameterFit] = Field(default_factory=list)

    @model_validator(mode="after")
    def _standing(self) -> InternalModel:
        if (self.owed_by is None) == (self.reconciled_by is None):
            raise ValueError(
                f"internal model of {self.quantity}: exactly one of owed_by (still owed) or "
                "reconciled_by (how a plant version reconciled it)"
            )
        _unique(f"{self.quantity} internal-model version", self.plant_versions)
        return self


class SubsystemImplementation(StrictModel):
    module: str = Field(pattern=r"^src\.analysis\.[a-z_]+$")
    profile_file: str = Field(pattern=r"^[a-z][a-z0-9_]*\.yaml$")
    #: The version scenarios run (the contract's ``plant_version`` for the fuel stage).
    plant_version: str = Field(min_length=1)
    #: Further versions of the same module declared beside it (a revised plant
    #: awaiting its own held-out drives); their standing is derived on request.
    other_plant_versions: list[str] = Field(default_factory=list)

    @property
    def plant_versions(self) -> list[str]:
        return [self.plant_version, *self.other_plant_versions]


class Subsystem(StrictModel):
    """One stage of the plant: what it computes, where its equations hold, how
    its numerics are checked, and what independent measurement could validate
    it. Every plant and actuator quantity belongs to exactly one subsystem, so a
    quantity cannot be computed by an undeclared stage."""

    id: str = Field(pattern=_ID)
    stage: int = Field(ge=0)
    meaning: str = Field(min_length=1)
    computes: list[str] = Field(min_length=1)
    #: Named parts a single quantity hides (spark efficiency, friction).
    components: list[str] = Field(default_factory=list)
    status: Literal["unbuilt", "built"]
    implementation: SubsystemImplementation | None = None
    applicability: Applicability | None = None
    numerical: NumericalCheck | None = None
    references: list[ValidationReference] = Field(default_factory=list)
    shared_inputs: list[SharedInput] = Field(default_factory=list)
    required_measurements: list[RequiredMeasurement] = Field(default_factory=list)
    validations: list[ValidationRecord] = Field(default_factory=list)
    internal_models: list[InternalModel] = Field(default_factory=list)
    #: The scale each plant version is fitted by, and the error it carries.
    parameter_fits: list[PlantFit] = Field(default_factory=list)

    @model_validator(mode="after")
    def _declared(self) -> Subsystem:
        built = self.status == "built"
        for name, value in (
            ("implementation", self.implementation),
            ("applicability", self.applicability),
        ):
            if built != (value is not None):
                raise ValueError(
                    f"subsystem {self.id}: {name} is required for, and only for, a built "
                    "subsystem (bounded applicability comes with code)"
                )
        if not built and self.numerical is not None:
            raise ValueError(f"subsystem {self.id}: an unbuilt subsystem has no numerics")
        if not built and self.validations:
            raise ValueError(f"subsystem {self.id}: an unbuilt subsystem has nothing to score")
        _unique(f"{self.id} reference", [r.id for r in self.references])
        _unique(f"{self.id} measurement", [m.id for m in self.required_measurements])
        measurements = {m.id for m in self.required_measurements}
        for ref in self.references:
            if ref.requires is not None and ref.requires not in measurements:
                raise ValueError(
                    f"subsystem {self.id}: reference {ref.id} requires {ref.requires!r}, "
                    "which is not one of its required_measurements"
                )
        refs = {r.id for r in self.references}
        for record in self.validations:
            if record.reference not in refs:
                raise ValueError(
                    f"subsystem {self.id}: a validation scored against undeclared "
                    f"{record.reference!r}"
                )
        if not any(r.status == "available" for r in self.references) and not measurements:
            raise ValueError(
                f"subsystem {self.id}: no available reference and no required measurement; name "
                "what would validate it before anything is claimed"
            )
        return self


# -- modes ----------------------------------------------------------------------------


class StateInit(StrictModel):
    method: InitMethod
    #: Events that reset the state (each declared under ``events``).
    reset_on: list[str] = Field(default_factory=list)
    note: str = Field(min_length=1)
    #: Manifest nodes a ``steady_state`` initialisation stands for: the
    #: dynamic terms (filters, transients) whose settled value the quantity's
    #: implemented fixed point already is. Each must lie upstream of the
    #: quantity's ``manifest_node`` (:func:`check_against_application_model`);
    #: a consumer may treat them as computed only where the change under study
    #: does not itself reach them.
    absorbs: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _absorbs(self) -> StateInit:
        if self.absorbs and self.method != "steady_state":
            raise ValueError(
                f"only a steady_state initialisation absorbs dynamic nodes, not {self.method}"
            )
        _unique("absorbed node", self.absorbs)
        return self


class Assignment(StrictModel):
    role: Role
    #: Where a supplied value comes from: a channel spec, or ``scenario``.
    source: str | None = None
    #: Why a held-fixed value of a non-environment quantity is acceptable.
    assumption: str | None = None
    init: StateInit | None = None
    #: ``internal_model``: a scenario boundary the scenario may leave unstated,
    #: in which case the plant's declared internal model of the quantity (for
    #: this mode and the contract's plant version) computes it, the same for
    #: both sides. A stated value stays a boundary. E08.3: MAP has no sensor,
    #: so a design point either states a measured MAP or lets the plant's
    #: manifold model compute it per parameter draw.
    unstated: Literal["internal_model"] | None = None

    @model_validator(mode="after")
    def _fields(self) -> Assignment:
        if self.unstated is not None and (
            self.role != "prescribed_boundary" or self.source != "scenario"
        ):
            raise ValueError("only a scenario-prescribed boundary may be left unstated")
        supplied = self.role in SUPPLIED
        if supplied != (self.source is not None):
            raise ValueError(
                f"source is required for, and only for, a supplied role (got {self.role})"
            )
        if self.role == "measured_input" and not _matches(_CHANNEL, self.source or ""):
            raise ValueError(f"a measured input is read from a channel, not {self.source!r}")
        if self.source is not None and self.source != "scenario":
            if not _matches(_CHANNEL, self.source):
                raise ValueError(f"source {self.source!r} is neither a channel nor scenario")
        if self.role == "unused" and (self.init or self.assumption):
            raise ValueError("an unused quantity carries no init or assumption")
        if self.role == "inferred_state" and self.init is None:
            raise ValueError("an inferred state needs its initialisation")
        return self


class Assimilation(StrictModel):
    """A state-estimation mode's use of an observation of a computed quantity."""

    quantity: str
    channel: str = Field(pattern=_CHANNEL)
    corrects: str


class Mode(StrictModel):
    id: str = Field(pattern=_ID)
    kind: ModeKind
    claim: str = Field(min_length=1)
    score_group: ScoreGroup = "open_loop"
    assimilates: list[Assimilation] = Field(default_factory=list)
    roles: dict[str, Assignment]
    #: The plant versions a scenario of this mode may run (E08.11: the ROM
    #: comparison admits the simulator's identified-VE plant beside the
    #: contract's). Empty: the contract's ``plant_version`` only. Each must be
    #: a version a subsystem's implementation declares.
    plant_versions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _group(self) -> Mode:
        if (self.score_group == "state_estimation") != bool(self.assimilates):
            raise ValueError(
                f"mode {self.id}: only a state_estimation mode assimilates observations, "
                "and it must name each one"
            )
        return self

    def role(self, quantity: str) -> str:
        return self.roles[quantity].role

    def computed(self) -> list[str]:
        return [q for q, a in self.roles.items() if a.role in COMPUTED]


# -- the contract ---------------------------------------------------------------------


class SimContract(StrictModel):
    schema_version: Literal[1]
    contract_version: int = Field(ge=1)
    name: Literal["engine_sim_contract"]
    plant_version: str = Field(min_length=1)
    units: list[Unit] = Field(min_length=1)
    clocks: list[Clock] = Field(min_length=1)
    ecu_schedule: EcuSchedule
    solver: Solver
    events: list[Event] = Field(default_factory=list)
    hardware_configurations: list[HardwareConfiguration] = Field(min_length=1)
    quantities: list[Quantity] = Field(min_length=1)
    modes: list[Mode] = Field(min_length=1)
    #: E07.5: the plant's stages. When declared, every plant and actuator
    #: quantity belongs to exactly one.
    subsystems: list[Subsystem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> SimContract:
        _unique("unit", [u.id for u in self.units])
        _unique("clock", [c.id for c in self.clocks])
        _unique("event", [e.id for e in self.events])
        _unique("quantity", [q.id for q in self.quantities])
        _unique("mode", [m.id for m in self.modes])
        _unique("hardware configuration", [h.id for h in self.hardware_configurations])
        clocks = {c.id: c for c in self.clocks}
        _check_clocks(self, clocks)
        units = {u.id for u in self.units}
        by_id = {q.id: q for q in self.quantities}
        for q in self.quantities:
            _check_quantity(q, by_id, units, clocks)
        _check_hardware_periods(self.hardware_configurations)
        builds = {h.id for h in self.hardware_configurations}
        for h in self.hardware_configurations:
            stray = sorted(set(h.plant_stand_ins) - (builds - {h.id}))
            if stray:
                raise ValueError(f"hardware {h.id}: plant_stand_ins {stray} are not other builds")
        for h in self.hardware_configurations:
            _unique(f"{h.id} parameter", [p.id for p in h.parameters])
            stray = [p.units for p in h.parameters if p.units not in units]
            if stray:
                raise ValueError(f"hardware {h.id}: undeclared units {stray}")
        events = {e.id for e in self.events}
        open_loop = [m.kind for m in self.modes if m.score_group == "open_loop"]
        if sorted(open_loop) != sorted(FOUR_MODES):
            raise ValueError(
                f"open-loop modes must be exactly one of each of {list(FOUR_MODES)}, "
                f"got {open_loop}"
            )
        for mode in self.modes:
            _check_mode(mode, by_id, events)
        _check_subsystems(self, by_id)
        _check_mode_plant_versions(self)
        _check_unstated(self)
        return self

    def admitted_plant_versions(self, mode: Mode) -> list[str]:
        """The plant versions a scenario of ``mode`` may run: its own list, or
        the contract's ``plant_version`` alone."""
        return list(mode.plant_versions) or [self.plant_version]

    def subsystem(self, subsystem_id: str) -> Subsystem:
        found = next((s for s in self.subsystems if s.id == subsystem_id), None)
        if found is None:
            raise SimulationRefusalError(
                "subsystem_undeclared", f"the contract declares no subsystem {subsystem_id!r}"
            )
        return found

    def subsystem_of(self, quantity_id: str) -> Subsystem | None:
        """The subsystem that computes ``quantity_id`` (``None`` for an ECU,
        sensor, environment or driver quantity)."""
        return next((s for s in self.subsystems if quantity_id in s.computes), None)

    def quantity(self, quantity_id: str) -> Quantity:
        found = next((q for q in self.quantities if q.id == quantity_id), None)
        if found is None:
            raise KeyError(quantity_id)
        return found

    def mode(self, mode_id: str) -> Mode:
        found = next((m for m in self.modes if m.id == mode_id), None)
        if found is None:
            raise SimulationRefusalError("mode_undeclared", f"the contract declares no {mode_id!r}")
        return found

    def hardware_at(self, when: datetime) -> HardwareConfiguration | None:
        """The configuration a recording starting at ``when`` was made on;
        ``None`` in a gap between two (periods never overlap)."""
        return next((h for h in self.hardware_configurations if h.covers(when)), None)

    def hardware(self, config_id: str) -> HardwareConfiguration:
        found = next((h for h in self.hardware_configurations if h.id == config_id), None)
        if found is None:
            raise SimulationRefusalError(
                "hardware_undeclared",
                f"the contract declares no hardware configuration {config_id!r}",
            )
        return found

    def plant_fit(self, plant_version: str) -> PlantFit:
        """The fit behind a plant version's scale. Every declared version has one."""
        fits = (f for sub in self.subsystems for f in sub.parameter_fits)
        found = next((f for f in fits if plant_version in f.plant_versions), None)
        if found is None:
            raise SimulationRefusalError(
                "plant_fit_undeclared", f"the contract records no fit of plant {plant_version!r}"
            )
        return found

    def by_manifest_node(self) -> dict[str, Quantity]:
        return {q.manifest_node: q for q in self.quantities if q.manifest_node is not None}


def recording_hardware(contract: SimContract, recording: str) -> str | None:
    """The hardware configuration ``recording`` was made on, by its start time
    (``src.session``'s one parser); ``None`` for a name with no start time or
    one in a gap between configurations."""
    parsed = classify_session_name(recording)
    if parsed is None:
        return None
    found = contract.hardware_at(parsed.started_at)
    return None if found is None else found.id


def _check_hardware_periods(configs: list[HardwareConfiguration]) -> None:
    """Two configurations are never in service at once: a recording belongs to
    one build or to none."""
    # ``None`` (since the start of the record) sorts first; the flag decides
    # before two datetimes are ever compared with it.
    ordered = sorted(
        configs,
        key=lambda h: (h.in_service_from is not None, h.in_service_from or datetime.min),
    )
    for a, b in zip(ordered, ordered[1:], strict=False):
        if a.in_service_until is None or b.in_service_from is None:
            raise ValueError(f"hardware {a.id} and {b.id} are both in service at once")
        if b.in_service_from < a.in_service_until:
            raise ValueError(
                f"hardware {b.id} starts {b.in_service_from}, before {a.id} ends "
                f"{a.in_service_until}"
            )


def _matches(pattern: str, text: str) -> bool:
    return re.fullmatch(pattern.strip("^$"), text) is not None


def _unique(what: str, ids: list[str]) -> None:
    twice = sorted({i for i in ids if ids.count(i) > 1})
    if twice:
        raise ValueError(f"duplicate {what} ids: {twice}")


def _check_clocks(contract: SimContract, clocks: dict[str, Clock]) -> None:
    schedule = contract.ecu_schedule
    ecu = clocks.get(schedule.clock)
    if ecu is None or ecu.kind != "ecu_time_task":
        raise ValueError("ecu_schedule.clock must be a declared ecu_time_task clock")
    if schedule.event_clock is not None:
        event = clocks.get(schedule.event_clock)
        if event is None or event.kind != "ecu_crank_event":
            raise ValueError("ecu_schedule.event_clock must be a declared ecu_crank_event clock")
    solver = clocks.get(contract.solver.clock)
    if solver is None or solver.kind != "solver":
        raise ValueError("solver.clock must be a declared solver clock")
    assert ecu.period_s is not None and solver.period_s is not None
    ratio = ecu.period_s / solver.period_s
    if ratio < 1 or not math.isclose(ratio, round(ratio), rel_tol=0, abs_tol=1e-9):
        raise ValueError(
            f"the solver step ({solver.period_s} s) must divide the ECU task period "
            f"({ecu.period_s} s) a whole number of times: values cross only at ECU ticks"
        )


def _check_quantity(
    q: Quantity, by_id: dict[str, Quantity], units: set[str], clocks: dict[str, Clock]
) -> None:
    if q.units not in units:
        raise ValueError(f"{q.id}: units {q.units!r} are not declared")
    for dep in q.depends_on:
        target = by_id.get(dep.quantity)
        if target is None:
            raise ValueError(f"{q.id} depends on undeclared quantity {dep.quantity!r}")
        if dep.quantity != q.id and target.kind not in ALLOWED_READS[q.kind]:
            raise ValueError(
                f"{q.id} ({q.kind}) reads {target.id} ({target.kind}): a {q.kind} quantity "
                f"reads only {sorted(ALLOWED_READS[q.kind])}; cross the boundary through a "
                "declared sensor or actuator"
            )
    if q.sensor is not None:
        if q.sensor.sample_clock not in clocks:
            raise ValueError(f"{q.id}: sample clock {q.sensor.sample_clock!r} is not declared")
        if by_id[q.sensor.measures].kind in INTEGER_KINDS:
            raise ValueError(f"{q.id}: a sensor measures a physical quantity")
    if q.actuator is not None and by_id[q.actuator.commanded_by].kind != "ecu":
        raise ValueError(f"{q.id}: an actuator is commanded by an ecu quantity")


def _check_mode(mode: Mode, by_id: dict[str, Quantity], events: set[str]) -> None:
    missing = sorted(set(by_id) - set(mode.roles))
    extra = sorted(set(mode.roles) - set(by_id))
    if missing or extra:
        raise ValueError(
            f"mode {mode.id}: every quantity has exactly one role (missing {missing}, "
            f"undeclared {extra}); use unused rather than leaving one out"
        )
    computed = set(mode.computed())
    if not any(mode.role(q) == "predicted_output" for q in by_id):
        raise ValueError(f"mode {mode.id} predicts nothing")
    for q_id in computed:
        q = by_id[q_id]
        for dep in q.depends_on:
            if mode.role(dep.quantity) == "unused":
                raise ValueError(
                    f"mode {mode.id}: {q_id} reads {dep.quantity}, which has no role here "
                    "(an undeclared input)"
                )
    # A value read from the previous step must exist at the first step: every
    # computed quantity read that way (its own state included) is initialised.
    read_late = {
        d.quantity
        for q_id in computed
        for d in by_id[q_id].depends_on
        if d.timing == "previous_step" and d.quantity in computed
    }
    for q_id in sorted(read_late):
        if mode.roles[q_id].init is None:
            raise ValueError(
                f"mode {mode.id}: {q_id} is read from the previous step, so it needs an init "
                "(missing history never defaults to cold boot or steady state)"
            )
    for q_id, assignment in mode.roles.items():
        if assignment.init is not None:
            unknown = [e for e in assignment.init.reset_on if e not in events]
            if unknown:
                raise ValueError(f"mode {mode.id}: {q_id} resets on undeclared events {unknown}")
    _check_cycles(mode, by_id, computed)
    _check_leaks(mode, by_id, computed)
    _check_mode_kind(mode, by_id, computed)


def _check_subsystems(contract: SimContract, by_id: dict[str, Quantity]) -> None:
    subsystems = contract.subsystems
    if not subsystems:
        return
    _unique("subsystem", [s.id for s in subsystems])
    hardware = {h.id for h in contract.hardware_configurations}
    owner: dict[str, str] = {}
    for sub in subsystems:
        for q_id in sub.computes:
            q = by_id.get(q_id)
            if q is None or q.kind not in ("plant", "actuator"):
                raise ValueError(
                    f"subsystem {sub.id}: computes {q_id!r}, which is not a declared plant or "
                    "actuator quantity (ECU arithmetic is the twin's, not a plant stage's)"
                )
            if q_id in owner:
                raise ValueError(f"{q_id} is computed by both {owner[q_id]} and {sub.id}")
            owner[q_id] = sub.id
        stateful = any(by_id[q].is_state for q in sub.computes if q in by_id)
        if sub.status == "built" and stateful != (sub.numerical is not None):
            raise ValueError(
                f"subsystem {sub.id}: a built subsystem that integrates a state declares its "
                "step-size refinement and conservation checks (numerical), and only such a one"
            )
        named = [r.measures for r in sub.references] + [s.quantity for s in sub.shared_inputs]
        if sub.applicability is not None:
            named += [b.quantity for b in sub.applicability.bounds]
            stray_hw = sorted(set(sub.applicability.hardware_configurations) - hardware)
            if stray_hw:
                raise ValueError(f"subsystem {sub.id}: undeclared hardware {stray_hw}")
        stray = sorted({n for n in named if n not in by_id})
        if stray:
            raise ValueError(f"subsystem {sub.id}: names undeclared quantities {stray}")
    # One measurement named by several stages (the scale ticket, the coast-downs,
    # the MAP sensor) is one thing: its availability, task and plan cannot
    # differ between them, or a standing would read whichever copy is stale.
    seen: dict[str, tuple[str, Subsystem, RequiredMeasurement]] = {}
    for sub in subsystems:
        for m in sub.required_measurements:
            key = m.model_dump_json(include={"status", "task", "plan"})
            first = seen.setdefault(m.id, (key, sub, m))
            if first[0] != key:
                raise ValueError(
                    f"measurement {m.id}: {first[1].id} and {sub.id} disagree on its status, "
                    "task or plan; one measurement is one fact"
                )
    orphans = sorted(
        q.id for q in contract.quantities if q.kind in ("plant", "actuator") and q.id not in owner
    )
    if orphans:
        raise ValueError(
            f"plant/actuator quantities {orphans} belong to no subsystem: a quantity cannot be "
            "computed by an undeclared stage"
        )
    for sub in subsystems:
        modes = {m.id for m in contract.modes}
        for im in sub.internal_models:
            owner_id = next((s.id for s in subsystems if im.quantity in s.computes), None)
            if owner_id is None or owner_id == sub.id or owner_id != im.owner:
                raise ValueError(
                    f"subsystem {sub.id}: internal model of {im.quantity!r} names owner "
                    f"{im.owner!r}, but the contract's owner is {owner_id!r} (an internal model "
                    "is of another stage's quantity)"
                )
            stray_modes = sorted(set(im.modes) - modes)
            if stray_modes:
                raise ValueError(f"subsystem {sub.id}: internal model in undeclared {stray_modes}")
            _check_internal_model(contract, sub, im, by_id)
        _check_plant_fits(contract, sub, by_id)


def _check_mode_plant_versions(contract: SimContract) -> None:
    """A mode admits only plant versions some stage implements, each once."""
    declared = {
        v
        for sub in contract.subsystems
        if sub.implementation is not None
        for v in sub.implementation.plant_versions
    } | {contract.plant_version}
    for mode in contract.modes:
        _unique(f"mode {mode.id} plant version", mode.plant_versions)
        stray = sorted(set(mode.plant_versions) - declared)
        if stray:
            raise ValueError(
                f"mode {mode.id}: admits plant versions {stray} that no stage implementation "
                "declares"
            )


def _check_unstated(contract: SimContract) -> None:
    """A boundary left unstated is computed by a declared internal model of it
    in that mode, for every plant version the mode admits: never by nothing."""
    for mode in contract.modes:
        for q_id, assignment in mode.roles.items():
            if assignment.unstated is None:
                continue
            for version in contract.admitted_plant_versions(mode):
                found = [
                    im
                    for sub in contract.subsystems
                    for im in sub.internal_models
                    if im.quantity == q_id and mode.id in im.modes and version in im.plant_versions
                ]
                if not found:
                    raise ValueError(
                        f"mode {mode.id}: {q_id} may be left unstated, but no internal model of "
                        f"it is declared for {mode.id} in plant {version}"
                    )


def _check_internal_model(
    contract: SimContract, sub: Subsystem, im: InternalModel, by_id: dict[str, Quantity]
) -> None:
    """Versions, invariants and parameter fits of one internal model."""
    declared = sub.implementation.plant_versions if sub.implementation is not None else []
    stray_versions = sorted(set(im.plant_versions) - set(declared))
    if stray_versions:
        raise ValueError(
            f"subsystem {sub.id}: internal model of {im.quantity} names plant versions "
            f"{stray_versions} its implementation does not declare"
        )
    owner = contract.subsystem(im.owner)
    owner_invariants = set(owner.applicability.invariants) if owner.applicability else set()
    if im.reconciled_by is not None and not owner_invariants <= set(im.invariants):
        raise ValueError(
            f"subsystem {sub.id}: internal model of {im.quantity} is declared reconciled but "
            f"does not hold its owner's invariants {sorted(owner_invariants - set(im.invariants))}"
        )
    for fit in im.parameter_fits:
        _check_fit(contract, fit, by_id)


def _check_plant_fits(contract: SimContract, sub: Subsystem, by_id: dict[str, Quantity]) -> None:
    declared = sub.implementation.plant_versions if sub.implementation is not None else []
    fitted = [v for fit in sub.parameter_fits for v in fit.plant_versions]
    _unique(f"{sub.id} fitted plant version", fitted)
    stray = sorted(set(fitted) - set(declared))
    if stray:
        raise ValueError(f"subsystem {sub.id}: a fit names undeclared plant versions {stray}")
    unfitted = sorted(set(declared) - set(fitted))
    if fitted and unfitted:
        raise ValueError(f"subsystem {sub.id}: no parameter fit for plant versions {unfitted}")
    for fit in sub.parameter_fits:
        _check_fit(contract, fit, by_id)


def _check_fit(contract: SimContract, fit: ParameterFit, by_id: dict[str, Quantity]) -> None:
    """The quantities, recordings, hardware and unresolved errors a fit names."""
    hardware = {h.id: h for h in contract.hardware_configurations}
    names = [*fit.identified_from, *(b.quantity for b in fit.bounds)]
    stray = sorted({n for n in names if n not in by_id})
    if stray:
        raise ValueError(f"fit of {fit.parameter}: names undeclared quantities {stray}")
    for name in fit.fitted_on:
        built_on = recording_hardware(contract, name)
        if built_on not in fit.hardware_configurations:
            raise ValueError(
                f"fit of {fit.parameter}: {name} was recorded on {built_on or 'no declared'} "
                f"hardware, not {fit.hardware_configurations}; a fit never pools two builds"
            )
    for hw_id in fit.hardware_configurations:
        if hw_id not in hardware:
            raise ValueError(f"fit of {fit.parameter}: undeclared hardware {hw_id!r}")
        params = {p.id: p for p in hardware[hw_id].parameters}
        for name in fit.inherits:
            if name not in params:
                raise ValueError(
                    f"fit of {fit.parameter}: inherits {name!r}, which {hw_id} does not declare"
                )
            if params[name].status == "known":
                raise ValueError(
                    f"fit of {fit.parameter}: inherits {name!r}, a known parameter; name the "
                    "unresolved errors the fit carries"
                )


def _check_cycles(mode: Mode, by_id: dict[str, Quantity], computed: set[str]) -> None:
    edges = {
        q: [
            d.quantity
            for d in by_id[q].depends_on
            if d.timing == "same_step" and d.quantity in computed
        ]
        for q in computed
    }
    state: dict[str, int] = {}
    trail: list[str] = []

    def visit(node: str) -> None:
        state[node] = 1
        trail.append(node)
        for nxt in edges[node]:
            if state.get(nxt) == 1:
                loop = trail[trail.index(nxt) :] + [nxt]
                raise ValueError(
                    f"mode {mode.id}: same-step cycle {' -> '.join(loop)}; break it with an "
                    "explicit previous_step state or supply one of them"
                )
            if nxt not in state:
                visit(nxt)
        trail.pop()
        state[node] = 2

    for node in sorted(computed):
        if node not in state:
            visit(node)


def leak_channels(by_id: dict[str, Quantity], computed: set[str]) -> dict[str, str]:
    """Every channel that carries (part of) a computed quantity, mapped to it:
    its scored channels and its leak-only aliases, and those of every sensor
    that measures it (the ECU's reading of a predicted lambda is still that
    lambda, whether or not the mode computes the reading)."""
    out: dict[str, str] = {}
    for q_id in sorted(computed):
        q = by_id[q_id]
        for channel in (*q.observed_as, *q.leak_aliases):
            out.setdefault(channel, q_id)
    for q in by_id.values():
        if q.sensor is not None and q.sensor.measures in computed:
            for channel in (*q.observed_as, *q.leak_aliases):
                out.setdefault(channel, q.sensor.measures)
    return out


def _check_leaks(mode: Mode, by_id: dict[str, Quantity], computed: set[str]) -> None:
    observes = leak_channels(by_id, computed)
    for q_id, assignment in mode.roles.items():
        source = assignment.source
        if assignment.role in SUPPLIED and source in observes:
            raise ValueError(
                f"mode {mode.id}: {q_id} is supplied from {source}, which observes "
                f"{observes[source]}, a quantity this mode computes (predicted-as-measured)"
            )
    for item in mode.assimilates:
        if item.quantity not in computed or item.channel not in by_id[item.quantity].observed_as:
            raise ValueError(
                f"mode {mode.id}: assimilates {item.channel} for {item.quantity}, which this "
                "mode does not compute or that channel does not observe"
            )
        if mode.roles.get(item.corrects) is None or mode.role(item.corrects) != "inferred_state":
            raise ValueError(f"mode {mode.id}: assimilation corrects {item.corrects}, not a state")


def _check_mode_kind(mode: Mode, by_id: dict[str, Quantity], computed: set[str]) -> None:
    kinds = {q: by_id[q].kind for q in by_id}
    if mode.kind == "ecu_replay":
        wrong = sorted(q for q in computed if kinds[q] != "ecu")
        if wrong:
            raise ValueError(
                f"mode {mode.id}: ECU replay computes only ECU quantities, not {wrong}"
            )
    if mode.kind == "plant_replay":
        wrong = sorted(q for q in computed if kinds[q] == "ecu")
        if wrong:
            raise ValueError(f"mode {mode.id}: plant replay computes no ECU quantity, not {wrong}")
    if mode.kind in SCENARIO_ONLY_MODES:
        measured = sorted(q for q, a in mode.roles.items() if a.role == "measured_input")
        if measured:
            raise ValueError(
                f"mode {mode.id}: a {mode.kind} takes no measured input (a recording was made "
                f"under one calibration), not {measured}"
            )
        recorded = sorted(
            q for q, a in mode.roles.items() if a.role in SUPPLIED and a.source != "scenario"
        )
        if recorded:
            raise ValueError(
                f"mode {mode.id}: a {mode.kind} supplies values from the scenario only; "
                f"{recorded} read a recorded channel (a relabelled measured input)"
            )
    for q_id, assignment in mode.roles.items():
        held = assignment.role == "prescribed_boundary" and kinds[q_id] not in FREE_BOUNDARY_KINDS
        if held != (assignment.assumption is not None):
            raise ValueError(
                f"mode {mode.id}: {q_id}: a prescribed {kinds[q_id]} quantity states the "
                "assumption it is held fixed under, and only such a quantity carries one"
            )


def load_contract(profile_dir: Path) -> tuple[SimContract, str]:
    """The profile's contract and the sha256 of its file's bytes.

    Cached by the file's identity (:func:`src.yaml_load.load_yaml_model`); the
    instance is shared, so **do not mutate it**."""
    loaded = load_yaml_model(profile_dir / CONTRACT_FILE, SimContract)
    return loaded.model, loaded.sha256


def check_against_application_model(contract: SimContract, model: ApplicationModel) -> list[str]:
    """Where the contract and the E05 manifest disagree; empty when they agree.

    The ECU schedule must be the manifest's task and cycle start; every ECU
    quantity's RAM word, where the manifest declares it, has the manifest's
    width and signedness; every ``manifest_node`` exists and writes that word."""
    problems: list[str] = []
    schedule = contract.ecu_schedule
    if schedule.application_model_task != model.schedule.function:
        problems.append(
            f"ecu_schedule task 0x{schedule.application_model_task:06X} is not the manifest's "
            f"0x{model.schedule.function:06X}"
        )
    if schedule.cycle_start != model.schedule.cycle_start:
        problems.append(
            f"cycle_start 0x{schedule.cycle_start:06X} is not the manifest's "
            f"0x{model.schedule.cycle_start:06X}"
        )
    ram = {v.address: v for v in model.ram}
    nodes = {n.id: n for n in model.nodes}
    for q in contract.quantities:
        rep = q.integer
        if rep is not None and rep.ram is not None and rep.ram in ram:
            declared = ram[rep.ram]
            if (declared.width, declared.signed) != (rep.width, rep.signed):
                problems.append(
                    f"{q.id}: 0x{rep.ram:08X} is {rep.width}-bit signed={rep.signed}, the manifest "
                    f"says {declared.width}-bit signed={declared.signed}"
                )
        if q.manifest_node is not None:
            node = nodes.get(q.manifest_node)
            if node is None:
                problems.append(f"{q.id}: manifest node {q.manifest_node!r} is not declared")
            elif rep is None or rep.ram is None or rep.ram not in node.writes:
                problems.append(f"{q.id}: {q.manifest_node} does not write its RAM word")
    problems.extend(_check_absorbed(contract, nodes))
    return problems


def _upstream(nodes: dict[str, Any], start: str) -> set[str]:
    """Every manifest node ``start`` depends on, transitively."""
    seen: set[str] = set()
    stack = list(nodes[start].depends_on)
    while stack:
        node_id = stack.pop()
        if node_id in seen or node_id not in nodes:
            continue
        seen.add(node_id)
        stack.extend(nodes[node_id].depends_on)
    return seen


def _check_absorbed(contract: SimContract, nodes: dict[str, Any]) -> list[str]:
    """A steady fixed point absorbs only dynamics that feed its own quantity,
    and only when the manifest implements that quantity's node: an absorbed
    filter on another path, or a fixed point nothing computes, is a claim
    without a computation behind it."""
    problems: list[str] = []
    for mode in contract.modes:
        for qid, assignment in mode.roles.items():
            init = assignment.init
            if init is None or not init.absorbs:
                continue
            node_id = contract.quantity(qid).manifest_node
            if node_id is None or node_id not in nodes:
                problems.append(f"{mode.id}.{qid}: absorbs nodes but has no manifest node")
                continue
            if nodes[node_id].twin != "implemented":
                problems.append(
                    f"{mode.id}.{qid}: absorbs into {node_id}, which the manifest does not "
                    "implement (no fixed point is computed)"
                )
            upstream = _upstream(nodes, node_id)
            for absorbed in init.absorbs:
                if absorbed not in upstream:
                    problems.append(
                        f"{mode.id}.{qid}: absorbed {absorbed!r} is not upstream of {node_id}"
                    )
    return problems


# -- scenarios and provenance ---------------------------------------------------------


class EcuIdentity(StrictModel):
    """The exact controller a run uses."""

    program_id: str = Field(min_length=1)
    image_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    #: The active map slot; ``None`` when it could not be resolved.
    slot: int | None = Field(default=None, ge=1)
    slot_source: Literal["observed_checkpoint", "default_slot", "registry", "unresolved"]

    @model_validator(mode="after")
    def _slot(self) -> EcuIdentity:
        if (self.slot is None) != (self.slot_source == "unresolved"):
            raise ValueError("slot is None exactly when slot_source is unresolved")
        return self


class PlantIdentity(StrictModel):
    version: str = Field(min_length=1)
    hardware_configuration: str = Field(min_length=1)
    #: Parameter id -> evidence id (or ``unmeasured``) for this run's values.
    parameter_evidence: dict[str, str] = Field(default_factory=dict)


class SuppliedValue(StrictModel):
    """A boundary or initial value: a number in the quantity's units, or a
    channel it is read from, with where it came from."""

    value: float | None = None
    channel: str | None = Field(default=None, pattern=_CHANNEL)
    source: str = Field(min_length=1)

    @model_validator(mode="after")
    def _one(self) -> SuppliedValue:
        if (self.value is None) == (self.channel is None):
            raise ValueError("give exactly one of value and channel")
        return self


class Scenario(StrictModel):
    contract_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    mode: str
    #: One controller, or two (baseline then candidate) for a ROM comparison.
    ecu: list[EcuIdentity] = Field(default_factory=list, max_length=2)
    plant: PlantIdentity | None = None
    boundaries: dict[str, SuppliedValue] = Field(default_factory=dict)
    initial_state: dict[str, SuppliedValue] = Field(default_factory=dict)

    def scenario_hash(self) -> str:
        """sha256 of the canonical scenario: computed, never supplied."""
        return sha256_json(self.model_dump(mode="json"))

    def provenance(self) -> dict[str, Any]:
        return {
            "scenario_sha256": self.scenario_hash(),
            "contract_sha256": self.contract_sha256,
            "mode": self.mode,
            "ecu": [e.model_dump() for e in self.ecu],
            "plant": None if self.plant is None else self.plant.model_dump(),
        }


def check_scenario(contract: SimContract, contract_sha256: str, scenario: Scenario) -> Mode:
    """The scenario's mode, or a refusal naming what it cannot evaluate."""
    if scenario.contract_sha256 != contract_sha256:
        raise SimulationRefusalError(
            "contract_mismatch", "the scenario was written against another contract file"
        )
    mode = contract.mode(scenario.mode)
    kinds = {q.id: q.kind for q in contract.quantities}
    computed = set(mode.computed())
    needs_ecu = mode.kind != "plant_replay"
    needs_plant = any(kinds[q] in ("plant", "actuator") for q in computed)
    wanted = 2 if mode.kind == "conditional_rom_comparison" else (1 if needs_ecu else 0)
    if len(scenario.ecu) != wanted:
        raise SimulationRefusalError(
            "ecu_identity_count",
            f"{mode.kind} needs {wanted} ECU identities, got {len(scenario.ecu)}",
        )
    for ecu in scenario.ecu:
        if ecu.slot is None:
            raise SimulationRefusalError(
                "active_slot_unresolved",
                f"image {ecu.image_sha256[:12]}...: the active map slot is not known, so the "
                "tables the ECU reads are not known",
            )
    if len({e.program_id for e in scenario.ecu}) > 1:
        raise SimulationRefusalError(
            "program_mismatch", "a ROM comparison runs one program's decode on both images"
        )
    if needs_plant:
        if scenario.plant is None:
            raise SimulationRefusalError("plant_identity_missing", f"{mode.id} computes the plant")
        admitted = contract.admitted_plant_versions(mode)
        if scenario.plant.version not in admitted:
            raise SimulationRefusalError(
                "plant_version_mismatch",
                f"scenario plant {scenario.plant.version}; {mode.id} admits {admitted} "
                f"(contract {contract.plant_version})",
            )
        hardware = contract.hardware(scenario.plant.hardware_configuration)
        declared = {p.id for p in hardware.parameters}
        stray = sorted(set(scenario.plant.parameter_evidence) - declared)
        if stray:
            raise SimulationRefusalError(
                "parameter_undeclared", f"{hardware.id} declares no parameters {stray}"
            )
    supplied = {q for q, a in mode.roles.items() if a.role in SUPPLIED}
    stray = sorted(set(scenario.boundaries) - supplied)
    if stray:
        raise SimulationRefusalError(
            "boundary_not_supplied_here", f"{mode.id} computes or ignores {stray}"
        )
    scenario_fed = sorted(
        q
        for q, a in mode.roles.items()
        if a.source == "scenario" and a.unstated is None and q not in scenario.boundaries
    )
    if scenario_fed:
        raise SimulationRefusalError(
            "boundary_missing", f"{mode.id} needs scenario values for {scenario_fed}"
        )
    if mode.kind in SCENARIO_ONLY_MODES:
        recorded = sorted(
            q
            for q, v in (*scenario.boundaries.items(), *scenario.initial_state.items())
            if v.channel is not None
        )
        if recorded:
            raise SimulationRefusalError(
                "recorded_value_refused",
                f"a {mode.kind} takes stated values only (a recording was made under one "
                f"calibration); {recorded} name a channel",
            )
    leaks = leak_channels({q.id: q for q in contract.quantities}, computed)
    for q_id, value in scenario.boundaries.items():
        source = mode.roles[q_id].source
        if value.channel is not None and value.channel in leaks:
            raise SimulationRefusalError(
                "predicted_as_measured",
                f"{q_id} is read from {value.channel}, which carries {leaks[value.channel]}, "
                f"a quantity {mode.id} computes",
            )
        if source != "scenario" and value.channel != source:
            raise SimulationRefusalError(
                "boundary_source_mismatch", f"{q_id} is read from {source} in {mode.id}"
            )
    checkpointed = sorted(
        q
        for q, a in mode.roles.items()
        if a.init is not None and a.init.method in ("observed_checkpoint", "prescribed")
    )
    missing = [q for q in checkpointed if q not in scenario.initial_state]
    if missing:
        raise SimulationRefusalError(
            "initial_state_missing",
            f"{mode.id} starts {missing} from a checkpoint or stated value; none was given "
            "(missing history never defaults to cold boot or steady state)",
        )
    stray = sorted(set(scenario.initial_state) - set(checkpointed))
    if stray:
        raise SimulationRefusalError(
            "initial_state_not_declared", f"{mode.id} does not initialise {stray} from a value"
        )
    return mode


def score_group(contract: SimContract, mode_id: str) -> ScoreGroup:
    """Which score group a result of ``mode_id`` belongs to: open-loop and
    state-estimation scores are never pooled."""
    return contract.mode(mode_id).score_group


__all__ = [
    "CONTRACT_FILE",
    "FOUR_MODES",
    "Assignment",
    "EcuIdentity",
    "Mode",
    "PlantIdentity",
    "Quantity",
    "Scenario",
    "SimContract",
    "SCENARIO_ONLY_MODES",
    "SimulationRefusalError",
    "SuppliedValue",
    "Subsystem",
    "ValidationReference",
    "check_against_application_model",
    "check_scenario",
    "leak_channels",
    "load_contract",
    "recording_hardware",
    "score_group",
]
