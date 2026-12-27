"""Mint E01 evidence from delivery error and fuel-pressure droop (E03.1, E03.2).

:func:`mint_delivery_error` runs B06's :func:`~src.analysis.tuning.delivery_error`
(the Mode 01 route, the profile's WOT load floor and rpm bands) on a stored
session and writes one :class:`~src.evidence.records.Evidence` record;
:func:`mint_fuel_pressure_droop` mints the fuel-pressure residuals of the
vehicle's fault model (``fault_hypotheses.yaml``): closed-loop droop at high
airflow, and the injector flow lost to droop at the rows B06's enrichment
eligibility admits — the observation that can refute delivery sag. Neither
rebuilds delivery analysis: both consume B06's eligibility, lag and gates
exactly as the MCP tool and the digest do.

What the records say is fixed here, not by the caller:

* **Engine response, not ECU computation.** Delivery error compares the
  measured mixture with the ECM's command; the target-phi twin (E02/E05)
  predicts the command itself. ``labels["evidence_class"]`` says which, and
  the investigation refuses the other class (``delivery_investigation``).
* **Which kind of empty.** Commanded AFR never captured is ``missing_input``
  (with the capture-profile cause when the manifest names it); captured but
  never co-observed within the acquisition separation is ``stale_input``; the
  gates leaving no eligible enrichment row is ``uncovered`` with every gate's
  count. None of them carries a residual, so none can read as a zero error.
* **A sign is qualified or absent.** ``labels["sign"]`` is written only
  against the regime's condition-matched floor (B06's ``regime_noise_floor``),
  only for a delay-stable result, and **never for a drive that informed the
  enrichment constants** (``lambda_delivery.yaml`` enrichment
  ``informed_by``): its residual is in-sample, so the record carries
  ``labels["sign_refused"]`` instead and no sign exists to qualify a
  discrepancy (the same independence rule B06's ``LeakedDriveError`` enforces).
* **Which channels the drive had.** ``labels["fault_model_channels"]`` lists
  the fault model's channels the session holds, so the structural analysis is
  computed per drive on that drive's own channels.

Re-minting the same session supersedes through the ledger (subject over the
same data); the same incident on another drive is a recurrence.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

import duckdb
import numpy as np
import pandas as pd

import src.analysis.channels as channels_module
import src.analysis.channels_align as channels_align_module
import src.analysis.channels_plan as channels_plan_module
import src.analysis.engine_builds as engine_builds_module
import src.analysis.fault_model as fault_model_module
import src.analysis.fuel_pressure_droop as fuel_pressure_droop_module
import src.analysis.fuel_system as fuel_system_module
import src.analysis.lambda_delivery as lambda_delivery_module
import src.analysis.tuning as tuning_module
import src.evidence.envelope as envelope_module
import src.signals.bins as bins_module
from src.analysis.channels import read_channels
from src.analysis.compare_evidence import comparison_identity
from src.analysis.engine_builds import EngineBuild, EngineBuildRefusalError, delivery_labels
from src.analysis.fault_model import FaultModel, observed_sign
from src.analysis.fuel_pressure_droop import (
    CLOSED_LOOP_STATUS,
    InjectorPressure,
    PressureComparison,
    closed_loop_reads,
    compare_pressure,
    droop_sign,
    flow_loss_sign,
    injector_pressure,
    median_se,
    non_overlapping,
)
from src.analysis.fuel_system import FuelSystemFacts
from src.analysis.lambda_delivery import LambdaDeliveryDeclaration, regime_noise_floor
from src.analysis.tuning import (
    EQUIV_RATIO_SPEC,
    DeliveryError,
    GateError,
    InputsNotCapturedError,
    delivery_error,
    gate_delivery_samples,
    mode01_route,
    read_delivery_inputs,
)
from src.analysis.tuning_context import TuningContext
from src.artifact_hash import sha256_file
from src.evidence.envelope import EvidenceEnvelope, session_window
from src.evidence.ledger import MemoryLedger
from src.evidence.provenance import code_version, hash_json, hash_session_files
from src.evidence.records import (
    DETECTABLE_SIGMA,
    Conditions,
    Provenance,
    Quantity,
    Result,
    UnevaluableReason,
)
from src.paths import BINDINGS_YAML, DIDS_YAML
from src.signals.pairing import to_seconds
from src.signals.series import Series, nearest_value, series_of, window_means
from src.storage.session_files import session_files_fingerprint
from src.timefmt import utc_datetime

__all__ = [
    "CLOSED_LOOP_STATUS",
    "DELIVERY_INCIDENT",
    "DELIVERY_QUANTITY",
    "DELIVERY_REGION",
    "DELIVERY_TOOL",
    "DELIVERY_TOOL_VERSION",
    "DROOP_INCIDENT",
    "DROOP_LIMITATIONS",
    "DROOP_QUANTITY",
    "DROOP_TOOL",
    "DROOP_TOOL_VERSION",
    "ENGINE_RESPONSE",
    "FLOW_LOSS_QUANTITY",
    "INFORMED_REFUSAL",
    "BARO_SPEC",
    "MANIFOLD_PRESSURE_SPECS",
    "drive_informed_constants",
    "mint_delivery_error",
    "mint_fuel_pressure_droop",
    "session_specs",
]

DELIVERY_TOOL = "lambda_delivery_error"
#: Bump when the mapping from a delivery result to evidence changes.
#: 3: the engine the session was recorded on, and what the number leaves out
#: (``src.analysis.engine_builds.delivery_labels``).
DELIVERY_TOOL_VERSION = "3"
#: The recurring phenomenon: commanded-versus-measured lambda at enrichment.
DELIVERY_INCIDENT = "lambda_delivery:enrichment"
DELIVERY_QUANTITY = "delivery_error_pct"
#: The fault model's residual and region this evidence observes.
DELIVERY_RESIDUAL = "delivery_error"
DELIVERY_REGION = "enrichment"

DROOP_TOOL = "fuel_pressure_droop"
#: 3: ``labels["limitations"]``, the induction refusals, and standard errors
#: from non-overlapping pressure windows (M01.14).
#: 4: the flow loss from the pressure across the injector, under the vehicle's
#: fuel-system declaration (``fuel_system.yaml``, required); forced induction
#: evaluated with a recorded manifold pressure (M01.14).
#: 5: induction and fuel system are those of the build the session was recorded
#: on (``src.analysis.engine_builds``), not one undated value.
DROOP_TOOL_VERSION = "5"
DROOP_INCIDENT = "fuel_pressure:droop_with_airflow"
#: Closed-loop high-airflow droop (``fuel_pressure_droop@high_airflow``).
DROOP_QUANTITY = "fuel_pressure_droop_pct"
DROOP_RESIDUAL = "fuel_pressure_droop"
#: Injector flow lost to droop at enrichment (``pressure_flow_loss@enrichment``).
FLOW_LOSS_QUANTITY = "fuel_pressure_flow_loss_pct"
FLOW_LOSS_RESIDUAL = "pressure_flow_loss"

#: ``labels["limitations"]`` on every fuel-pressure record, whatever its result:
#: what the number does not contain (M01.14), by the declaration's manifold
#: source (``undeclared``: the vehicle has no ``fuel_system.yaml``;
#: ``unresolved``: which build the session was recorded on is not known).
DROOP_LIMITATIONS: dict[str, str] = {
    "ambient_upper_bound": (
        "manifold pressure is taken as ambient at every read: no manifold-pressure channel, "
        "on an engine declared naturally aspirated. The droop is the rail's own fall. The "
        "flow loss is from the pressure across the injector (rail gauge + baro - manifold) "
        "at ambient manifold, which under an injector model that compensates vacuum is an "
        "upper bound: where a target read ran below ambient by v the loss is "
        "1 - sqrt((P + v) / (P_ref + v)), about 0.13 points smaller at a 2 % droop and "
        "50 kPa of vacuum. It is no bound under boost, where this source is refused"
    ),
    "recorded": (
        "manifold pressure is the recorded channel, paired per read (window mean), with "
        "baro the nearest read within the declared age. What the injector model "
        "compensates is the fuel-system declaration's, from the firmware, not measured. "
        "The droop is the regulated pressure's own fall; the flow loss counts manifold "
        "pressure the model does not compensate (boost, under a vacuum-only model) as "
        "flow lost"
    ),
    "undeclared": (
        "no fuel-system declaration (fuel_system.yaml): which pressure the regulator holds "
        "and what the injector model compensates are unknown, so the pressure across the "
        "injector cannot be formed"
    ),
    "unresolved": (
        "which engine build recorded the session is not known, so neither its induction nor "
        "its fuel system is, and the pressure across the injector cannot be formed"
    ),
}

#: ``labels["evidence_class"]``: what a residual is a disagreement *of*.
ENGINE_RESPONSE = "engine_response"

PRESSURE_SPEC = "sensor:FUEL_PRESSURE"
#: Manifold absolute pressure, under either name the derived channels read it
#: by (``src.signals.derived``): the Mode 01 PID 0x0B or a decoded broadcast.
MANIFOLD_PRESSURE_SPECS: tuple[str, ...] = ("obd:INTAKE_PRESSURE", "decoded:MAP")
MAF_SPEC = "obd:MAF"
#: Baro (PID 0x33), which makes a recorded manifold absolute pressure a
#: manifold-over-ambient term against a gauge rail.
BARO_SPEC = "obd:BAROMETRIC_PRESSURE"
FUEL_STATUS_SPEC = "obd:FUEL_STATUS"

#: Why an in-sample drive's residual carries no sign.
INFORMED_REFUSAL = (
    "this drive informed the enrichment eligibility constants "
    "(lambda_delivery.yaml enrichment informed_by): its residual is in-sample, not "
    "independent evidence of a discrepancy"
)


def session_specs(session: Path) -> frozenset[str]:
    """Every ``source:channel`` spec stored in ``session`` (a channel already
    namespaced, like ``mem:<NAME>``, is kept as it is). Two columns only."""
    files = sorted(Path(session).glob("telemetry-*.parquet"))
    if not files:
        return frozenset()
    rows = duckdb.sql(
        "SELECT DISTINCT source, channel FROM read_parquet($files)",
        params={"files": [str(f) for f in files]},
    ).fetchall()
    return frozenset(
        str(channel) if ":" in str(channel) else f"{source}:{channel}" for source, channel in rows
    )


def _model_channels(model: FaultModel, session: Path) -> str:
    """The fault model's channels this session holds, comma-joined."""
    wanted = {spec for r in model.residuals for group in r.channel_sets for spec in group}
    return ",".join(sorted(wanted & session_specs(session)))


def drive_informed_constants(declaration: LambdaDeliveryDeclaration | None, session: Path) -> bool:
    """Whether ``session`` chose B06's enrichment eligibility constants."""
    if declaration is None:
        return False
    return Path(session).name in declaration.eligibility.regimes.enrichment.informed_by


def _hash_model(obj: Any) -> str:
    dump = getattr(obj, "model_dump", None)
    return hash_json(dump(mode="json") if callable(dump) else repr(obj))


def _band_key(label: str) -> str:
    return "band:" + label.strip("([])").replace(", ", "-")


def _delivery_values(result: DeliveryError) -> dict[str, Quantity]:
    values = {
        "band_averaged": Quantity(value=result.band_averaged_pct, unit="percent"),
        "pooled": Quantity(value=result.pooled_pct, unit="percent"),
        "eligible_rows": Quantity(value=float(result.n), unit="1"),
    }
    for row in result.bands.to_dict(orient="records"):
        values[_band_key(str(row["rpm_band"]))] = Quantity(
            value=float(row["error_pct"]), unit="percent"
        )
    sensitivity = result.delay_sensitivity
    if sensitivity is not None and sensitivity.get("spread_pct") is not None:
        values["delay_bracket_spread"] = Quantity(
            value=float(sensitivity["spread_pct"]), unit="percent"
        )
    return values


def _undeclared(context: TuningContext) -> list[str]:
    return [
        name
        for name, value in (
            ("lambda_delivery.yaml", context.lambda_delivery),
            ("tuning_providers.yaml mode01_wot", context.mode01_wot),
            ("afr_calibration.yaml", context.calibration),
        )
        if value is None
    ]


def _not_captured(envelope: EvidenceEnvelope, refusal: InputsNotCapturedError) -> str:
    if refusal.kind == "not_captured":
        return envelope.unevaluable("missing_input", str(refusal), "not_captured")
    return envelope.unevaluable("stale_input", str(refusal), "not_co_observed")


def mint_delivery_error(
    ledger: MemoryLedger,
    session: Path,
    context: TuningContext,
    model: FaultModel,
    model_sha256: str,
    *,
    vin: str | None,
    program_id: str | None,
    measured_spec: str = "obd:O2_WR_LAMBDA_S1",
    bindings_path: Path = BINDINGS_YAML,
    dids_path: Path = DIDS_YAML,
    now: datetime | None = None,
) -> str:
    """Delivery error at enrichment on ``session`` as evidence; returns its id.

    The Mode 01 route at the profile's ``mode01_wot`` load floor and rpm
    bands, as the MCP ``get_delivery_error`` default. The record's regime is
    the gate set it actually applied, stated by this tool. ``now`` is the
    ledger's record time (tests replaying a timeline; ``None``: the clock).
    """
    session = Path(session)
    vehicle, calibration_conflict = comparison_identity(
        ledger.vehicle, session, vin=vin, program_id=program_id, tune_registry=context.registry
    )
    declaration = context.lambda_delivery
    wot = context.mode01_wot
    informed = drive_informed_constants(declaration, session)
    policy: dict[str, Any] = {
        "route": "mode01",
        "measured_spec": measured_spec,
        "min_load_pct": None if wot is None else wot.load_floor_pct,
        "rpm_bands": None if wot is None else list(wot.rpm_bands),
        "sign_sigma": DETECTABLE_SIGMA,
        "fault_model_version": model.version,
    }
    envelope = EvidenceEnvelope(
        ledger=ledger,
        session=session.name,
        window=session_window(session),
        vehicle=vehicle,
        provenance=Provenance(
            producer=DELIVERY_TOOL,
            producer_kind="tool",
            version=DELIVERY_TOOL_VERSION,
            code_version=code_version(
                sys.modules[__name__],
                envelope_module,
                engine_builds_module,
                tuning_module,
                lambda_delivery_module,
                channels_module,
                channels_plan_module,
                channels_align_module,
                bins_module,
            ),
        ),
        conditions=Conditions(
            regime=(
                "enrichment: lambda_delivery.yaml enrichment eligibility, Mode 01 open loop, "
                f"load above {policy['min_load_pct']} percent, rpm bands {policy['rpm_bands']}"
            ),
            vehicle_state="engine_running",
            operating_mode=DELIVERY_REGION,
        ),
        subject=f"{DELIVERY_TOOL}:{session.name}:mode01:{measured_spec}:{hash_json(policy)[:16]}",
        incident=DELIVERY_INCIDENT,
        channels=(EQUIV_RATIO_SPEC, measured_spec),
        inputs={
            "session_files": hash_session_files(session_files_fingerprint(session)),
            "lambda_delivery": _hash_model(declaration),
            "afr_calibration": _hash_model(context.calibration),
            "noise_floor": _hash_model(context.noise_floor),
            "fault_model": model_sha256,
            "bindings": sha256_file(bindings_path),
            "dids": sha256_file(dids_path),
        },
        policy=policy,
        labels={
            "evidence_class": ENGINE_RESPONSE,
            "residual": DELIVERY_RESIDUAL,
            "region": DELIVERY_REGION,
            "quantity": DELIVERY_QUANTITY,
            "measured_spec": measured_spec,
            **delivery_labels(context.engine_builds, session),
            "session_informed_constants": str(informed).lower(),
            "fault_model_version": str(model.version),
            "fault_model_channels": _model_channels(model, session),
        },
        flags=(
            *(("calibration_conflict",) if calibration_conflict else ()),
            *(("informed_constants",) if informed else ()),
        ),
        timestamp_basis="acquired",
        now=now,
    )
    if declaration is None or wot is None or context.calibration is None:
        return envelope.unevaluable(
            "unknown_context",
            "this vehicle declares no "
            + ", ".join(_undeclared(context))
            + "; delivery error is refused",
            "not_declared",
        )
    try:
        result = delivery_error(
            session,
            declaration=declaration,
            calibration=context.calibration,
            rpm_bands=wot.rpm_bands,
            min_load=wot.load_floor_pct,
            measured_spec=measured_spec,
            revisions=context.registry,
            bindings_path=bindings_path,
            dids_path=dids_path,
            mode01_exclusion_note=context.mode01_exclusion_note,
        )
    except InputsNotCapturedError as refusal:
        return _not_captured(envelope, refusal)
    except GateError as refusal:
        return envelope.unevaluable("refused", str(refusal), "refused")

    if result.n == 0:
        filtered = result.gates.get("filtered", {})
        detail = (
            "no commanded-target read survived the delivery gates at enrichment: the "
            "drive did not reach the region, which is not a zero error. Removed: "
            + ", ".join(f"{gate} {count}" for gate, count in filtered.items())
        )
        return envelope.unevaluable("uncovered", detail, "no_eligible_rows")

    extra: dict[str, str] = {"tune_revision": str(result.tune_revision)}
    values = _delivery_values(result)
    floor = regime_noise_floor(context.noise_floor, DELIVERY_REGION, declaration)
    sensitivity = result.delay_sensitivity
    if floor.get("available"):
        threshold = DETECTABLE_SIGMA * float(floor["sd_pct"])
        values["floor_sd"] = Quantity(value=float(floor["sd_pct"]), unit="percent")
        values["detectable"] = Quantity(value=threshold, unit="percent")
        extra["floor_conditions"] = str(floor["conditions"])
    if informed:
        extra["sign_refused"] = INFORMED_REFUSAL
    elif not floor.get("available"):
        extra["sign_refused"] = f"no condition-matched floor: {floor.get('reason')}"
    elif sensitivity is not None and not sensitivity.get("stable", True):
        extra["sign_refused"] = f"unstable across the delay bracket: {sensitivity.get('reason')}"
    else:
        extra["sign"] = observed_sign(result.band_averaged_pct, values["detectable"].value)
    return envelope.record(
        Result(
            status="evaluated",
            residual=Quantity(value=result.band_averaged_pct, unit="percent"),
        ),
        values=values,
        n=result.n,
        extra=extra,
    )


# ---------------------------------------------------------------------------
# Fuel pressure

# The pressure arithmetic lives in :mod:`src.analysis.fuel_pressure_droop`; the old
# private names stay, for the tests that import them (an `is` test pins each).
_non_overlapping = non_overlapping
_median_se = median_se

DroopRegion = Literal["high_airflow", "enrichment"]

#: Policy keys the fault model's droop residual must declare.
_DROOP_POLICY_KEYS = (
    "window_s",
    "min_samples_per_window",
    "running_min_maf_gs",
    "low_airflow_max_gs",
    "high_airflow_min_gs",
    "min_pairs_low_airflow",
    "min_pairs_high_airflow",
    "min_pairs_enrichment",
    "fuel_status_bracket_s",
    "sigma",
)


def _droop_policy(model: FaultModel, region: DroopRegion) -> tuple[str, dict[str, Any]]:
    """The residual's name and its policy, which the fault model declares so the
    artifact and the evidence cannot disagree."""
    residual_name = DROOP_RESIDUAL if region == "high_airflow" else FLOW_LOSS_RESIDUAL
    residual = model.residual(residual_name)
    if region not in residual.regions:
        raise ValueError(f"{residual_name} is not defined in region {region}")
    policy = dict(residual.policy)
    for key in _DROOP_POLICY_KEYS:
        if key not in policy:
            raise ValueError(f"fault model residual {residual_name} declares no policy {key}")
    policy["fault_model_version"] = model.version
    policy["region"] = region
    return residual_name, policy


def _droop_regime(policy: dict[str, Any], region: DroopRegion) -> str:
    reference = (
        f"closed-loop MAF from {policy['running_min_maf_gs']} to below "
        f"{policy['low_airflow_max_gs']} g/s, same drive"
    )
    if region == "high_airflow":
        return (
            f"high airflow: closed-loop MAF at or above {policy['high_airflow_min_gs']} g/s "
            f"against {reference}"
        )
    return (
        "enrichment: B06 delivery-error enrichment eligibility and gates (Mode 01 "
        f"route, mode01_wot floors) against {reference}"
    )


def _manifold_spec(fuel_system: FuelSystemFacts | None, session: Path) -> str | None:
    """The recorded manifold-pressure channel the declaration's source reads, when
    the session has one (``None`` otherwise, and for ``ambient_upper_bound``)."""
    if fuel_system is None or fuel_system.manifold_pressure.source != "recorded":
        return None
    recorded = session_specs(session)
    return next((spec for spec in MANIFOLD_PRESSURE_SPECS if spec in recorded), None)


def _context_refusal(
    build: EngineBuild, manifold_spec: str | None
) -> tuple[UnevaluableReason, str, str] | None:
    """``(reason, detail, empty_kind)`` when the engine's induction or fuel system
    leaves the pressure across the injector undefined, before anything is read
    (M01.14)."""
    if build.induction == "undeclared":
        return (
            "unknown_context",
            "the vehicle profile declares no induction (vehicle parameter induction: "
            "naturally_aspirated or forced). Whether manifold pressure can rise above "
            "ambient decides what a rail gauge pressure says about the pressure across the "
            "injector, so this evidence cannot be computed for an engine that may boost",
            "not_declared",
        )
    fuel_system = build.fuel_system
    if fuel_system is None:
        return (
            "unknown_context",
            "this vehicle declares no fuel system (its profile's fuel_system.yaml: the "
            "regulator, what the rail sensor reads against, what the injector model "
            "compensates and where manifold pressure comes from). Injector flow follows the "
            "pressure across the injector, which those decide",
            "not_declared",
        )
    if build.induction == "forced" and manifold_spec is None:
        source = fuel_system.manifold_pressure.source
        why = (
            "its fuel system takes manifold pressure as ambient (ambient_upper_bound), "
            "which is no bound under boost"
            if source == "ambient_upper_bound"
            else "this session recorded no manifold pressure ("
            + " or ".join(MANIFOLD_PRESSURE_SPECS)
            + ")"
        )
        return (
            "refused",
            f"forced_induction_without_manifold_pressure: {build.declared_by} declares "
            f"induction forced and {why}. Under boost the manifold pushes back on a "
            "gauge-referenced rail, so injector flow falls with no change on the gauge; "
            "without manifold pressure that loss would read as zero",
            "refused",
        )
    return None


def _group_pressure(
    rail: np.ndarray,
    times: np.ndarray,
    fuel_system: FuelSystemFacts,
    manifold: tuple[Series, Series] | None,
    window: float,
) -> tuple[np.ndarray, InjectorPressure]:
    """``(kept, pressure)``: the group's reads with a manifold term, as
    :class:`~src.analysis.fuel_pressure_droop.InjectorPressure`.

    ``manifold`` is ``(manifold absolute, baro)`` for a ``recorded`` source:
    the manifold is the mean within the rail's own window, baro the nearest read
    within the declared age; a read with either missing is dropped. ``None``
    (``ambient_upper_bound``) is manifold at ambient on every read."""
    if manifold is None:
        kept = np.ones(len(rail), dtype=bool)
        over = np.zeros(len(rail))
        gauge = rail
    else:
        map_series, baro_series = manifold
        map_kpa, _count = window_means(map_series.times, map_series.values, times, window)
        max_age = fuel_system.manifold_pressure.baro_max_age_s
        assert max_age is not None  # the schema requires it for a recorded source
        baro = nearest_value(baro_series, times, max_age)
        kept = np.isfinite(map_kpa) & np.isfinite(baro)
        over = (map_kpa - baro)[kept]
        gauge = rail[kept]
        if fuel_system.rail_sensor_reference == "absolute":
            gauge = gauge - baro[kept]
    return kept, injector_pressure(
        gauge,
        over,
        regulator=fuel_system.regulator,
        compensates=fuel_system.injector_model_compensates,
    )


def _eligible_enrichment(
    session: Path,
    context: TuningContext,
    declaration: LambdaDeliveryDeclaration,
    *,
    bindings_path: Path,
    dids_path: Path,
) -> pd.DataFrame:
    """The rows B06's enrichment eligibility admits (the delivery-error gates)."""
    wot = context.mode01_wot
    assert wot is not None and context.calibration is not None  # the caller checked
    route = mode01_route(
        declaration, measured_spec="obd:O2_WR_LAMBDA_S1", min_load=wot.load_floor_pct
    )
    inputs = read_delivery_inputs(
        session,
        route,
        declaration,
        calibration=context.calibration,
        bindings_path=bindings_path,
        dids_path=dids_path,
        mode01_exclusion_note=context.mode01_exclusion_note,
    )
    eligible, _report = gate_delivery_samples(
        inputs,
        route,
        declaration=declaration,
        calibration=context.calibration,
        rpm_bands=wot.rpm_bands,
        min_load=wot.load_floor_pct,
        session=session,
        mode01_exclusion_note=context.mode01_exclusion_note,
    )
    return eligible


def _uncovered(
    envelope: EvidenceEnvelope, values: dict[str, Quantity], what: str, have: int, need: int, n: int
) -> str:
    return envelope.record(
        Result(
            status="unevaluable",
            reason="uncovered",
            detail=(
                f"fuel pressure was captured, but the drive did not cover {what} "
                f"({have} of {need} paired reads); that is not a steady pressure"
            ),
        ),
        values=values,
        n=n,
        extra={"empty_kind": "no_eligible_rows"},
    )


class _DroopVerdict(NamedTuple):
    """What a pressure comparison says in ``region``, as the record states it."""

    #: Values to add, in the order they are written (the margin, the detectable change).
    values: dict[str, Quantity]
    #: Labels: the floor's conditions, then the sign or why there is none.
    labels: dict[str, str]
    residual: float
    uncertainty: float


def _droop_verdict(
    pressure: PressureComparison,
    region: DroopRegion,
    sigma: float,
    *,
    context: TuningContext,
    informed: bool,
) -> _DroopVerdict:
    values = {
        "pressure_low_airflow": Quantity(value=pressure.median_low, unit="kPa"),
        "pressure_target": Quantity(value=pressure.median_target, unit="kPa"),
        "droop": Quantity(
            value=pressure.droop_pct, unit="percent", uncertainty=100.0 * pressure.se_ratio
        ),
        "low_airflow_drift": Quantity(value=100.0 * pressure.drift, unit="percent"),
        # Injector flow scales with the square root of the pressure across it.
        "implied_fuel_flow_change": Quantity(value=-pressure.loss_pct, unit="percent"),
    }
    labels: dict[str, str] = {}
    if region == "high_airflow":
        margin = sigma * 100.0 * pressure.se_ratio + 100.0 * pressure.drift
        values["margin"] = Quantity(value=margin, unit="percent")
        residual, uncertainty = pressure.droop_pct, 100.0 * pressure.se_ratio
        sign, refused = droop_sign(pressure.droop_pct, margin)
    else:
        # d(loss)/d(flow ratio) = -50 / sqrt(flow ratio): carry its error and drift.
        slope = 50.0 / float(np.sqrt(pressure.flow_ratio))
        uncertainty = slope * pressure.se_flow_ratio
        margin = sigma * uncertainty + slope * pressure.flow_drift
        values["margin"] = Quantity(value=margin, unit="percent")
        residual = pressure.loss_pct
        declaration = context.lambda_delivery
        assert declaration is not None  # the enrichment gates required it
        floor = regime_noise_floor(context.noise_floor, "enrichment", declaration)
        detectable = float("nan")
        if floor.get("available"):
            detectable = DETECTABLE_SIGMA * float(floor["sd_pct"])
            values["detectable"] = Quantity(value=detectable, unit="percent")
            labels["floor_conditions"] = str(floor["conditions"])
        sign, refused = None, None
        if informed:
            refused = INFORMED_REFUSAL
        elif not floor.get("available"):
            refused = f"no condition-matched delivery floor: {floor.get('reason')}"
        else:
            sign, refused = flow_loss_sign(pressure.loss_pct, margin, detectable)
    if sign is not None:
        labels["sign"] = sign
    if refused is not None:
        labels["sign_refused"] = refused
    return _DroopVerdict(values, labels, residual, uncertainty)


def mint_fuel_pressure_droop(
    ledger: MemoryLedger,
    session: Path,
    context: TuningContext,
    model: FaultModel,
    model_sha256: str,
    *,
    region: DroopRegion,
    vin: str | None,
    program_id: str | None,
    bindings_path: Path = BINDINGS_YAML,
    dids_path: Path = DIDS_YAML,
    now: datetime | None = None,
) -> str:
    """A fuel-pressure residual of the fault model in ``region``; evidence id.

    The reference is the closed-loop low-airflow pressure of the same drive:
    each MAF read with a closed-loop fuel status bracketed by agreeing status
    reads (fuel status is polled far slower than MAF) and the mean pressure
    within the declared window (the 100 Hz trace aliases injector pulsation,
    so single samples are not pressures). The arithmetic is
    :mod:`src.analysis.fuel_pressure_droop`.

    * ``high_airflow`` (``fuel_pressure_droop``): closed-loop MAF reads at or
      above the high-airflow limit. Value ``100 * (1 - median_high /
      median_low)``. The sign says only fell / rose beyond ``sigma`` standard
      errors plus the low-airflow drift between the drive's halves; no
      healthy-droop floor exists, so "steady" is never claimed.
    * ``enrichment`` (``pressure_flow_loss``): the rows B06's enrichment
      eligibility admits (:func:`~src.analysis.tuning.gate_delivery_samples`,
      the delivery-error gates). Value: injector flow lost,
      ``100 * (1 - sqrt(flow_ratio))``, the pressure across the injector over
      the pressure the injector model assumes
      (:func:`~src.analysis.fuel_pressure_droop.compare_pressure`). Its sign is
      qualified against the delivery error's condition-matched detectable
      change, with the same margin: ``+`` when the loss alone could produce a
      lean the delivery residual detects, ``0`` when it could not. A drive that
      informed the enrichment constants gets no sign.

    Policy comes from the fault model's residual, so the artifact and the
    evidence cannot disagree.

    Injector flow follows the pressure *across* the injector (M01.14), which
    the fuel system of the build the session was recorded on
    (``context.engine_builds``, :mod:`src.analysis.engine_builds`) turns a rail pressure into: which
    pressure the regulator holds, what the rail sensor reads against, what the
    injector model compensates, and where manifold pressure comes from. Every
    record carries ``labels["fuel_system"]`` and ``labels["limitations"]``
    (:data:`DROOP_LIMITATIONS`, by manifold source). Refused before anything
    is read: a profile that declares no ``induction`` or no fuel system is
    ``unknown_context``, and so is a session whose build cannot be told (no
    date, or recorded during an engine changeover); ``forced`` induction without a manifold pressure
    (an ``ambient_upper_bound`` source, or a ``recorded`` one the session has
    no :data:`MANIFOLD_PRESSURE_SPECS` channel for) is
    ``forced_induction_without_manifold_pressure``. Standard errors count only
    non-overlapping pressure windows
    (:func:`~src.analysis.fuel_pressure_droop.median_se`).
    """
    session = Path(session)
    residual_name, policy = _droop_policy(model, region)
    declaration = context.lambda_delivery
    informed = region == "enrichment" and drive_informed_constants(declaration, session)
    vehicle, calibration_conflict = comparison_identity(
        ledger.vehicle, session, vin=vin, program_id=program_id, tune_registry=context.registry
    )
    build: EngineBuild | None = None
    build_refusal: EngineBuildRefusalError | None = None
    try:
        build = context.engine_builds.for_session(session)
    except EngineBuildRefusalError as refusal:
        build_refusal = refusal
    fuel_system = None if build is None else build.fuel_system
    manifold_spec = _manifold_spec(fuel_system, session)
    manifold_specs = () if manifold_spec is None else (manifold_spec, BARO_SPEC)
    specs: tuple[str, ...] = (PRESSURE_SPEC, MAF_SPEC, FUEL_STATUS_SPEC, *manifold_specs)
    if region == "enrichment" and declaration is not None:
        specs += (EQUIV_RATIO_SPEC,)
    if build is None:
        source = described = "unresolved"
    elif fuel_system is None:
        source = described = "undeclared"
    else:
        source, described = fuel_system.manifold_pressure.source, fuel_system.describe()
    hardware = None if build is None else build.hardware_configuration
    envelope = EvidenceEnvelope(
        ledger=ledger,
        session=session.name,
        window=session_window(session),
        vehicle=vehicle,
        provenance=Provenance(
            producer=DROOP_TOOL,
            producer_kind="tool",
            version=DROOP_TOOL_VERSION,
            code_version=code_version(
                sys.modules[__name__],
                envelope_module,
                fuel_pressure_droop_module,
                fuel_system_module,
                engine_builds_module,
                channels_module,
                channels_plan_module,
                channels_align_module,
                fault_model_module,
                tuning_module,
                bins_module,
            ),
        ),
        conditions=Conditions(
            regime=_droop_regime(policy, region),
            vehicle_state="engine_running",
            operating_mode=region,
        ),
        subject=f"{DROOP_TOOL}:{session.name}:{region}:{hash_json(policy)[:16]}",
        incident=DROOP_INCIDENT,
        channels=specs,
        inputs={
            "session_files": hash_session_files(session_files_fingerprint(session)),
            "fault_model": model_sha256,
            "lambda_delivery": _hash_model(declaration),
            "noise_floor": _hash_model(context.noise_floor),
            "fuel_system": _hash_model(fuel_system),
            "bindings": sha256_file(bindings_path),
            "dids": sha256_file(dids_path),
        },
        policy=policy,
        labels={
            "evidence_class": ENGINE_RESPONSE,
            "residual": residual_name,
            "region": region,
            "quantity": DROOP_QUANTITY if region == "high_airflow" else FLOW_LOSS_QUANTITY,
            "session_informed_constants": str(informed).lower(),
            "fault_model_version": str(model.version),
            "fault_model_channels": _model_channels(model, session),
            "limitations": DROOP_LIMITATIONS[source],
            "induction": "unresolved" if build is None else build.induction,
            "fuel_system": described,
            **({} if hardware is None else {"hardware_configuration": hardware}),
            **({} if manifold_spec is None else {"manifold_pressure_spec": manifold_spec}),
        },
        flags=(
            *(("calibration_conflict",) if calibration_conflict else ()),
            *(("informed_constants",) if informed else ()),
            "pressure_on_stored_clock",
        ),
        timestamp_basis="acquired/stored",
        now=now,
    )

    if build is None:
        assert build_refusal is not None  # for_session returned or raised
        return envelope.unevaluable("unknown_context", str(build_refusal), "refused")
    context_refusal = _context_refusal(build, manifold_spec)
    if context_refusal is not None:
        return envelope.unevaluable(*context_refusal)
    assert fuel_system is not None  # _context_refusal refused without one
    needed = [PRESSURE_SPEC, MAF_SPEC, FUEL_STATUS_SPEC, *manifold_specs]
    if fuel_system.manifold_pressure.source == "recorded" and manifold_spec is None:
        needed.append(" or ".join(MANIFOLD_PRESSURE_SPECS))
    frame = read_channels(
        session,
        [PRESSURE_SPEC, MAF_SPEC, FUEL_STATUS_SPEC, *manifold_specs],
        acquired_time=True,
        bindings_path=bindings_path,
        dids_path=dids_path,
    )
    present = set(frame["spec"].unique()) if not frame.empty else set()
    missing = [s for s in needed if s not in present]
    if missing:
        return envelope.unevaluable(
            "missing_input",
            "never captured in this session: "
            + ", ".join(missing)
            + ". Nothing about the drive can change this; the capture must record them "
            "(fuel pressure comes from the analog gauge input).",
            "not_captured",
        )
    manifold = (
        None
        if manifold_spec is None
        else (series_of(frame, manifold_spec), series_of(frame, BARO_SPEC))
    )
    window = float(policy["window_s"])
    reads = closed_loop_reads(
        frame, policy, pressure=PRESSURE_SPEC, maf=MAF_SPEC, fuel_status=FUEL_STATUS_SPEC
    )
    low = reads.low(policy)
    low_kept, low_p = _group_pressure(
        reads.mean[low], reads.maf_t[low], fuel_system, manifold, window
    )
    low_t = reads.maf_t[low][low_kept]
    low_stamps = reads.maf_stamps[low][low_kept]
    n_low = len(low_t)
    values: dict[str, Quantity] = {
        "low_airflow_pairs": Quantity(value=float(n_low), unit="1"),
        "max_maf": Quantity(
            value=float(np.nanmax(reads.maf_v)) if np.isfinite(reads.maf_v).any() else 0.0,
            unit="g/s",
        ),
    }
    need_low = int(policy["min_pairs_low_airflow"])
    if n_low < need_low:
        return _uncovered(envelope, values, "closed-loop low airflow", n_low, need_low, n_low)

    if region == "high_airflow":
        target = reads.high(policy)
        target_rail, target_t = reads.mean[target], reads.maf_t[target]
        target_stamps = reads.maf_stamps[target]
        need = int(policy["min_pairs_high_airflow"])
        what = "closed-loop high airflow"
    else:
        wot = context.mode01_wot
        if declaration is None or wot is None or context.calibration is None:
            return envelope.unevaluable(
                "unknown_context",
                "this vehicle declares no "
                + ", ".join(_undeclared(context))
                + "; B06 enrichment eligibility cannot be applied",
                "not_declared",
            )
        try:
            eligible = _eligible_enrichment(
                session, context, declaration, bindings_path=bindings_path, dids_path=dids_path
            )
        except InputsNotCapturedError as refusal:
            return _not_captured(envelope, refusal)
        except GateError as refusal:
            return envelope.unevaluable("refused", str(refusal), "refused")
        target_stamps = pd.to_datetime(eligible["timestamp"], utc=True)
        e_t = np.asarray(to_seconds(target_stamps), dtype=float)
        e_mean, e_count = window_means(reads.pressure_t, reads.pressure_v, e_t, window)
        keep = e_count >= int(policy["min_samples_per_window"])
        target_rail, target_t = e_mean[keep], e_t[keep]
        target_stamps = target_stamps[keep]
        need = int(policy["min_pairs_enrichment"])
        what = "B06-eligible enrichment"
    target_kept, target_p = _group_pressure(target_rail, target_t, fuel_system, manifold, window)
    target_t = target_t[target_kept]
    target_stamps = target_stamps[target_kept]
    n_target = len(target_t)
    values["target_pairs"] = Quantity(value=float(n_target), unit="1")
    if n_target < need:
        return _uncovered(envelope, values, what, n_target, need, n_low + n_target)

    verdict = _droop_verdict(
        compare_pressure(low_t, low_p, target_t, target_p, window),
        region,
        float(policy["sigma"]),
        context=context,
        informed=informed,
    )
    values.update(verdict.values)
    if manifold is not None:
        # Medians over the target reads: boost the injector model does not
        # compensate (positive is lost flow), and vacuum it does.
        values["manifold_uncompensated"] = Quantity(
            value=float(np.median(target_p.uncompensated)), unit="kPa"
        )
        values["manifold_compensated"] = Quantity(
            value=float(np.median(target_p.compensated)), unit="kPa"
        )
    stamps = pd.concat([low_stamps, pd.Series(target_stamps)])
    window_span = (utc_datetime(stamps.min()), utc_datetime(stamps.max()))
    return envelope.record(
        Result(
            status="evaluated",
            residual=Quantity(
                value=verdict.residual, unit="percent", uncertainty=verdict.uncertainty
            ),
        ),
        values=values,
        n=n_low + n_target,
        extra=verdict.labels,
        window=window_span,
    )
