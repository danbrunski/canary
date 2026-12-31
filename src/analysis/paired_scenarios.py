"""Paired tuning scenarios: one baseline ROM, one candidate, nothing else different (E07.6).

A :class:`PairedScenario` is *one* object holding the hardware/plant identity,
the prescribed operating points (the driver scenario and environment) and the
declared learned state; both ROMs run from it, so the two sides cannot differ
in anything but the image and the events the change itself implies. Each point
becomes a contract :class:`~src.analysis.sim_contract.Scenario` and passes
:func:`~src.analysis.sim_contract.check_scenario`, so a recorded channel, a
supplied value for a quantity the mode computes, or a mismatched contract is
refused by the contract's own names.

What it computes, per point and per ROM, in this slice (warm, steady,
prescribed rpm and airflow):

* BFS at its steady fixed point from the prescribed airflow, rpm and the
  stated throttle-model fill byte, through each image's own K, Fuel Comp and
  axes (:mod:`src.analysis.paired_steady`, the manifest's implemented
  ``base_fuel_schedule``), so a Fuel Comp, K or axis edit is computed rather
  than conditioned on. A point's airflow is the *base* ROM's report: it goes
  back through the base's MAF curve to the sensor reading and out through the
  candidate's, so a curve edit moves the airflow the candidate works with and
  everything after it (E09.8);
* the Target AFR lookup (the twin's decoded kernel, :mod:`src.analysis.target_phi`)
  at the load input X computed from that BFS by the ECM's own formula;
* the injector pulse word (the decoded chain, :mod:`src.analysis.injector_pulse`)
  with each image's own pulse-chain calibration, at the stated trims in open
  loop and at the trim's fixed point in closed loop (the candidate holds the
  base's metered open time while its target phi is unchanged);
* delivered lambda and fuel per event from the frozen E07.3 plant, on the
  point's own airflow under both ROMs: a MAF curve edit changes what the ECM
  believes, never the air.

What it makes impossible rather than documented:

* **No recorded post-change value feeds a prediction.** Comparisons and
  rollouts take stated values only (the contract's ``recorded_value_refused``);
  a stated value whose ``source`` names a recording is refused here too.
  Quantities the mode computes -- BFS, the trims in a rollout, airflow and rpm
  in a rollout -- cannot be supplied (``boundary_not_supplied_here``).
* **Conditioning is not holding fixed.** The fill byte ``0xFFFF118A`` (throttle
  area, idle air and purge) is not computed, so the comparison is *conditional
  on* a stated byte, shared by both ROMs. That is allowed only where the change
  does not reach the quantity (:func:`src.analysis.rom_effects.compare_roms`);
  a change that reaches it (a fill-curve edit) leaves every output downstream
  unresolved, named ``conditioned_on_changed_path:<quantity>``. A quantity the
  slice computes (BFS, X) cannot be stated at all (``conditioning_not_allowed``).
* **Learned state is declared, with its resets.** Both runs start from the
  same stated trims; an event the scenario declares for the candidate (the
  flash, ``ecu_reflash``) resets what the contract says it resets, to the
  trim's neutral value. Relearning is not modelled.
* **Unsupported is not unchanged.** An output is ``unsupported`` only where it
  has no number, or one that belongs to something else (:func:`withholds`); a
  doubt about a number (closed-loop trim, a short pulse, an unqualified
  regime) is a caveat that rides on it (:data:`CAVEAT_REASONS`; operator,
  2026-12-27). :func:`rank_as_improvement` ranks on the same split.
  Searching over settings is :mod:`src.analysis.tune_sweep`.
* **Synthetic output stays synthetic.** A result is labelled ``simulation``;
  its traces carry a ``_sim-*`` session name, which plant identification and
  evaluation refuse (``synthetic_as_observed``) and the memory ledger refuses
  as evidence (``SyntheticIsolationError``).
"""

from __future__ import annotations

import functools
import math
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Literal, cast

import numpy as np
import pandas as pd

from src.analysis.air_charge_twin import maf_curve_sha256
from src.analysis.ecu_application import ApplicationModel
from src.analysis.fuel_plant import (
    DELAY_PARAMETER,
    LUMPED_SCALE,
    MANIFOLD_READS,
    MAP_OUTSIDE_VE_FIT,
    PLANT_FILE,
    VE_PARAMETER,
    FuelPlantProfile,
    FuelPlantRefusalError,
    PlantInputs,
    Qualification,
    ResolvedParameters,
    VeCurve,
    load_b06,
    load_fuel_plant,
    plant_files,
    plant_qualification,
    resolve_parameters,
    sensitivity_cases,
)
from src.analysis.injector_pulse import (
    INJECTOR_TABLES,
    MINIMUM_PULSE_TABLE,
    PULSE_COUNT_MS,
    SHORT_PULSE_TABLES,
    PulseChainCalibration,
    final_pulse,
)
from src.analysis.paired_run import (
    check_run_inputs,
    learned_state,
    plant_unresolved,
)
from src.analysis.paired_steady import (
    BFS_OUTPUT,
    COMPUTED_HERE,
    ECU_RUNNER_OUTPUTS,
    FILL_BYTE,
    PULSE_CHAIN_NODE,
    REV_LIMITER_CUTS,
    SETPOINT_MOVED,
    TRIM_AUTHORITY_UNDECODED,
    TWIN_OUTPUT,
    SteadyCoverage,
    closed_loop_k,
    closed_loop_trim_pending,
    conditionable_node,
    ecu_output_gate,
    rev_limiter_cut_rpm,
    steady_coverage,
    total_trim_pct,
    trim_k,
)
from src.analysis.plant_validation import InterventionVerdict
from src.analysis.rom_effects import EffectReport, _ancestors, compare_roms
from src.analysis.rom_map import DTYPE_BYTES, RomMap
from src.analysis.sim_contract import (
    EcuIdentity,
    PlantIdentity,
    Scenario,
    SimContract,
    SimulationRefusalError,
    SuppliedValue,
    load_contract,
)
from src.analysis.torque_cap import ABOVE_TORQUE_CAP, TorqueCap, cap_statement, torque_cap
from src.analysis.twin_runner import (
    SCALER_INVALID,
    SCALER_UNRESOLVED,
    ResolvedEcu,
    Stage,
    StatedPulse,
    StatedSample,
    TwinKit,
    TwinRunnerRefusalError,
    plant_predict_inputs,
    plant_stage_inputs,
    resolve_image,
    stage_order,
    stated_ecu,
    stated_plant_samples,
    stated_pulse,
    twin_kit_for_plant,
)
from src.artifact_hash import sha256_json
from src.session import SYNTHETIC_SESSION_PREFIX
from src.vehicle.tune_revisions import load_tune_revisions

#: Bump when what a result means changes. 2: BFS is computed per ROM at its
#: steady fixed point, and closed-loop points run at the trim's fixed point.
#: 3: a reason reaches only the outputs downstream of the node it names, and a
#: gate withholds the candidate per output (E08.10). 4: the plant meters the
#: final pulse after the short-pulse linearisation through the hardware
#: configuration's injector latency, the injector words are read from the
#: image as levers, and ``short_pulse_undecoded`` is
#: ``short_pulse_below_plant_floor`` (E09.9). 5: a point at or above either
#: ROM's rev cut carries ``fuel_cut:rev_limiter``, the plant's outputs name an
#: engine the plant was not identified on, the minimum pulse is read from the
#: image, and a timing-only change leaves the steady answer supported (E09.5).
#: 7: a MAF curve edit is computed instead of named as not simulated, and each
#: point says the true airflow beside what each ROM reports (E09.8).
TOOL_VERSION = "7"

#: Outputs the slice computes per point, in order.
OUTPUTS: tuple[str, ...] = (
    "base_fuel_schedule",
    "target_phi",
    "injector_pulse_ms",
    "fuel_trim_total_pct",
    "delivered_lambda",
    "fuel_per_event_g",
)
#: ECU-side outputs: no plant regime or trim fixed point gates them.
_ECU_OUTPUTS: frozenset[str] = frozenset(ECU_RUNNER_OUTPUTS)
#: The application-model output each computed one is gated on.
_TWIN_OUTPUT = TWIN_OUTPUT
#: The application-model output the steady BFS computes.
_BFS_OUTPUT = BFS_OUTPUT
#: Application-model outputs this slice computes (the rest are traced only).
_COMPUTED_TWIN_OUTPUTS: frozenset[str] = frozenset({_TWIN_OUTPUT, _BFS_OUTPUT})


@dataclass(frozen=True)
class SimKit(TwinKit):
    """Everything a paired run reads, loaded once: the twin runner's kit and
    the simulator's contract (:func:`load_kit`)."""

    contract: SimContract
    contract_sha256: str
    #: Each flashed image's sha256 -> the hardware configuration it was flashed
    #: on (``None`` in a gap between two); an image absent here never was flashed.
    build_of_image: Mapping[str, str | None]
    #: The plant declaration's file, ``<profile>/<file>``: where each working
    #: assumption a result names comes from (E08.10).
    plant_file: str = PLANT_FILE
    #: The cells of the MAF curve the plant was fitted through, where a ROM on
    #: this machine holds it (:func:`~src.analysis.rom_sim_base.with_plant_curve`).
    #: Read only when neither ROM of a pair does; checked against the contract's hash.
    plant_maf_curve: tuple[int, ...] | None = None


def _plant_declaration(
    profile_dir: Path, plant_version: str | None
) -> tuple[FuelPlantProfile, str]:
    """A plant and its declaration's ``<profile>/<file>``, loaded once.

    ``None`` is ``fuel_plant.yaml``, the version the contract runs. A named
    version must be frozen (``plant_not_frozen``): the simulator runs only a
    frozen baseline."""
    if plant_version is None:
        plant, _ = load_fuel_plant(profile_dir)
        return plant, f"{profile_dir.name}/{PLANT_FILE}"
    plant, _ = load_fuel_plant(profile_dir, plant_version)
    if plant.baseline is None or not plant.baseline.frozen:
        raise SimulationRefusalError(
            "plant_not_frozen", f"{plant_version} has no frozen baseline parameter set"
        )
    return plant, f"{profile_dir.name}/{plant_files(profile_dir)[plant_version].name}"


def load_kit(profile_dir: Path, *, plant_version: str | None = None) -> SimKit:
    """The simulator's kit from one vehicle profile, each file read once.

    ``plant_version=None`` is the plant the contract runs (``fuel_plant.yaml``);
    a name is that frozen plant instead (``plant_not_frozen`` otherwise). The
    contract still decides which versions a scenario may run, and
    :func:`~src.analysis.sim_montecarlo.load_sim_kit` is the loader that picks
    the simulator's own."""
    contract, contract_sha = load_contract(profile_dir)
    plant, plant_file = _plant_declaration(profile_dir, plant_version)
    twin_kit = twin_kit_for_plant(profile_dir, plant)
    return SimKit(
        **{f.name: getattr(twin_kit, f.name) for f in fields(TwinKit)},
        contract=contract,
        contract_sha256=contract_sha,
        plant_file=plant_file,
        build_of_image=_builds(profile_dir, contract),
    )


def _builds(profile_dir: Path, contract: SimContract) -> dict[str, str | None]:
    registry = load_tune_revisions(profile_dir / "tune_revisions.yaml")
    out: dict[str, str | None] = {}
    for rev in registry.revisions if registry is not None else ():
        if rev.image_sha256 is not None:
            build = contract.hardware_at(rev.flashed_at)
            out[rev.image_sha256] = None if build is None else build.id
    return out


def kit_for_plant(kit: SimKit, profile_dir: Path, plant_version: str | None) -> SimKit:
    """The kit with a named frozen plant version in place of the one it holds
    (``None``: the kit as it is). The contract still decides which versions a
    scenario may run."""
    if plant_version is None:
        return kit
    plant, plant_file = _plant_declaration(profile_dir, plant_version)
    return replace(
        kit, plant=plant, delay=load_b06(profile_dir, plant.delay), plant_file=plant_file
    )


MapSource = Literal["stated", "measured", "plant_model"]
#: Whose number a point's airflow is (:attr:`OperatingPoint.maf_gps_source`).
MafSource = Literal["base_report", "plant_model"]
RailSource = Literal["stated", "measured", "working_assumption"]
BatterySource = Literal["stated", "measured", "unmeasured"]
#: The rail sources a grid environment may state: a grid has no rail read (a
#: subset of :data:`RailSource`; ``tests/test_paired_vocabulary.py`` pins it).
GridRailSource = Literal["working_assumption", "stated"]
#: The reason the absolute pulse carries at a point with no voltage read.
BATTERY_UNMEASURED = "battery_voltage_unmeasured"
#: The reason delivered lambda and fuel per event carry when a side's stated
#: STFT + LTFT leave a fuel multiplier ``k`` of zero or less (a combined
#: STFT + LTFT of -100 % or less): no fuel is metered, so those outputs are
#: not a number, whatever a later short-pulse decode makes of the
#: dead-time-only pulse.
FUEL_MULTIPLIER_ZERO = "fuel_multiplier_zero"
#: The reason the plant's outputs carry where either side's metered open time
#: (final pulse less the plant's injector latency) is below the plant's
#: identified floor (``steady.min_effective_pulse_ms``): the short-pulse
#: linearisation is decoded and applied (F01.4, E09.9), but the frozen plant
#: was never identified on shorter pulses.
SHORT_PULSE_BELOW_PLANT_FLOOR = "short_pulse_below_plant_floor"
#: The same, on a side whose calibration carries no short-pulse words, so its
#: final pulse is not known (a pulse chain read without the rom map).
SHORT_PULSE_UNDECODED = "short_pulse_undecoded"
#: The rom_map tables an edit to which is a lever on the ECU's pulse at the
#: same injectors (E09.9).
INJECTOR_LEVER_TABLES: frozenset[str] = frozenset(
    {*INJECTOR_TABLES.values(), *SHORT_PULSE_TABLES, MINIMUM_PULSE_TABLE}
)
#: What a result states when the change reaches one of them.
INJECTOR_EDIT_STATEMENT = (
    "injector constants edited ({tables}): the ECU's pulse changes at the same injectors; "
    "the plant's injector (flow, latency) stays the hardware configuration's. New "
    "injectors are a new hardware configuration (engine_sim_contract.yaml), never an edit"
)
#: The rom_map table of the MAF curve, an edit to which is computed (E09.8).
MAF_CURVE_TABLE = "maf_transfer_curve"
#: What a result states when the change reaches it.
MAF_CURVE_EDIT_STATEMENT = (
    "MAF curve edited: the air through the engine is the same under both ROMs; only the "
    "airflow the ECM works out from the sensor changes. Each point's sensor reading is found "
    "from its airflow and read through the candidate's curve, and the plant burns the point's "
    "own air on both sides. In open loop the fuel follows the airflow the ECM reports, so "
    "lambda moves the other way; in closed loop the trim takes the change back and lambda "
    "holds. This takes the sensor and its housing as unchanged: a curve written for another "
    "housing puts the reported airflow right, and is not what is simulated"
)
#: What a result states when the base ROM's curve is not the one the plant's
#: scale was fitted through (the contract's ``parameter_fits``), and the points'
#: airflow is the plant's own (:attr:`OperatingPoint.maf_gps_source`).
PLANT_CURVE_CONVERTED_STATEMENT = (
    "the base ROM's MAF curve is not the one plant {plant} was fitted through: the airflow at a "
    "grid point is the plant's, so it is read through the plant's curve to the sensor reading "
    "and out through the base ROM's, and that is what the base ROM is taken to report. This "
    "takes the base's curve as a change of calibration on the sensor and housing the plant was "
    "fitted on. If it corrects for another housing, the base ROM reports the right airflow and "
    "these results are wrong"
)
#: The same, where the points' airflow is the base ROM's report.
PLANT_CURVE_STATEMENT = (
    "the base ROM's MAF curve is not the one plant {plant} was fitted through, and the points' "
    "airflow is what the base ROM reports: the plant burns that number as if its own curve had "
    "reported it, so absolute lambda and fuel are off by the difference between the two curves. "
    "The change from one ROM to the other at a stated manifold pressure is not"
)
#: The refusal where a point needs the plant's curve and no ROM at hand holds it.
PLANT_CURVE_NOT_FOUND = "plant_maf_curve_not_found"
#: What a result states when the change moves an output's timing only.
TIMING_ONLY_STATEMENT = (
    "steady: the change alters when {output} settles, never where; how late the ECM delivers "
    "a rich request is src.analysis.enrichment_replay's question"
)
#: The reason the plant's outputs carry where a ROM ran on an engine the plant
#: was not identified on (suffixed with that engine's hardware configuration).
PLANT_HARDWARE_MISMATCH = "plant_hardware_mismatch"
#: Reasons that qualify a number and never withhold it (operator, 2026-12-27:
#: "remove refusals, those are blocking progress"). The output is computed, and
#: the reason rides on it. Everything else withholds, because there is no
#: number, or the one there is belongs to something else: another engine's
#: injectors (:data:`PLANT_HARDWARE_MISMATCH`), fuel past the rev cut, a side
#: that was not computed.
CAVEAT_REASONS: frozenset[str] = frozenset(
    {
        TRIM_AUTHORITY_UNDECODED,
        SHORT_PULSE_BELOW_PLANT_FLOOR,
        SHORT_PULSE_UNDECODED,
        BATTERY_UNMEASURED,
        "regime_not_qualified",
        "regime_unsupported",
    }
)


def is_caveat(reason: str) -> bool:
    """Whether ``reason`` qualifies a number rather than withholding it: its
    code, before any ``:detail``, is in :data:`CAVEAT_REASONS`."""
    return reason.partition(":")[0] in CAVEAT_REASONS


def withholds(reasons: Iterable[str]) -> bool:
    """Whether an output carrying ``reasons`` has no number to show. The one
    rule behind every ``supported`` / ``unsupported`` status (the paired run,
    the Monte Carlo and its cells)."""
    return any(not is_caveat(r) for r in reasons)


#: The reason a result run on drawn plant parameters carries in ranking.
OVERRIDES_NOT_FROZEN = "plant_overrides_not_frozen"


@dataclass(frozen=True)
class OperatingPoint:
    """One prescribed steady point. Every value is stated, none read from a recording."""

    rpm: float
    #: The airflow the plant burns under both ROMs, whatever each reports for
    #: it (E09.8). :attr:`maf_gps_source` says whose number it is.
    maf_gps: float
    baro_kpa: float
    iat_c: float
    coolant_c: float
    battery_v: float
    rail_kpa: float
    map_kpa: float
    throttle_pct: float
    #: The pedal-enrichment flag byte (its inputs are not traced: stated).
    pedal_flag: int
    #: Shared values of computed-but-unmodelled ECU quantities, by contract
    #: quantity id (the fill byte ``fuel_comp_load_byte``, raw counts). Both
    #: ROMs see the same value, so it is refused for any quantity the change
    #: reaches, and for a quantity this slice computes (BFS, X).
    conditioned: Mapping[str, float]
    #: Where the numbers come from (a design, a grid): never a recording.
    source: str
    #: How ``map_kpa`` is had. ``stated``/``measured``: a boundary, held for
    #: every plant parameter set. ``plant_model``: not a boundary at all -- the
    #: plant's own manifold model computes it from the airflow on each run, so
    #: a VE draw moves it (``map_kpa`` is then unused; the contract's
    #: ``unstated: internal_model`` lets the scenario leave it out).
    map_kpa_source: MapSource = "stated"
    #: How ``rail_kpa`` is had. ``working_assumption``: no rail reading, so
    #: the plant runs its rail working assumption (drawn in a Monte Carlo) and
    #: ``rail_kpa`` is only the boundary's stated working value.
    rail_kpa_source: RailSource = "stated"
    #: ``unmeasured``: no module-voltage read; ``battery_v`` is a stated
    #: stand-in. Only the absolute pulse (its dead time) reads it, so that
    #: output alone is unsupported (``battery_voltage_unmeasured``).
    battery_v_source: BatterySource = "stated"
    #: Whose number ``maf_gps`` is. ``base_report``: what the base ROM reports
    #: (a drive's read, a stated reading). ``plant_model``: worked out from a
    #: manifold pressure by the plant's model, so it is what the MAF curve the
    #: plant was fitted through would report; what the base reports for the
    #: same air is another number when its curve is another (:func:`pair_sides`).
    maf_gps_source: MafSource = "base_report"

    @property
    def sources(self) -> tuple[str, str, str, str]:
        return (
            self.map_kpa_source,
            self.rail_kpa_source,
            self.battery_v_source,
            self.maf_gps_source,
        )

    @property
    def sources_stated(self) -> bool:
        """Every source is the default (the point predates them, E07.6)."""
        return self.sources == ("stated", "stated", "stated", "base_report")


@dataclass(frozen=True)
class LearnedState:
    """The declared initial learned/adaptive state, shared by both runs."""

    stft_pct: float
    ltft_pct: float
    throttle_closed_learned: float
    idle_air_learned: float
    evap_purge_area: float
    source: str


#: Contract boundary quantity -> how a point or the learned state supplies it.
_POINT_FIELDS: dict[str, str] = {
    "barometric_pressure": "baro_kpa",
    "intake_air_temperature": "iat_c",
    "battery_voltage": "battery_v",
    "engine_speed": "rpm",
    "coolant_temperature": "coolant_c",
    "manifold_pressure": "map_kpa",
    "mass_air_flow": "maf_gps",
    "fuel_rail_pressure": "rail_kpa",
    "throttle_position_actual": "throttle_pct",
    "pedal_flag": "pedal_flag",
}
_LEARNED_FIELDS: dict[str, str] = {
    "stft_b1": "stft_pct",
    "ltft_b1": "ltft_pct",
    "throttle_closed_learned": "throttle_closed_learned",
    "idle_air_learned": "idle_air_learned",
    "evap_purge_area": "evap_purge_area",
}


@dataclass(frozen=True)
class PairedScenario:
    """Baseline and candidate ROMs under one hardware set, one driver scenario,
    one environment and one declared initial state.

    ``candidate_events`` are what the change itself implies for the candidate
    run (``ecu_reflash``: the flash resets what the contract resets on it)."""

    mode: str
    base: EcuIdentity
    candidate: EcuIdentity
    plant: PlantIdentity
    points: tuple[OperatingPoint, ...]
    learned: LearnedState
    candidate_events: tuple[str, ...] = ()
    #: Extra stated boundaries by contract quantity id (a rollout's driver and
    #: road inputs). A value for a quantity the mode computes is refused.
    extra_boundaries: Mapping[str, SuppliedValue] = field(default_factory=dict)
    initial_state: Mapping[str, SuppliedValue] = field(default_factory=dict)

    def contract_scenarios(self, contract: SimContract, contract_sha256: str) -> list[Scenario]:
        """The contract scenarios for every point: one holding both ECU identities
        in a ROM comparison, one per ROM in a rollout (which runs one ECU)."""
        if contract.mode(self.mode).kind == "conditional_rom_comparison":
            sides = [[self.base, self.candidate]]
        else:
            sides = [[self.base], [self.candidate]]
        out = []
        for point, ecus in ((p, e) for p in self.points for e in sides):
            boundaries: dict[str, SuppliedValue] = {
                q: SuppliedValue(value=float(getattr(point, f)), source=point.source)
                for q, f in _POINT_FIELDS.items()
                if not (q == "manifold_pressure" and point.map_kpa_source == "plant_model")
            }
            boundaries.update(
                {
                    q: SuppliedValue(
                        value=float(getattr(self.learned, f)), source=self.learned.source
                    )
                    for q, f in _LEARNED_FIELDS.items()
                }
            )
            boundaries.update(self.extra_boundaries)
            out.append(
                Scenario(
                    contract_sha256=contract_sha256,
                    mode=self.mode,
                    ecu=ecus,
                    plant=self.plant,
                    boundaries=boundaries,
                    initial_state=dict(self.initial_state),
                )
            )
        return out

    def scenario_hash(self, contract: SimContract, contract_sha256: str) -> str:
        """sha256 over every point's contract scenario, the conditioning and the events."""
        payload = {
            "scenarios": [
                s.scenario_hash() for s in self.contract_scenarios(contract, contract_sha256)
            ],
            "conditioned": [dict(sorted(p.conditioned.items())) for p in self.points],
            "candidate_events": list(self.candidate_events),
        }
        if not all(p.sources_stated for p in self.points):
            payload["boundary_sources"] = [list(p.sources) for p in self.points]
        # compact=False: scenario_sha256 in stored result.json and synthetic session names
        return sha256_json(payload, compact=False)


# -- affected cells -----------------------------------------------------------------------


def affected_cells(base: bytes, candidate: bytes, rom_map: RomMap) -> list[dict[str, Any]]:
    """Every mapped table cell whose bytes differ, with its raw old and new value."""
    out: list[dict[str, Any]] = []
    for table in rom_map.tables:
        width = DTYPE_BYTES[table.dtype]
        for slot in rom_map.table_slots(table):
            start = rom_map.table_address(table, slot)
            for k in range(table.rows * table.cols):
                at = start + k * width
                old, new = base[at : at + width], candidate[at : at + width]
                if old != new:
                    out.append(
                        {
                            "table": table.id,
                            "slot": slot,
                            "row": k // table.cols,
                            "col": k % table.cols,
                            "old": int.from_bytes(old, "big"),
                            "new": int.from_bytes(new, "big"),
                        }
                    )
    return out


# -- plant parameters -------------------------------------------------------------------------


def plant_parameters(
    kit: SimKit, overrides: Mapping[str, float] | None = None
) -> ResolvedParameters:
    """The frozen plant's parameters with ``overrides`` applied (E08.3's hook).

    A working assumption moves inside its bracket through
    :func:`~src.analysis.fuel_plant.resolve_parameters`, which refuses
    anything else. The lumped identified scale (:data:`~src.analysis.fuel_plant.LUMPED_SCALE`)
    has no bracket: it moves inside the frozen baseline's own bootstrap
    interval, the measured spread a Monte Carlo draws it from. A name the
    plant does not read is refused (``override_unknown``), as is a value
    outside its bracket or interval (``override_outside_bracket``). No
    overrides is exactly ``resolve_parameters`` with none."""
    if not overrides:
        return resolve_parameters(kit.plant, kit.delay)
    unknown = sorted(set(overrides) - set(kit.plant.reads()))
    if unknown:
        raise SimulationRefusalError(
            "override_unknown",
            f"{unknown} are not parameters plant {kit.plant.plant_version} reads",
        )
    baseline = kit.plant.baseline
    measured = baseline.intervals if baseline is not None else {}
    bracketed = {k: float(v) for k, v in overrides.items() if k not in measured}
    try:
        params = resolve_parameters(kit.plant, kit.delay, overrides=bracketed)
    except FuelPlantRefusalError as exc:
        if exc.reason == "override_outside_bracket":
            raise SimulationRefusalError(exc.reason, str(exc)) from exc
        raise
    identified: dict[str, float] = {}
    for pid in sorted(set(overrides) & set(measured)):
        lo, hi = measured[pid]
        value = float(overrides[pid])
        if not lo <= value <= hi:
            raise SimulationRefusalError(
                "override_outside_bracket",
                f"{pid}={value} outside the frozen baseline's interval ({lo}, {hi})",
            )
        identified[pid] = value
    if identified:
        params = replace(params, values={**params.values, **identified})
    return params


# -- running ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class PairSide:
    """One ROM of the pair: its ECU as the twin runner resolves it, the paired
    reasons its refusals carry, and the LTFT it runs at."""

    ecu: ResolvedEcu
    reasons: tuple[str, ...]
    ltft_pct: float
    #: The base ROM's MAF curve, which every point's airflow is stated through
    #: (:func:`pair_side`); ``None`` where its calibration did not resolve.
    stated_curve: tuple[int, ...] | None
    #: The curve a ``plant_model`` point's airflow is stated through, set by
    #: :func:`pair_sides`. ``None``: such a point has no sensor reading.
    plant_curve: tuple[int, ...] | None = field(default=None, kw_only=True)
    #: Where this ROM's rev limiter can start cutting (``rev_limiter_cut_rpm``).
    rev_cut_rpm: float | None = None
    #: This ROM's torque cap, as a throttle ceiling (:mod:`src.analysis.torque_cap`).
    cap: TorqueCap | None = None
    #: Why the plant cannot answer for this ROM's engine (:func:`plant_build_reason`).
    plant_reasons: tuple[str, ...] = ()


#: The order a side names its calibration refusals in (sorted on the way out).
_SIDE_CALIBRATIONS: tuple[str, ...] = ("target_table", "pulse_chain", "air_charge")


def pair_side(
    kit: SimKit,
    image: bytes,
    identity: EcuIdentity,
    ltft_pct: float,
    label: str,
    *,
    base: PairSide | None,
) -> PairSide:
    """One ROM by the twin runner's own constructor
    (:func:`~src.analysis.twin_runner.resolve_image`); a refusal is named
    ``<label>_<calibration>:<reason>``, the paired result's name for it.

    ``base`` is the pair's base side, whose MAF curve the points' airflow is
    stated through; ``None`` when this side is the base."""
    assert identity.slot is not None
    ecu = resolve_image(
        kit, image, image_sha256=identity.image_sha256, slot=identity.slot, rom_levers=True
    )
    reasons = tuple(
        f"{label}_{cal}:{ecu.refusals[cal]}" for cal in _SIDE_CALIBRATIONS if cal in ecu.refusals
    )
    build = plant_build_reason(kit, identity.image_sha256)
    return PairSide(
        ecu,
        reasons,
        ltft_pct,
        base.stated_curve if base is not None else None if ecu.air is None else ecu.air.maf_curve,
        rev_cut_rpm=rev_limiter_cut_rpm(image, kit.rom_map, kit.model, identity.slot),
        cap=torque_cap(image, kit.rom_map, kit.model, identity.slot),
        plant_reasons=() if build is None else (f"{label}_{build}",),
    )


def plant_build_reason(kit: SimKit, image_sha256: str) -> str | None:
    """Why the kit's plant does not describe the engine a flashed ROM ran on, or
    ``None``. The build is the contract's hardware configuration in service when
    the image was flashed (``tune_revisions.yaml``); it must be the plant's own
    or one that names the plant's as a stand-in. An image never flashed has no
    build of its own: the comparison's other side carries it."""
    build = kit.build_of_image.get(image_sha256)
    if build is None:
        return None
    own = kit.plant.hardware_configuration
    if build == own or own in kit.contract.hardware(build).plant_stand_ins:
        return None
    return f"{PLANT_HARDWARE_MISMATCH}:{build}"


def _rpm_quantum(contract: SimContract) -> float:
    q = contract.quantity("rpm_word")
    assert q.sensor is not None and q.sensor.quantization is not None
    return q.sensor.quantization


def rpm_word(rpm: float, contract: SimContract) -> int:
    """The ECM's engine-speed word for a stated rpm: ``round(rpm / quantum)``,
    the contract's ``rpm_word`` quantization. The one conversion the paired
    run and anything placing its points (E08.4's cells) share."""
    return int(round(rpm / _rpm_quantum(contract)))


def pair_sides(
    kit: SimKit,
    scenario: PairedScenario,
    base_image: bytes,
    candidate_image: bytes,
    learned: Mapping[str, Any],
    points: Sequence[OperatingPoint],
) -> tuple[PairSide, PairSide]:
    """Both ROMs of a pair, with the MAF curves their points' airflow is stated
    through: the one constructor both entry points use."""
    base = pair_side(kit, base_image, scenario.base, learned["base"]["ltft_pct"], "base", base=None)
    candidate = pair_side(
        kit,
        candidate_image,
        scenario.candidate,
        learned["candidate"]["ltft_pct"],
        "candidate",
        base=base,
    )
    if not any(p.maf_gps_source == "plant_model" for p in points):
        return base, candidate
    curve = _plant_curve(kit, base, candidate)
    return replace(base, plant_curve=curve), replace(candidate, plant_curve=curve)


def _plant_curve(kit: SimKit, base: PairSide, candidate: PairSide) -> tuple[int, ...] | None:
    """The MAF curve the plant was fitted through, from the first ROM that holds
    it: known by its hash in the contract, never by which ROM it came from.
    ``None`` where the base's calibration did not resolve: it computes nothing."""
    if base.ecu.air is None:
        return None
    wanted = kit.contract.plant_fit(kit.plant.plant_version).maf_curve_sha256
    held = [side.ecu.air.maf_curve for side in (base, candidate) if side.ecu.air is not None]
    if kit.plant_maf_curve is not None:
        held.append(kit.plant_maf_curve)
    found = next((c for c in held if maf_curve_sha256(c) == wanted), None)
    if found is None:
        raise SimulationRefusalError(
            PLANT_CURVE_NOT_FOUND,
            f"the base ROM's MAF curve is not the one plant {kit.plant.plant_version} was fitted "
            "through, so what it reports at a grid point's airflow takes that curve too, and no "
            f"ROM at hand holds it (sha256 {wanted[:12]}...). Add a tune with the original curve "
            "to the ROM library (on the command line, a recorded tune in a --rom-dir or "
            "$CANARY_ROM_DIRS directory), or simulate from a base that has it",
        )
    return found


def stated_sample(
    kit: SimKit, side: PairSide, point: OperatingPoint, load_byte: float
) -> StatedSample:
    """A prescribed point as the twin runner's stated-input source for one
    ROM: the values each stage reads, at the stated fill byte."""
    return StatedSample(
        rpm=point.rpm,
        rpm_word=rpm_word(point.rpm, kit.contract),
        maf_gps=point.maf_gps,
        maf_curve=(
            side.plant_curve if point.maf_gps_source == "plant_model" else side.stated_curve
        ),
        load_byte=int(load_byte),
        flag=point.pedal_flag,
        battery_v=point.battery_v,
        baro_kpa=point.baro_kpa,
        iat_c=point.iat_c,
    )


#: The runner's stated-stage refusals under the names a paired result has
#: always carried (W09 renders them): mapped here, never renamed on either side.
_STAGE_REASON_PREFIX: dict[str, str] = {
    "base_fuel_schedule_word": "steady_bfs",
    "target_equiv_ratio": "target_lookup",
}
_SCALER_REASONS: dict[str, str] = {
    SCALER_UNRESOLVED: "load_point_scaler_unresolved",
    SCALER_INVALID: "load_point_scaler_invalid",
}


def _paired_reason(stage: str, reason: str) -> str | None:
    """The paired name of a stated stage's refusal; ``None`` for a missing
    calibration, which the side's own reasons already name."""
    if reason in _SCALER_REASONS:
        return _SCALER_REASONS[reason]
    if reason.startswith("calibration_unresolved:"):
        return None
    return f"{_STAGE_REASON_PREFIX[stage]}:{reason}"


def ecu_chain(
    kit: SimKit, stages: tuple[Stage, ...], side: PairSide, point: OperatingPoint
) -> dict[str, Any]:
    """One ROM at one point, ECU side: the twin runner's ECU stages on the
    point (:func:`~src.analysis.twin_runner.stated_ecu`), steady BFS, X and
    the phi word, or why not."""
    out: dict[str, Any] = {name: None for name in OUTPUTS}
    out["reasons"] = list(side.reasons)
    out["plant_reasons"] = side.plant_reasons
    if side.rev_cut_rpm is not None and point.rpm >= side.rev_cut_rpm:
        out["reasons"].append(REV_LIMITER_CUTS)
    if side.cap is not None and side.cap.holds_out(point.rpm, point.throttle_pct):
        out["reasons"].append(ABOVE_TORQUE_CAP)
    out["target_phi_word"] = None
    load = point.conditioned.get(FILL_BYTE)
    if load is None:
        out["reasons"].append(f"conditioning_missing:{FILL_BYTE}")
        return out
    ecu = stated_ecu(stages, kit, side.ecu, stated_sample(kit, side, point, load))
    if ecu.bfs is not None:
        out["base_fuel_schedule"] = ecu.bfs.word
        out["bfs_interval"] = (ecu.bfs.lo, ecu.bfs.hi)
        out["fuel_comp"] = ecu.bfs.fuel_comp
        out["maf_reported_gps"] = ecu.bfs.maf_gps
    if ecu.x is not None:
        out["load_input_x"] = ecu.x
    if ecu.refused is not None:
        reason = _paired_reason(*ecu.refused)
        if reason is not None:
            out["reasons"].append(reason)
        return out
    assert ecu.phi is not None
    out["target_phi"] = ecu.phi.phi
    out["target_phi_word"] = ecu.phi.word
    return out


#: A closed-loop hold: the base's ``(G, k, pulse word, final pulse)``.
Hold = tuple[int, int, int, int]


def _final_counts(counts: int, cal: PulseChainCalibration) -> int | None:
    final = final_pulse([counts], cal)
    return None if final is None else int(final[0])


def _held_pulse_word(cal: PulseChainCalibration, word_base: int, final_base: int) -> int:
    """The pulse word whose final pulse meters what the base's did: the base's
    own word where this ROM's linearisation maps it to the same final pulse
    (no short-pulse edit), else the smallest word reaching it (the
    linearisation never shortens a pulse, so it is monotone)."""
    if _final_counts(word_base, cal) in (None, final_base):
        return word_base
    words = np.arange(0x10000, dtype=np.int64)
    final = final_pulse(words, cal)
    assert final is not None
    at = int(np.searchsorted(final, final_base, side="left"))
    return min(at, 0xFFFF)


def fuel_side(
    side: PairSide,
    ecu: dict[str, Any],
    pulses: StatedPulse | None,
    c: int,
    stft_pct: float,
    hold: Hold | None = None,
) -> dict[str, Any]:
    """The pulse and total trim for one ROM at sample ``c`` of ``pulses`` (a
    copy of ``ecu`` with them filled in), and what the plant reads
    (``plant_pulse_ms``, ``dead_ms``); the plant outputs are NaN until the
    plant runs.

    ``injector_pulse_ms`` is the pulse word (the DID 0x1206 word, Ts
    included). The plant meters the final pulse after the short-pulse
    linearisation (``plant_pulse_ms``, F01.4) through the hardware
    configuration's injector latency (``dead_ms``,
    :attr:`StatedPulse.hardware_dead`), never this ROM's dead-time words: an
    edited dead time moves the commanded pulse, not the injector (E09.9).

    Open loop (``hold`` None): the stated trims. Closed loop: ``hold`` is the
    base's ``(G, k, word, final)``; the trim settles where this ROM delivers
    the same fuel through the same injector, i.e. the same final pulse
    (:func:`_held_pulse_word`), and ``k`` absorbs any change in the metered
    part ``word - Ts`` (:func:`~src.analysis.paired_steady.closed_loop_k`).
    The paired run and the Monte Carlo fast path both call this."""
    out = dict(ecu)
    out["reasons"] = list(ecu["reasons"])
    cal = side.ecu.pulse
    if ecu["target_phi_word"] is None or cal is None or pulses is None:
        return out
    g = int(pulses.g[c])
    dead = int(pulses.dead[c])
    if hold is None:
        k: float = trim_k(stft_pct, side.ltft_pct)
        counts = int(pulses.counts[c])
    else:
        g_base, k_base, word_base, final_base = hold
        counts = _held_pulse_word(cal, word_base, final_base)
        shift = (counts - dead) - ((g_base * k_base) >> 16)
        k = closed_loop_k(g_base, k_base, g, metered_shift=shift)
    final = _final_counts(counts, cal)
    out["g_word"] = g
    out["k_word"] = k
    out["fuel_trim_total_pct"] = total_trim_pct(k)
    out["pulse_counts"] = counts
    out["final_counts"] = final
    pulse_ms = counts * PULSE_COUNT_MS
    plant_pulse_ms = (counts if final is None else final) * PULSE_COUNT_MS
    dead_ms = int(pulses.hardware_dead[c]) * PULSE_COUNT_MS
    out["injector_pulse_ms"] = pulse_ms
    out["plant_pulse_ms"] = plant_pulse_ms
    out["effective_ms"] = plant_pulse_ms - dead_ms
    out["dead_ms"] = dead_ms
    out["delivered_lambda"] = math.nan
    out["fuel_per_event_g"] = math.nan
    return out


def _point_pulse(
    kit: SimKit, side: PairSide, point: OperatingPoint, ecu: dict[str, Any], stft_pct: float
) -> StatedPulse | None:
    """One ROM's pulse stage at one point (the twin runner's
    :func:`~src.analysis.twin_runner.stated_pulse`); None where the side has
    no target phi word or no pulse chain. It reads no plant parameter."""
    if ecu["target_phi_word"] is None or side.ecu.pulse is None:
        return None
    return stated_pulse(
        side.ecu,
        [stated_sample(kit, side, point, point.conditioned[FILL_BYTE])],
        bfs=[ecu["base_fuel_schedule"]],
        phi_q14=[ecu["target_phi_word"]],
        stft_pct=stft_pct,
        ltft_pct=side.ltft_pct,
        hardware=kit.plant.pulse_chain,
    )


def _fuel_chain(
    kit: SimKit,
    side: PairSide,
    point: OperatingPoint,
    ecu: dict[str, Any],
    *,
    stft_pct: float,
    overrides: Mapping[str, float],
    hold: Hold | None = None,
) -> dict[str, Any]:
    """Pulse, total trim, lambda and fuel for one ROM at one point (a copy of
    ``ecu`` with them filled in): the twin runner's pulse stage on the point
    (:func:`_point_pulse`), :func:`fuel_side`, and its plant stage on the
    predicted pulse (:func:`_plant_side`)."""
    pulses = _point_pulse(kit, side, point, ecu, stft_pct)
    out = fuel_side(side, ecu, pulses, 0, stft_pct, hold)
    if pulses is None:
        return out
    return _plant_side(kit, out, _plant_inputs(point, out), plant_parameters(kit, overrides))


def _plant_inputs(point: OperatingPoint, out: dict[str, Any]) -> PlantInputs:
    """The plant stage's inputs for one ROM's predicted pulse (``out``, a
    :func:`fuel_side` result) at one point, in the replay's sample columns
    (:func:`~src.analysis.twin_runner.plant_stage_inputs`). They read no plant
    parameter."""
    return plant_stage_inputs(
        stated_plant_samples(
            pulse_ms=[out["plant_pulse_ms"]],
            ecu_dead_time_ms=[out["dead_ms"]],
            rpm=[point.rpm],
            maf_gps=[point.maf_gps],
            baro_kpa=[point.baro_kpa],
            iat_c=[point.iat_c],
            rail_kpa=[plant_rail_kpa(point)],
        ),
        map_kpa=None if point.map_kpa_source == "plant_model" else np.array([point.map_kpa]),
    )


def _plant_side(
    kit: SimKit, out: dict[str, Any], inputs: PlantInputs, params: ResolvedParameters
) -> dict[str, Any]:
    """The plant stage on ``inputs`` (:func:`_plant_inputs` of ``out``) at
    ``params`` (:func:`~src.analysis.twin_runner.plant_predict_inputs`),
    written into ``out`` (a fresh :func:`fuel_side` result)."""
    plant = plant_predict_inputs(inputs, params, kit.plant)
    out["delivered_lambda"] = float(plant.lambda_delivered[0])
    out["fuel_per_event_g"] = float(plant.fuel_g[0])
    if plant.manifold_refusal is not None and plant.manifold_refusal[0]:
        out["reasons"].append(f"plant:{plant.manifold_refusal[0]}")
    return out


def plant_rail_kpa(point: OperatingPoint) -> float:
    """The rail reading the plant gets: NaN where none was measured, so its
    rail working assumption (a drawn parameter) applies."""
    return math.nan if point.rail_kpa_source == "working_assumption" else float(point.rail_kpa)


@dataclass(frozen=True)
class _PairPoint:
    base: dict[str, Any]
    candidate: dict[str, Any]
    #: ``closed_loop`` (fixed point), ``closed_loop_setpoint_moved`` or None.
    loop: str | None


#: One side's fuel chain for :func:`pair_loop`: side 0 (base) or 1
#: (candidate), its ECU values, and the base's :data:`Hold` or None.
FuelFn = Callable[[int, dict[str, Any], "Hold | None"], dict[str, Any]]


def pair_loop(
    kit: SimKit, b_ecu: dict[str, Any], c_ecu: dict[str, Any], fuel: FuelFn
) -> _PairPoint:
    """Both ROMs' fuel sides at one point. A closed-loop point holds the base's
    metered open time on the candidate while the target phi word is the same
    on both sides; a moved word moves the setpoint, whose relation to phi is
    not decoded, so the candidate's fuel side is not computed. The paired run
    and the Monte Carlo fast path both decide the loop here."""
    b = fuel(0, b_ecu, None)
    closed = any(_plant_regime(e["target_phi"], kit) == "closed_loop" for e in (b_ecu, c_ecu))
    if not closed:
        return _PairPoint(b, fuel(1, c_ecu, None), None)
    if b_ecu["target_phi_word"] is None or b_ecu["target_phi_word"] != c_ecu["target_phi_word"]:
        return _PairPoint(b, c_ecu, SETPOINT_MOVED)
    hold: Hold | None = None
    if b.get("g_word") is not None:
        final = b["final_counts"]
        word = int(b["pulse_counts"])
        hold = (int(b["g_word"]), int(b["k_word"]), word, word if final is None else int(final))
    if hold is None:
        return _PairPoint(b, c_ecu, "closed_loop")
    return _PairPoint(b, fuel(1, c_ecu, hold), "closed_loop")


class _PointChain:
    """Both ROMs at one point, the ECU side computed once (R25.1).

    The ECU stages (:func:`ecu_chain`) and each side's pulse stage
    (:func:`_point_pulse`) read no plant parameter, so a sensitivity case
    reruns only the plant: :meth:`pair` is :func:`pair_loop` with a fuel
    closure on the parameters it is given. A side's pulse stage runs the
    first time :func:`pair_loop` asks for that side, as it always has."""

    def __init__(
        self,
        kit: SimKit,
        stages: tuple[Stage, ...],
        sides: tuple[PairSide, PairSide],
        point: OperatingPoint,
        stfts: tuple[float, float],
    ) -> None:
        self.kit = kit
        self.sides = sides
        self.point = point
        self.stfts = stfts
        self.b_ecu = ecu_chain(kit, stages, sides[0], point)
        self.c_ecu = ecu_chain(kit, stages, sides[1], point)
        self._pulses: dict[int, StatedPulse | None] = {}
        #: Plant inputs per (side, hold): a side's pulse is the same in every case.
        self._inputs: dict[tuple[int, Hold | None], PlantInputs] = {}

    def _pulse(self, s: int, ecu: dict[str, Any]) -> StatedPulse | None:
        if s not in self._pulses:
            self._pulses[s] = _point_pulse(self.kit, self.sides[s], self.point, ecu, self.stfts[s])
        return self._pulses[s]

    def pair(self, params: Callable[[], ResolvedParameters]) -> _PairPoint:
        """:func:`pair_loop` with the plant on ``params()`` (resolved only
        when a side's plant runs)."""

        def fuel(s: int, ecu: dict[str, Any], hold: Hold | None) -> dict[str, Any]:
            pulses = self._pulse(s, ecu)
            out = fuel_side(self.sides[s], ecu, pulses, 0, self.stfts[s], hold)
            if pulses is None:
                return out
            key = (s, hold)
            if key not in self._inputs:
                self._inputs[key] = _plant_inputs(self.point, out)
            return _plant_side(self.kit, out, self._inputs[key], params())

        return pair_loop(self.kit, self.b_ecu, self.c_ecu, fuel)


Status = Literal["supported", "unsupported"]


@dataclass
class PairedResult:
    """Baseline/candidate traces, deltas and what they rest on. Always synthetic."""

    label: Literal["simulation"]
    synthetic: Literal[True]
    scenario_sha256: str
    base_image_sha256: str
    candidate_image_sha256: str
    outcome: str
    rom_report: dict[str, Any]
    learned_state: dict[str, Any]
    points: list[dict[str, Any]]
    coverage: dict[str, float]
    affected_cells: list[dict[str, Any]]
    unresolved: list[str]
    plant: dict[str, Any]
    #: Outputs the application model traces but this slice does not compute:
    #: their ROM-effect status only (``unchanged`` is a supported zero delta).
    traced_outputs: dict[str, dict[str, Any]]
    provenance: dict[str, Any]
    #: Stated conditions the supported values rest on.
    assumptions: list[str] = field(default_factory=list)
    #: The edits the run gives no number for (:func:`unsimulated_edits`).
    not_simulated: list[str] = field(default_factory=list)

    @property
    def session(self) -> str:
        return f"{SYNTHETIC_SESSION_PREFIX}{self.scenario_sha256[:12]}"

    def traces(self) -> pd.DataFrame:
        """Long frame of every computed value, under a ``_sim-*`` session name
        that no identification, evaluation or memory path accepts."""
        rows = []
        for p in self.points:
            for name in OUTPUTS:
                o = p["outputs"][name]
                rows.append(
                    {
                        "session": self.session,
                        "point": p["index"],
                        "output": name,
                        "base": o["base"],
                        "candidate": o["candidate"],
                        "delta": o["delta"],
                        "status": o["status"],
                    }
                )
        frame = pd.DataFrame(rows)
        frame.attrs["synthetic"] = True
        frame.attrs["scenario_sha256"] = self.scenario_sha256
        return frame

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _plant_regime(phi: float | None, kit: SimKit) -> str | None:
    """The plant's regime name for a commanded phi (as E07.3 labels reads)."""
    if phi is None:
        return None
    band = kit.delay.closed_loop_band
    if abs(phi - 1.0) <= band:
        return "closed_loop"
    return "enrichment" if phi > 1.0 + band else "lean_target"


#: Outputs computed by the plant: gated on the regimes it qualified in.
PLANT_OUTPUTS: frozenset[str] = frozenset({"delivered_lambda", "fuel_per_event_g"})


def plant_curve_statements(
    kit: SimKit, base: PairSide, points: Sequence[OperatingPoint]
) -> list[str]:
    """What a run states where the plant's scale was fitted through another MAF
    curve than the base ROM's, per meaning its points' airflow has."""
    fitted = kit.contract.plant_fit(kit.plant.plant_version).maf_curve_sha256
    if base.ecu.air is None or maf_curve_sha256(base.ecu.air.maf_curve) == fitted:
        return []
    said: dict[MafSource, str] = {
        "plant_model": PLANT_CURVE_CONVERTED_STATEMENT,
        "base_report": PLANT_CURVE_STATEMENT,
    }
    has = {p.maf_gps_source for p in points}
    return [text.format(plant=kit.plant.plant_version) for s, text in said.items() if s in has]


def _regime(point: OperatingPoint, kit: SimKit) -> str | None:
    """A regime no part of the slice models (cold: wall wetting and the cold
    enrichment states). Closed loop is modelled at the trim's fixed point."""
    if point.coolant_c < kit.plant.steady.min_coolant_c:
        return "regime_unsupported:cold"
    return None


def _steady_assumptions(coverage: SteadyCoverage) -> list[str]:
    return [
        "steady BFS: the airflow and fill filters have settled and the transient term is 0 "
        f"(absorbing {sorted(coverage.absorbed)}); the engine runs past the start branch, "
        "with no MAF fault and the normal (adding) fill-filter form",
        "the prescribed airflow is a MAF report (PID 0x10 word), not the true air: a MAF transfer "
        "error stays lumped in the plant's identified scale, as in identification",
    ]


#: A gate reason and the application-model node it names (None: no node, so
#: it reaches every output).
GateReason = tuple[str, str | None]


def computed_node(model: ApplicationModel, output_id: str, *, written: bool = False) -> str | None:
    """The application-model node this slice computes for a model output:
    the node its twin predicts, else the node that writes it (``written``:
    always the writer, the word the output is). None when the model does not
    declare the output."""
    found = next((o for o in model.outputs if o.id == output_id), None)
    if found is None:
        return None
    if found.twin is None or written:
        return found.written_by
    return found.twin.predicts


def twin_gate(
    report: EffectReport,
    coverage: SteadyCoverage,
    assumptions: list[str],
    model: ApplicationModel,
) -> list[GateReason]:
    """Gate reasons from the two application-model outputs this slice
    computes, each with the node it names; a covered dependency becomes a
    stated assumption instead."""
    gate: list[GateReason] = []
    bfs_node = computed_node(model, _BFS_OUTPUT, written=True)
    twin_node = computed_node(model, _TWIN_OUTPUT, written=True)
    verdicts = ecu_output_gate(report, coverage)
    bfs = next((o for o in report.outputs if o.output == _BFS_OUTPUT), None)
    if bfs is None:
        gate.append((f"rom:{_BFS_OUTPUT}_not_traced", bfs_node))
    elif bfs.timing_only:
        assumptions.append(TIMING_ONLY_STATEMENT.format(output=_BFS_OUTPUT))
    elif bfs.status != "unchanged":
        rest, _ = verdicts[_BFS_OUTPUT]
        if rest:
            gate.extend((f"rom:{r}", bfs_node) for r in rest)
            gate.append((f"rom:{_BFS_OUTPUT}_{bfs.status}", bfs_node))
        else:
            assumptions.append(
                f"steady: the change reaches BFS through {list(bfs.path)}; computed at the "
                f"fixed point, rom_effects reasons {list(bfs.reasons)} absorbed"
            )
    twin = next((o for o in report.outputs if o.output == _TWIN_OUTPUT), None)
    if twin is None:
        gate.append((f"rom:{_TWIN_OUTPUT}_not_traced", twin_node))
    elif twin.timing_only:
        assumptions.append(TIMING_ONLY_STATEMENT.format(output=_TWIN_OUTPUT))
    elif twin.status != "unchanged":
        held, evaluable = verdicts[_TWIN_OUTPUT]
        if not evaluable:
            gate.extend((f"rom:{r}", twin_node) for r in held)
            gate.append((f"rom:{_TWIN_OUTPUT}_{twin.status}", twin_node))
        else:
            # The twin computes the gated Target AFR lookup; the final word adds a
            # slew and a cap (not modelled). At a steady point neither binds (the
            # contract's steady_state init for target_phi_word): stated, not hidden.
            assumptions.append(
                "steady: the final command equals the gated lookup (slew and cap not binding); "
                f"rom_effects reasons {list(twin.reasons)}"
            )
    return gate


# -- which outputs a reason reaches (E08.10) ---------------------------------------------------

#: Per-point reasons that name a computed node, by prefix: the model output
#: whose computed node (:func:`computed_node`) the reason is about. A
#: ``target_lookup:*`` reason is the Target AFR lookup's (the twin's gated
#: lookup), which steady BFS is computed before; ``steady_bfs:*`` is BFS's.
#: Any other reason names no node and reaches every output.
_REASON_OUTPUT_BY_PREFIX: dict[str, str] = {
    "target_lookup": _TWIN_OUTPUT,
    "steady_bfs": _BFS_OUTPUT,
    REV_LIMITER_CUTS.split(":", 1)[0]: _TWIN_OUTPUT,
}


def _output_sinks(model: ApplicationModel) -> dict[str, frozenset[str] | None]:
    """The application-model nodes each computed output is: BFS the BFS
    word's writer, target phi the final command word's (the twin computes the
    gated lookup upstream of it; the corrections between are what its gate
    reasons name), and every fuel-side output both and the end of the pulse
    chain, which takes them (``predict_pulse(bfs=, phi_q14=)``). None where
    the model lacks one: every reason then reaches that output."""
    bfs = computed_node(model, _BFS_OUTPUT, written=True)
    phi = computed_node(model, _TWIN_OUTPUT, written=True)
    pulse = PULSE_CHAIN_NODE if any(n.id == PULSE_CHAIN_NODE for n in model.nodes) else None
    own: dict[str, str | None] = {"base_fuel_schedule": bfs, "target_phi": phi}
    out: dict[str, frozenset[str] | None] = {}
    for name in OUTPUTS:
        nodes = (own[name],) if name in own else (bfs, phi, pulse)
        out[name] = None if any(n is None for n in nodes) else frozenset(n for n in nodes if n)
    return out


@dataclass(frozen=True)
class ReasonScope:
    """Which outputs each reason reaches: those downstream of the node it
    names, through the application model's ``depends_on``
    (:func:`~src.analysis.rom_effects._ancestors`). A reason tied to no node
    reaches every output, conservatively. ``run_paired`` and the Monte Carlo
    fast path both filter every output's reasons, and decide whether a gate
    withholds the candidate, through this one object."""

    #: Per output, every node it rests on (its sinks and their ancestors);
    #: None: the output rests on everything.
    rests_on: Mapping[str, frozenset[str] | None]
    #: Run-level gate reasons and the nodes each is tied to (None: no node).
    gate: Mapping[str, frozenset[str | None]]
    #: Per-point reason prefixes and the node each names (None: no node).
    prefixes: Mapping[str, str | None]
    #: Every application-model node id.
    model_nodes: frozenset[str]

    @classmethod
    def of(cls, kit: SimKit, gate: Iterable[GateReason]) -> ReasonScope:
        return cls.for_model(kit.model, gate)

    @classmethod
    def for_model(cls, model: ApplicationModel, gate: Iterable[GateReason]) -> ReasonScope:
        """The scope for a model alone (``rom_levers`` has no kit)."""
        rests_on: dict[str, frozenset[str] | None] = {}
        for name, sinks in _output_sinks(model).items():
            rests_on[name] = (
                None if sinks is None else frozenset(n for s in sinks for n in _ancestors(model, s))
            )
        nodes: dict[str, set[str | None]] = {}
        for reason, node in gate:
            nodes.setdefault(reason, set()).add(node)
        return cls(
            rests_on=rests_on,
            gate={r: frozenset(n) for r, n in nodes.items()},
            prefixes={
                prefix: computed_node(model, output)
                for prefix, output in _REASON_OUTPUT_BY_PREFIX.items()
            },
            model_nodes=frozenset(n.id for n in model.nodes),
        )

    def _nodes(self, reason: str) -> frozenset[str | None]:
        if reason in self.gate:
            # A gate reason that names a model node itself (rom_effects'
            # ``unmodelled:<node>``, ``observed_not_predicted:<node>``) is that
            # node's; otherwise it is the node of the output that raised it.
            named = reason.rsplit(":", 1)[-1]
            if named in self.model_nodes:
                return frozenset({named})
            return self.gate[reason]
        prefix = reason.split(":", 1)[0]
        if ":" in reason and prefix in self.prefixes:
            return frozenset({self.prefixes[prefix]})
        return frozenset({None})

    def reaches(self, reason: str, output: str) -> bool:
        rests_on = self.rests_on[output]
        if rests_on is None:
            return True
        return any(n is None or n in rests_on for n in self._nodes(reason))

    def keep(self, output: str, reasons: Iterable[str]) -> list[str]:
        """``reasons`` that reach ``output``, in order."""
        return [r for r in reasons if self.reaches(r, output)]


# -- edits the simulator does not carry (W12.F4) ------------------------------------------------

#: Each edit the run gives no number for is named with this prefix, first
#: among a result's caveats (:func:`unsimulated_edits`).
NOT_SIMULATED_PREFIX = "not simulated: "
#: The outputs in words, for a sentence.
OUTPUT_WORDS: dict[str, str] = {
    "base_fuel_schedule": "base fuel schedule",
    "target_phi": "target phi",
    "injector_pulse_ms": "injector pulse",
    "fuel_trim_total_pct": "total fuel trim",
    "delivered_lambda": "delivered lambda",
    "fuel_per_event_g": "fuel per event",
}
#: The model output that no paired run computes but an edit can move.
_TIMING_OUTPUT = "ignition_timing"


def unsimulated_edits(
    kit: SimKit, report: EffectReport, gated: Sequence[GateReason], scope: ReasonScope
) -> list[str]:
    """One sentence per edited table the simulator cannot follow, naming every
    output that may move and gets no number because of it. Two kinds: bytes no
    model node reads (the cam target), which could move anything, and a table
    read by a node the run does not compute and the steady fixed point does not
    absorb (a fill time constant), which could move what is downstream of that node.
    Read from the run's own gate, so an edit is named exactly when it withholds
    a number."""
    gate = {r for r, _ in gated}
    timing = next((o for o in report.outputs if o.output == _TIMING_OUTPUT), None)
    names = {t.id: f"{t.name} ({t.id})" for t in kit.rom_map.tables}
    said: dict[str, None] = {}
    for r in report.ranges:
        if r.byte_class in ("unknown", "mapped_unmodelled"):
            reasons = {"rom:unknown_bytes_changed": "no part of the simulator reads it"}
        else:
            reasons = {
                reason: f"the simulator does not compute {node}, which reads it"
                for node in r.nodes
                if (reason := f"rom:unmodelled:{node}") in gate
            }
        what = sorted({w.split(" (slot ", 1)[0] for w in r.what})
        edited = [names.get(w, w) for w in what] or [f"unmapped bytes 0x{r.start:X}-0x{r.end:X}"]
        for reason, why in reasons.items():
            moved = [OUTPUT_WORDS[name] for name in OUTPUTS if scope.reaches(reason, name)]
            node = reason.removeprefix("rom:unmodelled:")
            if timing is not None and (r.byte_class != "consumed" or node in timing.path):
                moved.append("ignition timing")
            for table in edited:
                said[
                    f"{NOT_SIMULATED_PREFIX}{table}: {why}. This edit may move each of these, "
                    f"and the run gives no number for them: {', '.join(moved)}. That is not "
                    "'no change'. To see what other edits do, simulate them without this one."
                ] = None
    return list(said)


# -- the plant working assumptions a result rests on (E08.10) --------------------------------

#: Every result names each plant working assumption it rests on with this
#: prefix, one string per parameter (:func:`format_plant_assumption`).
PLANT_ASSUMPTION_PREFIX = "plant working assumption: "
#: The registry parameters whose working value the plant reads only at some
#: points: the rail where no rail reading was given, VE where the plant's own
#: manifold model sets MAP (a stated or measured MAP does not read it).
_RAIL_PARAMETER = "rail_pressure"
_VE_PARAMETER = VE_PARAMETER


@dataclass(frozen=True)
class PlantAssumption:
    """One registry working assumption a run resolved and rests on."""

    parameter: str
    units: str
    value: float
    bracket: tuple[float, float]
    #: The declaration it comes from (``<profile>/<file>``, plant version).
    source: str
    effect: str
    #: True: the run varies it inside its bracket; False: held at ``value``.
    drawn: bool
    #: What the number is, where the plant uses it other than as itself.
    role: str = ""


def format_plant_assumption(a: PlantAssumption) -> str:
    """The one string form of a plant working assumption (``assumptions`` is
    a list of strings end to end: the CLI, the report and the GUI)."""
    lo, hi = a.bracket
    how = "drawn inside its bracket in this run" if a.drawn else "held at that value"
    role = f", {a.role}" if a.role else ""
    return (
        f"{PLANT_ASSUMPTION_PREFIX}{a.parameter} ({a.units}) = {a.value!r}{role}, bracket "
        f"[{lo!r}, {hi!r}], {how} ({a.source}; unresolved effect {a.effect})"
    )


def plant_assumptions(
    kit: SimKit, points: Sequence[OperatingPoint], *, drawn: Collection[str]
) -> list[PlantAssumption]:
    """Every working assumption :func:`~src.analysis.fuel_plant.resolve_parameters`
    resolves for ``kit``'s plant and some point reads, from the registry
    itself (never a hand list): a parameter not ``known`` whose resolved number
    is its registry ``working_assumption.value`` (B06's restated delay among
    them: the registry restates it, and resolution checks it equal). The rail
    counts only when a point has no rail reading; the manifold model's
    parameters (:data:`~src.analysis.fuel_plant.MANIFOLD_READS`: VE, and
    fuel-mv-3's residual-gas form) only when a point's MAP is the plant's own
    model, since a stated MAP reads none of them. ``drawn`` names the
    parameters the run varies."""
    resolved = resolve_parameters(kit.plant, kit.delay)
    source = f"{kit.plant_file} registry, plant {kit.plant.plant_version}"
    reads_rail = any(pt.rail_kpa_source == "working_assumption" for pt in points)
    reads_model = any(pt.map_kpa_source == "plant_model" for pt in points)
    out: list[PlantAssumption] = []
    for pid, value in resolved.values.items():
        p = kit.plant.registry.get(pid)
        wa = p.working_assumption
        if wa is None or p.status == "known" or value != float(wa.value):
            continue
        if pid == _RAIL_PARAMETER and not reads_rail:
            continue
        if pid in MANIFOLD_READS and not reads_model:
            continue
        where = source
        if pid == DELAY_PARAMETER:
            where = f"{source}, restating {kit.plant.delay.file}"
        role = ""
        if pid == _VE_PARAMETER and resolved.ve_curve is not None:
            assert resolved.ve_fitted_at is not None
            floors = _floor_band_names(resolved.ve_curve, resolved.ve_fitted_at)
            role = (
                f"the floor under the frozen baseline's VE(rpm) fit: the VE of rpm bands "
                f"{floors}, each at least its own envelope (the fitted bands are held at the fit)"
            )
        out.append(
            PlantAssumption(
                parameter=pid,
                units=p.units,
                value=float(value),
                bracket=(float(wa.bracket[0]), float(wa.bracket[1])),
                source=where,
                effect=wa.effect,
                drawn=pid in drawn,
                role=role,
            )
        )
    return out


def _floor_band_names(curve: VeCurve, fitted_at: float) -> str:
    e = curve.rpm_edges
    return ", ".join(
        f"[{e[k]:g}, {e[k + 1]:g}{']' if k == len(e) - 2 else ')'}"
        for k, is_floor in enumerate(curve.floor_bands(fitted_at))
        if is_floor
    )


def held_ve_fit(kit: SimKit, points: Sequence[OperatingPoint]) -> str | None:
    """The frozen VE(rpm) fit a result rests on, as one string (E08.11), or
    ``None`` on a plant with one working VE or where no point's MAP is the
    plant's own model. The fit is a ``log_fit`` (the contract's
    ``parameter_fits``), not a bracket: it is held in every run, never drawn,
    and named with its bands, the VE each band runs at, and its baseline."""
    resolved = resolve_parameters(kit.plant, kit.delay)
    curve, baseline = resolved.ve_curve, kit.plant.baseline
    if curve is None or baseline is None:
        return None
    if not any(pt.map_kpa_source == "plant_model" for pt in points):
        return None
    assert resolved.ve_fitted_at is not None
    floor = resolved.values[_VE_PARAMETER]
    lo_b, hi_b = curve.baro_kpa
    lo_t, hi_t = curve.iat_c
    return (
        f"{PLANT_ASSUMPTION_PREFIX}volumetric_efficiency(rpm) is the frozen fit of baseline "
        f"{baseline.id} (sha256 {resolved.baseline_sha256[:12]}), held at the fit in this run, "
        f"never drawn: {curve.describe(floor, fitted_at=resolved.ve_fitted_at)}; a floor band "
        f"runs at {_VE_PARAMETER} (named above); part-load VE equals full-breathing VE at the "
        f"same rpm by assumption; outside rpm {curve.rpm_edges[0]:g}-{curve.rpm_edges[-1]:g}, "
        f"baro {lo_b:g}-{hi_b:g} kPa or IAT {lo_t:g}-{hi_t:g} C a MAP is "
        f"{MAP_OUTSIDE_VE_FIT} ({kit.plant_file}, plant {kit.plant.plant_version})"
    )


def plant_assumption_lines(
    kit: SimKit, points: Sequence[OperatingPoint], *, drawn: Collection[str]
) -> list[str]:
    """Every plant assumption a result over ``points`` names, as strings: each
    working assumption (:func:`plant_assumptions`), then a VE(rpm) plant's
    held fit (:func:`held_ve_fit`). The one list ``run_paired`` and the Monte
    Carlo both state."""
    lines = [format_plant_assumption(a) for a in plant_assumptions(kit, points, drawn=drawn)]
    fit = held_ve_fit(kit, points)
    if fit is not None:
        lines.append(fit)
    return lines


def compare_scenario_roms(
    kit: SimKit, scenario: PairedScenario, base_image: bytes, candidate_image: bytes
) -> EffectReport:
    """``compare_roms`` on the scenario's two images, slots and mode: the one
    ROM comparison the paired run and the Monte Carlo fast path gate on."""
    return compare_roms(
        base_image,
        candidate_image,
        kit.rom_map,
        kit.model,
        kit.model_sha256,
        base_slot=scenario.base.slot,
        candidate_slot=scenario.candidate.slot,
        slot_source=scenario.base.slot_source,
        contract=kit.contract,
        mode=scenario.mode,
    )


def _conditioned_nodes(kit: SimKit, scenario: PairedScenario) -> Iterable[tuple[str, str]]:
    """Every stated conditioning quantity of every point with its manifest
    node, refusing one this slice computes or the mode does not let a
    scenario state (``conditioning_not_allowed``)."""
    for point in scenario.points:
        for quantity in point.conditioned:
            if quantity in COMPUTED_HERE:
                raise SimulationRefusalError(
                    "conditioning_not_allowed",
                    f"{quantity} is computed here, per ROM, at its steady fixed point; a stated "
                    "value cannot stand in for it",
                )
            node = conditionable_node(kit.contract, scenario.mode, quantity)
            if node is None:
                raise SimulationRefusalError(
                    "conditioning_not_allowed",
                    f"{quantity} is not a computed ECU quantity on the manifest; supply it as "
                    "a boundary if the mode takes it, or not at all",
                )
            yield quantity, node


def rom_gate(
    kit: SimKit,
    report: EffectReport,
    mode: str,
    conditioned: Iterable[tuple[str, str | None]],
) -> tuple[list[GateReason], SteadyCoverage, list[str]]:
    """The run-level gate, each reason with the node it names: what the change
    reaches that a point is conditioned on (``conditioned``: quantity and
    node, read after the coverage is known), the twin's ROM gates
    (:func:`twin_gate`) and unknown changed bytes. Returns the gate, the
    steady coverage and the assumptions the twin gate states. The paired run
    and the Monte Carlo fast path both gate here."""
    reached = set(report.changed_nodes) | {n for o in report.outputs for n in o.path}
    unknown_changed = any(r.byte_class in ("unknown", "mapped_unmodelled") for r in report.ranges)
    coverage = steady_coverage(kit.contract, mode, report.changed_nodes)
    gated: list[GateReason] = [
        (f"conditioned_on_changed_path:{quantity}", node)
        for quantity, node in conditioned
        if node in reached
    ]
    assumptions: list[str] = []
    injector = sorted({w for r in report.ranges for w in r.what if w in INJECTOR_LEVER_TABLES})
    if injector:
        assumptions.append(INJECTOR_EDIT_STATEMENT.format(tables=", ".join(injector)))
    if any(MAF_CURVE_TABLE in r.what for r in report.ranges):
        assumptions.append(MAF_CURVE_EDIT_STATEMENT)
    gated.extend(twin_gate(report, coverage, assumptions, kit.model))
    if unknown_changed:
        gated.append(("rom:unknown_bytes_changed", None))
    return gated, coverage, assumptions


def output_reasons(
    kit: SimKit,
    scope: ReasonScope,
    gate: Sequence[str],
    qualification: Qualification,
    point: OperatingPoint,
    pair: _PairPoint,
) -> dict[str, list[str]]:
    """Every output's reasons at one point, sorted: the gate and both sides'
    reasons that reach it, then the regime, loop, plant qualification, short
    pulse, voltage and not-computed reasons. The paired run and the Monte
    Carlo fast path both read a point's support here."""
    b, c = pair.base, pair.candidate
    regime = _regime(point, kit)
    plant_regimes = {
        r for r in (_plant_regime(b["target_phi"], kit), _plant_regime(c["target_phi"], kit)) if r
    }
    # A qualified plant answers only in the regimes it passed in: a
    # closed-loop-only pass says nothing about WOT deltas.
    unqualified_regimes = (
        sorted(plant_regimes - set(qualification.regimes)) if qualification.qualified else []
    )
    out: dict[str, list[str]] = {}
    for name in OUTPUTS:
        reasons = scope.keep(name, [*gate, *b["reasons"], *c["reasons"]])
        if name not in _ECU_OUTPUTS:
            if regime is not None:
                reasons.append(regime)
            if pair.loop == SETPOINT_MOVED:
                reasons.append(SETPOINT_MOVED)
            elif pair.loop == "closed_loop" and closed_loop_trim_pending(kit.model):
                reasons.append(TRIM_AUTHORITY_UNDECODED)
            if name in PLANT_OUTPUTS:
                reasons.extend(f"regime_not_qualified:{r}" for r in unqualified_regimes)
                reasons.extend(r for s in (b, c) for r in s["plant_reasons"])
                if any(s.get("k_word") is not None and s["k_word"] <= 0 for s in (b, c)):
                    reasons.append(FUEL_MULTIPLIER_ZERO)
            floor = kit.plant.steady.min_effective_pulse_ms
            for s in (b, c):
                if s.get("effective_ms") is not None and s["effective_ms"] < floor:
                    decoded = s.get("final_counts") is not None
                    reasons.append(
                        SHORT_PULSE_BELOW_PLANT_FLOOR if decoded else SHORT_PULSE_UNDECODED
                    )
        if name == "injector_pulse_ms" and point.battery_v_source == "unmeasured":
            # The dead time reads the voltage; the metered part does not,
            # so lambda, fuel and their deltas stand without it.
            reasons.append(BATTERY_UNMEASURED)
            if name in PLANT_OUTPUTS and any(
                s.get("effective_ms") is not None and s["effective_ms"] <= 0 for s in (b, c)
            ):
                # No metered open time: lambda is not a number, floor or no floor.
                reasons.append("not_computed")
        if b[name] is None or c[name] is None:
            reasons.append("not_computed")
        out[name] = sorted(set(reasons))
    return out


def refusing_as_simulation[F: Callable[..., Any]](fn: F) -> F:
    """Only the simulator's refusal type leaves a paired entry point: a twin
    runner refusal on the paired path (``stage_order``'s ``node_undeclared``,
    ``stage_role_changed``, ``kernel_mismatch``, a stated stage's own) is
    re-raised as :class:`SimulationRefusalError` with its reason and message,
    which every caller (the workbench's ``REFUSALS``) returns as data."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except TwinRunnerRefusalError as exc:
            raise SimulationRefusalError(exc.reason, exc.message) from exc

    return cast(F, wrapper)


@refusing_as_simulation
def run_paired(
    kit: SimKit,
    scenario: PairedScenario,
    base_image: bytes,
    candidate_image: bytes,
    *,
    plant_overrides: Mapping[str, float] | None = None,
) -> PairedResult:
    """Run both ROMs over the scenario's points; refuse what the contract or the
    slice cannot evaluate, and name what each output rests on.

    ``plant_overrides`` runs both ROMs on one plant parameter vector other
    than the frozen working values (:func:`plant_parameters`: a Monte Carlo
    draw, E08.3). Both sides always share it."""
    overrides = dict(plant_overrides or {})
    if overrides:
        plant_parameters(kit, overrides)
    resets = check_run_inputs(kit, scenario, base_image, candidate_image)
    report = compare_scenario_roms(kit, scenario, base_image, candidate_image)
    qualification = plant_qualification(kit.plant)
    learned = learned_state(scenario, resets)
    cand_ltft = learned["candidate"]["ltft_pct"]
    stft = learned["candidate"]["stft_pct"]
    scenario_sha = scenario.scenario_hash(kit.contract, kit.contract_sha256)
    if overrides:
        # A run on drawn parameters is a different run: its own hash and session.
        # compact=False: as scenario_hash above; stored with every drawn-parameter run
        scenario_sha = sha256_json(
            {"scenario": scenario_sha, "plant_overrides": dict(sorted(overrides.items()))},
            compact=False,
        )
    provenance = {
        "tool": "paired_scenarios",
        "tool_version": TOOL_VERSION,
        "contract_sha256": kit.contract_sha256,
        "application_model_sha256": kit.model_sha256,
        "plant_version": kit.plant.plant_version,
        "baseline_sha256": qualification.baseline_sha256,
        "rom_effects": report.provenance,
    }
    if overrides:
        provenance["plant_overrides"] = dict(sorted(overrides.items()))
    base_report = {
        "outcome": report.outcome,
        "reason": report.reason,
        "changed_nodes": list(report.changed_nodes),
        "outputs": {
            o.output: {"status": o.status, "reasons": list(o.reasons)} for o in report.outputs
        },
    }
    if report.outcome == "unevaluable" and report.reason is not None:
        return PairedResult(
            label="simulation",
            synthetic=True,
            scenario_sha256=scenario_sha,
            base_image_sha256=scenario.base.image_sha256,
            candidate_image_sha256=scenario.candidate.image_sha256,
            outcome="unevaluable",
            rom_report=base_report,
            learned_state=learned,
            points=[],
            coverage={name: 0.0 for name in OUTPUTS},
            affected_cells=[],
            unresolved=[f"rom:{report.reason}"],
            plant=asdict(qualification),
            traced_outputs={},
            provenance=provenance,
        )
    gated, coverage, twin_assumptions = rom_gate(
        kit, report, scenario.mode, _conditioned_nodes(kit, scenario)
    )
    assumptions: list[str] = [
        "LTFT acts in open loop: the decoded pulse formula adds STFT and LTFT into k_b with "
        "no open-loop gate (docs/ecu-firmware-analysis.md:629)",
        "STFT is neutral (the stated value) in open loop: assumed, not decoded",
        *_steady_assumptions(coverage),
        *twin_assumptions,
    ]
    gate = sorted({r for r, _ in gated})
    # Each reason reaches only the outputs downstream of the node it names
    # (E08.10): a Target AFR lookup gate does not withhold steady BFS.
    scope = ReasonScope.of(kit, gated)
    withheld = {name: bool(scope.keep(name, gate)) for name in OUTPUTS}

    stages = stage_order(kit.model)
    sides = pair_sides(kit, scenario, base_image, candidate_image, learned, scenario.points)
    base_side, cand_side = sides
    stfts = (scenario.learned.stft_pct, stft)
    s_val = s_lo = s_hi = math.nan
    baseline = kit.plant.baseline
    if baseline is not None:
        s_val = overrides.get(LUMPED_SCALE, baseline.values[LUMPED_SCALE])
        s_lo, s_hi = baseline.intervals[LUMPED_SCALE]
    cases = {
        name: case
        for name, case in sensitivity_cases(kit.plant, kit.delay).items()
        if "lambda_observation_delay" not in case
    }

    @functools.cache
    def params(case: str | None) -> ResolvedParameters:
        # One parameter vector per sensitivity case (None: the run's own),
        # resolved the first time a plant runs on it.
        return plant_parameters(kit, overrides if case is None else {**overrides, **cases[case]})

    points_out: list[dict[str, Any]] = []
    supported_counts = dict.fromkeys(OUTPUTS, 0)
    loops: set[str] = set()
    for index, point in enumerate(scenario.points):
        chain = _PointChain(kit, stages, sides, point, stfts)
        pair = chain.pair(functools.partial(params, None))
        b, c = pair.base, pair.candidate
        if pair.loop is not None:
            loops.add(pair.loop)
        point_reasons = output_reasons(kit, scope, gate, qualification, point, pair)
        outputs: dict[str, dict[str, Any]] = {}
        for name in OUTPUTS:
            reasons = point_reasons[name]
            status: Status = "unsupported" if withholds(reasons) else "supported"
            if status == "supported":
                supported_counts[name] += 1
            # The change reaches what this point is conditioned on (or an unknown
            # byte): the candidate's value at the shared condition is not what
            # it would compute, so neither it nor a delta is given.
            candidate = None if withheld[name] else c[name]
            delta = (
                None if b[name] is None or candidate is None else float(candidate) - float(b[name])
            )
            outputs[name] = {
                "base": b[name],
                "candidate": candidate,
                "delta": delta,
                "status": status,
                "reasons": reasons,
            }
        bfs = outputs["base_fuel_schedule"]
        bfs["interval"] = {"base": b.get("bfs_interval"), "candidate": c.get("bfs_interval")}
        lam = outputs["delivered_lambda"]
        if lam["delta"] is not None and baseline is not None:
            # The lumped scale's interval moves lambda as 1/s on both sides.
            lam["parameter_band"] = (lam["base"] * s_val / s_hi, lam["base"] * s_val / s_lo)
            spread = []
            for case in cases:
                cp = chain.pair(functools.partial(params, case))
                cb, cc = cp.base["delivered_lambda"], cp.candidate["delivered_lambda"]
                if cb is not None and cc is not None:
                    spread.append(cc / cb - 1.0)
            ratio = lam["candidate"] / lam["base"] - 1.0
            lam["relative_delta"] = ratio
            lam["relative_delta_range_over_assumptions"] = (
                (min([ratio, *spread]), max([ratio, *spread])) if spread else (ratio, ratio)
            )
        record: dict[str, Any] = {
            "index": index,
            # The plant burns the point's airflow under both ROMs; each ROM
            # reports its own curve's number for it, and fuels to that.
            "airflow_gps": {
                "plant_burns": point.maf_gps,
                "base_reports": b.get("maf_reported_gps"),
                "candidate_reports": c.get("maf_reported_gps"),
            },
            "load_input_x": {"base": b.get("load_input_x"), "candidate": c.get("load_input_x")},
            "loop": pair.loop or "open_loop",
            "outputs": outputs,
        }
        if (
            pair.loop == "closed_loop"
            and c.get("fuel_trim_total_pct") is not None
            and not withheld["fuel_trim_total_pct"]
        ):
            # The fixed point fixes the total; with the LTFT the candidate
            # starts from (reset by a flash), the STFT carries the rest until
            # the long-term trim relearns (not modelled).
            record["candidate_stft_at_its_ltft_pct"] = c["fuel_trim_total_pct"] - cand_ltft
        points_out.append(record)
    if "closed_loop" in loops:
        assumptions.append(
            "closed loop: the stated trims are the base ROM's settled trims at the point; the "
            "candidate's trim settles where it meters the base's open time (same setpoint, air, "
            "rail and manifold), so delivered lambda and fuel are unchanged and the total trim "
            "carries the change; trim authority, the STFT/LTFT split and settling are not "
            "modelled"
        )
    cap_moved = cap_statement(base_side.cap, cand_side.cap)
    if cap_moved is not None:
        assumptions.append(cap_moved)
    assumptions.extend(plant_curve_statements(kit, base_side, scenario.points))
    assumptions.extend(plant_assumption_lines(kit, scenario.points, drawn=overrides))
    n = max(len(scenario.points), 1)
    unresolved = set(gate)
    for p in points_out:
        for o in p["outputs"].values():
            unresolved.update(o["reasons"])
    unresolved.update(plant_unresolved(kit, scenario.points, qualification))
    traced = {
        o.output: {"status": o.status, "reasons": list(o.reasons)}
        for o in report.outputs
        if o.output not in _COMPUTED_TWIN_OUTPUTS
    }
    return PairedResult(
        label="simulation",
        synthetic=True,
        scenario_sha256=scenario_sha,
        base_image_sha256=scenario.base.image_sha256,
        candidate_image_sha256=scenario.candidate.image_sha256,
        outcome=report.outcome,
        rom_report=base_report,
        learned_state=learned,
        points=points_out,
        coverage={name: supported_counts[name] / n for name in OUTPUTS},
        affected_cells=affected_cells(base_image, candidate_image, kit.rom_map),
        unresolved=sorted(unresolved),
        plant=asdict(qualification),
        traced_outputs=traced,
        provenance=provenance,
        assumptions=assumptions,
        not_simulated=unsimulated_edits(kit, report, gated, scope),
    )


# -- what a result may be used for ---------------------------------------------------------


def rank_as_improvement(
    result: PairedResult, *, intervention: InterventionVerdict | None
) -> dict[str, Any]:
    """What ranking ``result`` rests on: ``reasons`` leave nothing to rank by
    (no points, or an output with no number), ``caveats`` qualify the ranking
    and never block it (operator, 2026-12-27).

    ``intervention`` is the sealed verdict :func:`evaluate_intervention`
    returned (``report["verdict_record"]``), never a caller's string: whether a
    real drive has confirmed this change is the first caveat to read. Anything
    but an :class:`InterventionVerdict` (e.g. a sealed ``EcuOutputVerdict``,
    the ECU-output test, which says nothing about a plant effect) is refused
    by name (``intervention_not_a_verdict``)."""
    if intervention is not None and not isinstance(intervention, InterventionVerdict):
        raise SimulationRefusalError(
            "intervention_not_a_verdict",
            f"{type(intervention).__name__} is not an InterventionVerdict: only "
            "evaluate_intervention's sealed verdict says a drive confirmed an effect",
        )
    caveats: list[str] = []
    if result.plant.get("synthetic"):
        caveats.append("synthetic_plant: the plant is a labelled synthetic one")
    if not result.plant.get("qualified"):
        caveats.append(str(result.plant.get("reason") or "plant_not_qualified"))
    if result.provenance.get("plant_overrides"):
        caveats.append(
            f"{OVERRIDES_NOT_FROZEN}: the plant ran on overridden parameters "
            f"{sorted(result.provenance['plant_overrides'])}, not its frozen set"
        )
    if intervention is None:
        caveats.append("intervention_test_not_passed:none")
    elif not intervention.verify():
        caveats.append("intervention_verdict_unsealed: not minted by evaluate_intervention")
    else:
        if intervention.verdict != "pass":
            caveats.append(f"intervention_test_not_passed:{intervention.verdict}")
        if intervention.synthetic:
            caveats.append("intervention_test_synthetic")
        if (intervention.base_image_sha256, intervention.candidate_image_sha256) != (
            result.base_image_sha256,
            result.candidate_image_sha256,
        ):
            caveats.append("intervention_images_differ: the test was of another change")
        if intervention.baseline_sha256 != result.plant.get("baseline_sha256"):
            caveats.append("intervention_plant_differs: the test ran another baseline")
    reasons: list[str] = []
    for p in result.points:
        for name, o in p["outputs"].items():
            carried = f"{name}@point{p['index']}:{','.join(o['reasons'])}"
            if o["status"] != "supported":
                reasons.append(f"unsupported:{carried}")
            elif o["reasons"]:
                caveats.append(f"qualified:{carried}")
    for name, v in result.traced_outputs.items():
        if v["status"] != "unchanged":
            caveats.append(f"not_simulated:{name}:{v['status']}")
    if not result.points:
        reasons.append("no_points")
    return {"rankable": not reasons, "reasons": reasons, "caveats": caveats}


__all__ = [
    "BATTERY_UNMEASURED",
    "FUEL_MULTIPLIER_ZERO",
    "ECU_RUNNER_OUTPUTS",
    "OUTPUTS",
    "OVERRIDES_NOT_FROZEN",
    "PLANT_ASSUMPTION_PREFIX",
    "PLANT_OUTPUTS",
    "CAVEAT_REASONS",
    "FuelFn",
    "Hold",
    "INJECTOR_EDIT_STATEMENT",
    "INJECTOR_LEVER_TABLES",
    "MAF_CURVE_EDIT_STATEMENT",
    "MAF_CURVE_TABLE",
    "PLANT_CURVE_CONVERTED_STATEMENT",
    "PLANT_CURVE_NOT_FOUND",
    "PLANT_CURVE_STATEMENT",
    "SHORT_PULSE_BELOW_PLANT_FLOOR",
    "SHORT_PULSE_UNDECODED",
    "GateReason",
    "LearnedState",
    "OperatingPoint",
    "PairSide",
    "PairedResult",
    "PairedScenario",
    "PlantAssumption",
    "ReasonScope",
    "SimKit",
    "affected_cells",
    "withholds",
    "compare_scenario_roms",
    "computed_node",
    "ecu_chain",
    "format_plant_assumption",
    "fuel_side",
    "held_ve_fit",
    "load_kit",
    "plant_assumption_lines",
    "plant_assumptions",
    "output_reasons",
    "pair_loop",
    "pair_side",
    "plant_parameters",
    "plant_rail_kpa",
    "rank_as_improvement",
    "refusing_as_simulation",
    "rom_gate",
    "rpm_word",
    "run_paired",
    "stated_sample",
    "twin_gate",
]
