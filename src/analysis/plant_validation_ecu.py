"""E09.12: score the ECU's own outputs against the truck, without the plant.

A prediction written before the drives (:class:`~src.analysis.
plant_validation_schema.PredictionArtifact`) says how each output (BFS, target
phi) moves at each design point; the truck reports those channels. The order of
evidence is fixed (:func:`score_ecu_outputs`): the prediction's files against
their recorded hashes, the declared post-change recordings, the design points
and their pre-change values, then the post-change reads. Each output is tested
per matched pair (:func:`ecu_effect_test`), its outcome given by the same rule
as E07.4's tests (:func:`~src.analysis.plant_validation.score_effect`), and the
verdict is sealed. :func:`ecu_null_control` scores pre-flash drives the same
way: a test that passes there has no power.

The case and its frozen rules are :mod:`src.analysis.plant_validation_schema`;
matching, the noise floor and the recording list are
:mod:`src.analysis.plant_validation`, which does not import this module.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd

from src.analysis.channels import read_channels
from src.analysis.ecu_application import ApplicationModel, load_application_model
from src.analysis.fuel_comp_inputs import load_fuel_comp_declaration
from src.analysis.fuel_comp_rom import FuelCompCalibration, RevisionImageResolver
from src.analysis.fuel_comp_samples import session_samples
from src.analysis.fuel_plant import (
    B06Rules,
    FloatArray,
    FuelPlantProfile,
    FuelPlantRefusalError,
    load_b06,
    load_fuel_plant,
)
from src.analysis.lambda_delivery import load_lambda_delivery
from src.analysis.plant_validation import (
    Band,
    match_pairs,
    noise_floor,
    recorded_sessions,
    score_effect,
    summarize,
)
from src.analysis.plant_validation_schema import (
    Boundary,
    EcuOutputRules,
    EcuOutputSpec,
    EcuPredictionBlock,
    EcuQuantity,
    InterventionCase,
    PredictionArtifact,
    Sealed,
)
from src.session import is_synthetic_session
from src.signals.afr import load_afr_calibration
from src.signals.pairing import PairingPolicy, match_ordered, to_seconds
from src.signals.series import (
    held_value,
    nearest_value,
    pair_series,
    series_of,
    steady_over_window,
)
from src.vehicle.tune_revisions import TuneRevisionRegistry, session_dated_at

# -- E09.12: the plant-free (ECU-side) outputs ----------------------------------------

#: The fuel-trim scaling the application model declares its trim words in
#: (``0x6400`` = 1.0); :func:`trim_independence` reads them from the model.
TRIM_UNITS = "q_0x6400"


@dataclass(frozen=True)
class EcuOutputVerdict(Sealed):
    """The outcome of one :func:`evaluate_ecu_outputs` run, sealed.

    Its body names its kind (:class:`~src.analysis.plant_validation_schema.
    Sealed`), so a verdict typed by a caller, edited with
    ``dataclasses.replace``, or copied field by field into an
    :class:`~src.analysis.plant_validation.InterventionVerdict` fails
    ``verify``. It is a verdict on decoded ECU logic, never on the plant: it
    carries no plant baseline, so it cannot stand in for
    :func:`~src.analysis.plant_validation.evaluate_intervention`'s verdict when a
    tuning effect is ranked."""

    case: str
    #: ``(output id, outcome, n_pairs, floor_pairs)`` per output.
    outcomes: tuple[tuple[str, str, int, int], ...]
    synthetic: bool
    base_image_sha256: str
    candidate_image_sha256: str
    traces_sha256: str
    #: Which frozen block: ``ecu_outputs`` (its amendments by version), or an
    #: :class:`EcuPredictionBlock`'s id.
    block: str
    #: The rules it was scored under: 1 is the block itself, 2.. an
    #: :class:`~src.analysis.plant_validation_schema.EcuAmendment` of
    #: ``ecu_outputs``; with that version's frozen sha256.
    rules_version: int
    rules_sha256: str
    #: The post-change recordings this verdict scored, by name.
    recordings: tuple[str, ...]
    #: ``all``: every declared recording on the candidate revision; ``named``:
    #: a subset chosen by name, with the candidates it left out. A sealed
    #: subset verdict never reads as a full one.
    scope: Literal["all", "named"]
    candidates_not_scored: tuple[str, ...]
    seal: str

    KIND = "ecu_output_verdict"

    def outcome(self, output: str) -> str:
        for name, outcome, _, _ in self.outcomes:
            if name == output:
                return outcome
        raise KeyError(output)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_prediction_artifact(directory: Path, prediction: PredictionArtifact) -> dict[str, str]:
    """Check the prediction's files against their recorded hashes, before
    anything is scored against it; return the hashes checked.

    ``prediction_artifact_missing``: a recorded file is absent.
    ``prediction_artifact_changed``: a file's bytes, the result's digest or
    the design it names differ from the record. A changed prediction is not
    the prediction of record: nothing re-runs or re-dates it here."""
    checked: dict[str, str] = {}
    for rel, recorded in {**prediction.files, **prediction.design_files}.items():
        path = directory / rel
        if not path.is_file():
            raise FuelPlantRefusalError(
                "prediction_artifact_missing", f"{path} is recorded but absent"
            )
        found = _file_sha256(path)
        if found != recorded:
            raise FuelPlantRefusalError(
                "prediction_artifact_changed",
                f"{rel}: sha256 {found}, recorded {recorded} ({prediction.recorded_in})",
            )
        checked[rel] = found
    result = json.loads((directory / prediction.result).read_text())
    design = json.loads((directory / prediction.design_record).read_text())
    named = {
        "result_digest": (result.get("result_digest"), prediction.result_digest),
        "result design": (
            (result.get("cell_table") or {}).get("design_sha256"),
            prediction.design_sha256,
        ),
        "design": (design.get("sha256"), prediction.design_sha256),
    }
    for label, (found_value, recorded) in named.items():
        if found_value != recorded:
            raise FuelPlantRefusalError(
                "prediction_artifact_changed", f"{label} is {found_value}, recorded {recorded}"
            )
    return checked


def trim_independence(model: ApplicationModel, output_ids: Sequence[str]) -> dict[str, Any]:
    """Whether an output's decoded chain reads a fuel trim: the flash reset
    LTFT, so an output that depends on a trim is not comparable across it.

    Walks every node the output's writer depends on (through ``observed``
    nodes too: this is a dependency audit, not an evaluation) and refuses
    (``output_reads_trim``) when one reads or writes a word the model declares
    in the trim scaling (:data:`TRIM_UNITS`). Long-term trim has no RAM word
    in the model; the report says so rather than claiming it was checked."""
    by_id = {n.id: n for n in model.nodes}
    outputs = {o.id: o for o in model.outputs}
    trims = {v.address: v.name for v in model.ram if v.units == TRIM_UNITS}
    named_ltft = sorted(v.name for v in model.ram if "long_term" in v.name)
    out: dict[str, Any] = {
        "trim_words": {f"0x{a:08X}": n for a, n in sorted(trims.items())},
        "long_term_trim_in_model": named_ltft,
        "outputs": {},
    }
    for output_id in output_ids:
        if output_id not in outputs:
            raise FuelPlantRefusalError(
                "model_output_unknown", f"{output_id} is not an application-model output"
            )
        start = outputs[output_id].written_by
        seen: set[str] = set()
        stack = [start]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(by_id[current].depends_on)
        touched = sorted(
            f"{node}:0x{a:08X}"
            for node in seen
            for a in (*by_id[node].reads, *by_id[node].writes)
            if a in trims
        )
        if touched:
            raise FuelPlantRefusalError(
                "output_reads_trim",
                f"{output_id}'s chain touches trim words {touched}: the flash's LTFT reset would "
                "move it apart from the ROM change",
            )
        out["outputs"][output_id] = {"nodes": sorted(seen), "trim_words_read": []}
    return out


def prediction_points(
    directory: Path,
    rules: EcuOutputRules | EcuPredictionBlock,
    *,
    rpm_per_count: float,
    ceilings: Mapping[str, float] | None = None,
) -> pd.DataFrame:
    """The prediction's design points with each output's predicted relative
    change, percent, from its draws: ``pred_lo/mid/hi:<id>`` (the declared
    quantiles and the median, inverted CDF), ``draws:<id>`` the supported
    draws (a point with none is ``not_predicted``), and ``cell``: the point's
    rpm word and fill-interval midpoint on the prediction's own cell ranges.

    ``ceilings`` (output id -> counts, an amendment's ``bfs_ceiling_counts``
    for an ``air_normalised`` output): a draw whose base or candidate is at or
    above it is clamped, not the multiplier's change; it is left out of the
    interval and counted in ``draws_at_ceiling:<id>``.

    Call :func:`verify_prediction_artifact` first; this reads the files as
    they are."""
    prediction = rules.prediction
    design = pd.read_parquet(directory / prediction.design)
    traces = pd.read_parquet(directory / prediction.traces)
    result = json.loads((directory / prediction.result).read_text())
    table = result["cell_table"]
    frame = pd.DataFrame(
        {
            "point": np.arange(len(design)),
            "session": design["session"].astype(str).to_numpy(),
            "t": design["t"].to_numpy(dtype=float),
            "regime": design["regime"].astype(str).to_numpy(),
            "rpm": design["rpm"].to_numpy(dtype=float),
            "load_lo": design["fill_byte_lo"].to_numpy(dtype=float),
            "load_hi": design["fill_byte_hi"].to_numpy(dtype=float),
            "baro_kpa": design["baro_kpa"].to_numpy(dtype=float),
            "iat_c": design["iat_c"].to_numpy(dtype=float),
            "maf_gps": design["maf_gps"].to_numpy(dtype=float),
        }
    )
    lo_q, hi_q = rules.interval_quantiles
    for spec in rules.outputs:
        rows = traces[(traces["output"] == spec.trace_output) & (traces["status"] == "supported")]
        rows = rows[np.isfinite(rows["relative_delta"].to_numpy(dtype=float))]
        ceiling = (ceilings or {}).get(spec.id)
        clamped = np.zeros(len(rows), dtype=bool)
        if ceiling is not None:
            clamped = (rows["base"].to_numpy(dtype=float) >= ceiling) | (
                rows["candidate"].to_numpy(dtype=float) >= ceiling
            )
            at_ceiling = rows[clamped].groupby("point").size()
            rows = rows[~clamped]
        if not len(rows):
            raise FuelPlantRefusalError(
                "output_not_in_traces", f"{spec.trace_output} has no supported trace rows"
            )
        grouped = rows.groupby("point")["relative_delta"]
        stats = pd.DataFrame(
            {
                f"pred_lo:{spec.id}": grouped.quantile(lo_q, interpolation="lower"),
                f"pred_mid:{spec.id}": grouped.quantile(0.5, interpolation="lower"),
                f"pred_hi:{spec.id}": grouped.quantile(hi_q, interpolation="higher"),
                f"draws:{spec.id}": grouped.size(),
            }
        )
        for col in stats.columns:
            if col.startswith("pred_"):
                stats[col] = 100.0 * stats[col]
        frame = frame.merge(stats, left_on="point", right_index=True, how="left")
        frame[f"draws:{spec.id}"] = frame[f"draws:{spec.id}"].fillna(0).astype(int)
        if ceiling is not None:
            frame[f"draws_at_ceiling:{spec.id}"] = (
                frame["point"].map(at_ceiling).fillna(0).astype(int).to_numpy()
            )
    words = np.rint(frame["rpm"].to_numpy(dtype=float) / rpm_per_count)
    mids = np.floor((frame["load_lo"].to_numpy() + frame["load_hi"].to_numpy()) / 2.0)
    frame["cell"] = [
        f"{_cell_label(table['rows'], w, rpm_per_count)}x{_cell_label(table['cols'], m, 1.0)}"
        for w, m in zip(words, mids, strict=True)
    ]
    return frame


def _cell_label(axis: dict[str, Any], value: float, unit: float) -> str:
    """The breakpoint whose cell range (inclusive, open-ended at the ends)
    holds ``value``, in display units (rpm for the speed word)."""
    for bp, (lo, hi) in zip(axis["breakpoints"], axis["cell_ranges"], strict=True):
        if (lo is None or value >= lo) and (hi is None or value <= hi):
            return f"{bp * unit:g}"
    raise FuelPlantRefusalError("cell_unplaced", f"{value} is in no cell range of {axis}")


def pre_observed(
    points: pd.DataFrame,
    rules: EcuOutputRules | EcuPredictionBlock,
    profile: FuelPlantProfile,
    sessions_root: Path,
) -> pd.DataFrame:
    """Each design point's observed outputs on its own pre-change recording:
    the output's read paired one-to-one within the plant's ECU pairing
    tolerance of the point's read (NaN where none is), as E07.3 pairs BFS."""
    out = points.copy()
    tol = profile.steady.ecu_pair_tolerance_s
    for spec in rules.outputs:
        out[f"observed:{spec.id}"] = np.nan
    for session, idx in out.groupby("session").groups.items():
        path = sessions_root / str(session)
        if not path.is_dir():
            raise FuelPlantRefusalError(
                "pre_recording_missing", f"the design's recording {path} is not here"
            )
        long = read_channels(path, [s.observed for s in rules.outputs], acquired_time=True)
        t = out.loc[idx, "t"].to_numpy(dtype=float)
        for spec in rules.outputs:
            out.loc[idx, f"observed:{spec.id}"] = pair_series(
                t, series_of(long, spec.observed), tol
            )
    return out


def _regime_labels(phi: FloatArray, band: float) -> np.ndarray:
    """E07.3's regime from the bracketed commanded phi
    (:func:`src.analysis.fuel_plant_eval.build_samples`, the same band)."""
    regime = np.full(len(phi), "unknown", dtype=object)
    regime[np.abs(phi - 1.0) <= band] = "closed_loop"
    regime[phi > 1.0 + band] = "enrichment"
    regime[phi < 1.0 - band] = "lean_target"
    return regime


ECU_READ_COLUMNS = (
    "session",
    "t",
    "observed",
    "rpm",
    "maf_gps",
    "baro_kpa",
    "iat_c",
    "coolant_c",
    "regime",
    "load_lo",
    "load_hi",
    "state",
)


def ecu_output_reads(
    session: Path,
    output: EcuOutputSpec,
    profile: FuelPlantProfile,
    delay: B06Rules,
    fill: pd.DataFrame,
    *,
    image_sha256: str,
    boundary: Boundary,
    side: Literal["post", "pre"] = "post",
) -> pd.DataFrame:
    """One row per read of the output's own channel on a post-change recording,
    with the conditions the case matches on, each on the acquisition clock.

    The design built its points this way, so a post read is what would have
    been a point on this drive: rpm and MAF paired one-to-one within the plant's
    ``pair_tolerance_s``; baro, IAT and coolant the nearest read within
    ``slow_max_age_s``; the regime from the bracketed commanded phi; steady when
    the rpm and MAF windows over ``window_s`` before the read hold the plant's
    spans (the pulse-read clause is dropped: the output's read is the anchor);
    warm at ``min_coolant_c``; and the fill byte N02's closed-loop-route
    interval (``fill``, :func:`fill_samples`) paired one-to-one within
    ``pair_tolerance_s``, on ``image_sha256`` only (``fill_image_mismatch``).

    ``state`` is ``eligible`` or the first reason, in this precedence:
    ``not_co_observed`` (no rpm and no MAF read), ``missing_input``, ``cold``,
    ``transient``, ``fill_byte_unpaired``, ``fill_byte:<N02 state:reason>``.
    Reads before the flash refuse (``wrong_side``). ``side="pre"`` reads a
    pre-flash recording the same way (a null control, :func:`ecu_null_control`):
    there a read at or after the flash refuses ``wrong_side``."""
    s, rule = profile.specs, profile.steady
    specs = list(
        dict.fromkeys(
            [output.observed, s.rpm, s.maf, s.baro, s.intake_temp, s.coolant, s.reference_phi]
        )
    )
    try:
        long = read_channels(session, specs, acquired_time=True)
    except FileNotFoundError:
        long = pd.DataFrame(columns=["timestamp", "spec", "value"])
    obs = series_of(long, output.observed)
    t = obs.times
    if not len(t):
        return pd.DataFrame({c: pd.Series([], dtype=object) for c in ECU_READ_COLUMNS})
    if side == "post" and float(t.min()) < boundary.at.timestamp():
        raise FuelPlantRefusalError(
            "wrong_side",
            f"{session.name} has {output.observed} reads before {boundary.at.isoformat()}",
        )
    if side == "pre" and float(t.max()) >= boundary.at.timestamp():
        raise FuelPlantRefusalError(
            "wrong_side",
            f"{session.name} has {output.observed} reads at or after {boundary.at.isoformat()}",
        )
    frame = pd.DataFrame({"session": session.name, "t": t, "observed": obs.values})
    rpm_s, maf_s = series_of(long, s.rpm), series_of(long, s.maf)
    frame["rpm"] = pair_series(t, rpm_s, rule.pair_tolerance_s)
    frame["maf_gps"] = pair_series(t, maf_s, rule.pair_tolerance_s)
    frame["baro_kpa"] = nearest_value(series_of(long, s.baro), t, rule.slow_max_age_s)
    frame["iat_c"] = nearest_value(series_of(long, s.intake_temp), t, rule.slow_max_age_s)
    frame["coolant_c"] = nearest_value(series_of(long, s.coolant), t, rule.slow_max_age_s)
    phi = held_value(series_of(long, s.reference_phi), t, rule.reference_phi_max_age_s)
    frame["regime"] = _regime_labels(phi, delay.closed_loop_band)
    steady = steady_over_window(
        rpm_s,
        t,
        window_s=rule.window_s,
        centre=frame["rpm"].to_numpy(),
        max_span=rule.rpm_span,
        min_reads=rule.min_rpm_reads,
    ) & steady_over_window(
        maf_s,
        t,
        window_s=rule.window_s,
        centre=frame["maf_gps"].to_numpy(),
        max_span=rule.maf_span,
        min_reads=rule.min_maf_reads,
    )
    fill_reason, load_lo, load_hi = _pair_fill(t, fill, rule.pair_tolerance_s, image_sha256)
    frame["load_lo"], frame["load_hi"] = load_lo, load_hi
    needed = frame[["rpm", "baro_kpa", "iat_c", "coolant_c"]].to_numpy(dtype=float)
    state = np.full(len(t), "eligible", dtype=object)
    checks: list[tuple[np.ndarray, object]] = [
        (fill_reason != "", fill_reason),
        (~steady, "transient"),
        (frame["coolant_c"].to_numpy() < rule.min_coolant_c, "cold"),
        (~np.isfinite(needed).all(axis=1), "missing_input"),
        (
            ~np.isfinite(frame[["rpm", "maf_gps"]].to_numpy(dtype=float)).any(axis=1),
            "not_co_observed",
        ),
    ]
    for mask, name in checks:  # last assignment wins: the list is reverse precedence
        mask = np.asarray(mask, dtype=bool)
        state[mask] = name[mask] if isinstance(name, np.ndarray) else name
    frame["state"] = state
    return frame[list(ECU_READ_COLUMNS)]


def _pair_fill(
    t: FloatArray, fill: pd.DataFrame, tolerance_s: float, image_sha256: str
) -> tuple[np.ndarray, FloatArray, FloatArray]:
    """N02's closed-loop fill interval per anchor: ``(reason, lo, hi)`` with
    reason ``""`` where an interval is paired, as the design pairs it."""
    reason = np.full(len(t), "fill_byte_unpaired", dtype=object)
    lo = np.full(len(t), np.nan)
    hi = np.full(len(t), np.nan)
    rows = fill[fill["route"] == "closed_loop"].reset_index(drop=True) if len(fill) else fill
    if not len(rows) or not len(t):
        return reason, lo, hi
    times = np.asarray(to_seconds(rows["timestamp"]), dtype=float)
    order = np.argsort(times, kind="stable")
    policy = PairingPolicy.within(pd.Timedelta(seconds=tolerance_s), reference="a")
    matched = match_ordered(t, times[order], policy)
    for a, b in zip(matched.index_a.tolist(), order[matched.index_b].tolist(), strict=True):
        row = rows.iloc[int(b)]
        values = [row[c] for c in ("byte_lo", "byte_hi", "rpm_word_lo", "rpm_word_hi")]
        if not all(v is not None and pd.notna(v) for v in values):
            why = row.get("reason")
            reason[a] = (
                f"fill_byte:{row['state']}:{why if isinstance(why, str) and why else 'no_interval'}"
            )
            continue
        if row["image_sha256"] != image_sha256:
            raise FuelPlantRefusalError(
                "fill_image_mismatch",
                f"fill byte at t={times[b]:.3f} was reconstructed on {row['revision']} "
                f"({str(row['image_sha256'])[:12]}...), not {image_sha256[:12]}...",
            )
        reason[a], lo[a], hi[a] = "", float(values[0]), float(values[1])
    return reason, lo, hi


def fill_samples(
    session: Path,
    profile_dir: Path,
    registry: TuneRevisionRegistry,
    resolver: RevisionImageResolver | Callable[[str], FuelCompCalibration],
) -> pd.DataFrame:
    """N02's samples (:func:`src.analysis.fuel_comp_samples.session_samples`)
    of one recording, the fill byte reconstructed on the revision in force at
    each sample, as the design reconstructed its own."""
    providers = profile_dir / "tuning_providers.yaml"
    samples = session_samples(
        session,
        declaration=load_fuel_comp_declaration(profile_dir),
        delivery=load_lambda_delivery(
            profile_dir / "lambda_delivery.yaml",
            providers_path=providers if providers.exists() else None,
        ),
        afr_calibration=load_afr_calibration(profile_dir / "afr_calibration.yaml"),
        registry=registry,
        resolver=resolver,
    )
    return samples.frame


def _relative_pct(a: FloatArray, b: FloatArray) -> FloatArray:
    out: FloatArray = 100.0 * (a / b - 1.0)
    return out


_INTERVAL = ("load_lo", "load_hi")


def _compared(
    frame: pd.DataFrame,
    side: str,
    quantity: EcuQuantity,
    ceiling: float | None,
    exclusions: dict[str, int],
) -> FloatArray:
    """The value one side compares per row, NaN where it is excluded, each
    exclusion counted by name.

    ``raw``: the output's read (``<side>_observed_unpaired`` when missing or
    not positive). ``air_normalised``: BFS x rpm / MAF at the read's own
    paired rpm and MAF; ``<side>_at_ceiling`` (a read at or above the rpm
    ceiling's clamp is not 4 x (Tp x FC >> 7)) and ``<side>_maf_unpaired``
    are named apart."""
    if not len(frame):
        exclusions[f"{side}_observed_unpaired"] = 0
        return np.array([], dtype=float)
    value = frame["observed"].to_numpy(dtype=float).copy()
    missing = ~(np.isfinite(value) & (value > 0))
    exclusions[f"{side}_observed_unpaired"] = int(missing.sum())
    value[missing] = np.nan
    if quantity == "raw":
        return value
    if ceiling is None:
        raise FuelPlantRefusalError(
            "ceiling_unstated", "air_normalised BFS needs the ceiling its clamp is excluded at"
        )
    clamped = ~missing & (value >= ceiling)
    exclusions[f"{side}_at_ceiling"] = int(clamped.sum())
    value[clamped] = np.nan
    rpm = frame["rpm"].to_numpy(dtype=float)
    maf = (
        frame["maf_gps"].to_numpy(dtype=float)
        if "maf_gps" in frame
        else np.full(len(value), np.nan)
    )
    no_air = np.isfinite(value) & ~(np.isfinite(maf) & (maf > 0) & np.isfinite(rpm))
    exclusions[f"{side}_maf_unpaired"] = int(no_air.sum())
    with np.errstate(divide="ignore", invalid="ignore"):
        out: FloatArray = np.where(no_air, np.nan, value * rpm / maf)
    return out


def ecu_effect_test(
    pre: pd.DataFrame,
    post: pd.DataFrame,
    case: InterventionCase,
    *,
    quantity: EcuQuantity = "raw",
    ceiling: float | None = None,
    resolvable: bool = False,
    exclude_unknown_regime: bool = False,
) -> dict[str, Any]:
    """Does one ECU-side output move, per matched pair, as the prediction says?

    ``resolvable`` (amendment 3): only design points whose predicted |change|
    (the median) exceeds the floor are paired, so every counted pair is one
    the test has power at; with fewer than ``min_pairs`` such pairs where all
    predicted points would have given enough, the verdict is
    ``insufficient_evidence`` named ``prediction_unresolvable``.
    ``exclude_unknown_regime`` drops ``unknown``-regime reads on both sides
    (``*_regime_unknown``): E07.4's effect tests score named regimes only.

    ``pre``: the prediction's design points (``session``, ``t``, ``regime``,
    ``rpm``, ``load_lo``/``load_hi``, ``baro_kpa``, ``iat_c``), each with the
    pre-change recording's ``observed`` value there and the predicted relative
    change ``pred_lo``/``pred_mid``/``pred_hi`` (percent); optional ``cell``.
    ``post``: the output's own post-change reads (:func:`ecu_output_reads`).

    A post read is paired one-to-one, nearest first, with a design point in the
    same regime under the case's matching, both ends of the two fill intervals
    within the byte tolerance. Observed change = post / pre - 1 at the pair;
    predicted = that point's interval. The floor is the same quantity over
    pre-vs-pre pairs of design points (no change between them), within one
    recording only at ``floor.min_separation_s``; its declared quantile of
    |change| widens the predicted interval for within-uncertainty. Nothing
    here reads a trim: the outputs do not depend on one
    (:func:`trim_independence`).

    ``quantity`` (an
    :class:`~src.analysis.plant_validation_schema.EcuAmendment`'s):
    ``air_normalised`` compares
    BFS x rpm / MAF on both sides instead of BFS, each side at its own paired
    rpm and MAF, and excludes reads at ``ceiling`` by name (:func:`_compared`).
    The predicted interval is unchanged: at one design point base and
    candidate share its rpm and airflow, so the normalised change is the
    traces' candidate / base - 1. Refused (``maf_curves_differ``) where the two
    ROMs turn the sensor reading into airflow by different curves."""
    if quantity == "air_normalised":
        case.require_one_maf_curve("air_normalised BFS")
    acc = case.acceptance
    exclusions: dict[str, int] = {}
    pre_value = _compared(pre, "pre", quantity, ceiling, exclusions)
    if exclude_unknown_regime:
        unknown = np.isfinite(pre_value) & (pre["regime"].astype(str).to_numpy() == "unknown")
        exclusions["pre_regime_unknown"] = int(unknown.sum())
        pre_value = np.where(unknown, np.nan, pre_value)
    has_obs = np.isfinite(pre_value)
    pre_obs = pre[has_obs].reset_index(drop=True).assign(value=pre_value[has_obs])
    fi, fj = match_pairs(pre_obs, pre_obs, case.matching, floor=case.floor, load=_INTERVAL)
    obs = pre_obs["value"].to_numpy(dtype=float)
    floor_res = _relative_pct(obs[fi], obs[fj]) if len(fi) else np.array([], dtype=float)
    floor_res = floor_res[np.isfinite(floor_res)]
    floor = noise_floor(floor_res, acc)

    predicted = np.isfinite(pre_obs["pred_mid"].to_numpy(dtype=float)) if len(pre_obs) else []
    exclusions["pre_not_predicted"] = int((~np.asarray(predicted, dtype=bool)).sum())
    scored = pre_obs[np.asarray(predicted, dtype=bool)].reset_index(drop=True)
    all_predicted = scored
    if resolvable:
        mids = np.abs(scored["pred_mid"].to_numpy(dtype=float))
        beyond = mids > floor if floor is not None else np.zeros(len(scored), dtype=bool)
        exclusions["pre_unresolvable"] = int((~beyond).sum())
        scored = scored[beyond].reset_index(drop=True)

    post_states = (
        {str(k): int(v) for k, v in post["state"].value_counts().items()} if len(post) else {}
    )
    in_state = (
        post[(post["state"] == "eligible").to_numpy()].reset_index(drop=True) if len(post) else post
    )
    post_value = _compared(in_state, "post", quantity, ceiling, exclusions)
    if exclude_unknown_regime:
        unknown = np.isfinite(post_value) & (
            in_state["regime"].astype(str).to_numpy() == "unknown"
            if len(in_state)
            else np.array([], dtype=bool)
        )
        exclusions["post_regime_unknown"] = int(unknown.sum())
        post_value = np.where(unknown, np.nan, post_value)
    keep = np.isfinite(post_value)
    usable = in_state[keep].reset_index(drop=True).assign(value=post_value[keep])
    i, j = match_pairs(usable, scored, case.matching, load=_INTERVAL)
    a, b = usable.iloc[i].reset_index(drop=True), scored.iloc[j].reset_index(drop=True)
    observed = (
        _relative_pct(a["value"].to_numpy(dtype=float), b["value"].to_numpy(dtype=float))
        if len(a)
        else np.array([], dtype=float)
    )
    lo = b["pred_lo"].to_numpy(dtype=float) if len(b) else np.array([])
    mid = b["pred_mid"].to_numpy(dtype=float) if len(b) else np.array([])
    hi = b["pred_hi"].to_numpy(dtype=float) if len(b) else np.array([])
    score = score_effect(observed, mid, Band(lo, hi, floor), acc, name_signed_count=True)
    signed, agree, inside = score.signed, score.agree, score.inside
    n_signed = int(signed.sum())
    outcome, why = score.outcome, score.reason
    pairs_all = len(observed)
    if resolvable:
        pairs_all = len(match_pairs(usable, all_predicted, case.matching, load=_INTERVAL)[0])
        if floor is None:
            outcome, why = "insufficient_evidence", "condition-matched noise floor unavailable"
        elif len(observed) < acc.min_pairs and pairs_all >= acc.min_pairs:
            why = (
                f"prediction_unresolvable: {len(observed)} pairs predict |change| beyond the "
                f"{floor:.2f} % floor, < {acc.min_pairs} (all predicted points: {pairs_all} pairs)"
            )
    if (
        resolvable
        and outcome == "insufficient_evidence"
        and str(why).startswith("prediction_unresolvable")
    ):
        empty: str | None = str(why)
    elif not len(post):
        empty = "never_captured: no read of the output on any post-change recording"
    elif not len(usable):
        empty = f"filtered: no post-change read is eligible ({post_states})"
    elif not len(observed):
        empty = "unmatched: no eligible post-change read matches a design point"
    else:
        empty = None
    cells: dict[str, dict[str, int]] = {}
    if len(b) and "cell" in b:
        for k, cell in enumerate(b["cell"].astype(str).tolist()):
            entry = cells.setdefault(cell, {"n_pairs": 0, "n_signed": 0, "agree": 0, "within": 0})
            entry["n_pairs"] += 1
            entry["n_signed"] += int(signed[k])
            entry["agree"] += int(signed[k] and agree[k])
            entry["within"] += int(inside[k])
    return {
        "quantity": quantity,
        "resolvable_only": resolvable,
        "n_pairs": len(observed),
        "pairs_before_resolvable": pairs_all,
        "n_signed": n_signed,
        "post_reads": len(post),
        "post_states": post_states,
        "post_eligible": len(usable),
        "post_sessions": sorted(set(post["session"])) if len(post) else [],
        "design_points": len(pre),
        "exclusions": exclusions,
        "empty": empty,
        "observed_change_pct": summarize(observed),
        "predicted_change_pct": summarize(mid),
        "residual_pct": summarize(observed - mid),
        "noise_floor_pct": floor,
        "floor_pairs": len(floor_res),
        "direction_agreement": score.direction,
        "within_uncertainty": score.within,
        "cells": dict(sorted(cells.items())),
        "outcome": outcome,
        "reason": why,
    }


def _output_frame(points: pd.DataFrame, output_id: str) -> pd.DataFrame:
    """The design points with one output's columns under the generic names
    :func:`ecu_effect_test` reads."""
    rename = {
        f"observed:{output_id}": "observed",
        f"pred_lo:{output_id}": "pred_lo",
        f"pred_mid:{output_id}": "pred_mid",
        f"pred_hi:{output_id}": "pred_hi",
    }
    keep = [
        c
        for c in (
            "session",
            "t",
            "regime",
            "rpm",
            "maf_gps",
            "load_lo",
            "load_hi",
            "baro_kpa",
            "iat_c",
        )
        if c in points
    ]
    if "cell" in points:
        keep.append("cell")
    return points[keep + list(rename)].rename(columns=rename)


@dataclass(frozen=True)
class _EcuScoring:
    """The frozen rules one ECU-output score runs under, resolved once from
    ``ecu_outputs`` (with an amendment) or a prediction block."""

    block: str
    rules: EcuOutputRules | EcuPredictionBlock
    version: int
    sha256: str
    reason: str | None
    quantities: dict[str, EcuQuantity]
    ceiling: float | None
    resolvable: bool
    exclude_unknown_regime: bool

    @property
    def prediction(self) -> PredictionArtifact:
        return self.rules.prediction

    def ceilings(self) -> dict[str, float]:
        """Output id -> the clamp a draw is left out at (``air_normalised`` only)."""
        if self.ceiling is None:
            return {}
        return {k: self.ceiling for k, q in self.quantities.items() if q == "air_normalised"}


def _ecu_scoring(
    case: InterventionCase, *, amendment: int | None, block: str | None
) -> _EcuScoring:
    """``ecu_outputs_undeclared`` without the original block (every prediction
    block shares its post list); ``block_and_amendment``: an amendment belongs
    to ``ecu_outputs``, a prediction block is frozen with its own rules."""
    rules = case.ecu_outputs
    if rules is None:
        raise FuelPlantRefusalError("ecu_outputs_undeclared", f"case {case.id} has no ecu_outputs")
    if block is not None:
        if amendment is not None:
            raise FuelPlantRefusalError(
                "block_and_amendment",
                f"amendment {amendment} amends ecu_outputs; block {block!r} carries its own rules",
            )
        b = case.ecu_prediction(block)
        return _EcuScoring(
            block=b.id,
            rules=b,
            version=1,
            sha256=b.frozen_rules.sha256,
            reason=b.reason,
            quantities=dict(b.quantities),
            ceiling=float(b.bfs_ceiling_counts),
            resolvable=b.resolvable == "predicted_beyond_floor",
            exclude_unknown_regime=bool(b.exclude_unknown_regime),
        )
    amended = None if amendment is None else case.ecu_amendment(amendment)
    if amended is None:
        return _EcuScoring(
            block="ecu_outputs",
            rules=rules,
            version=1,
            sha256=rules.frozen_rules.sha256,
            reason=None,
            quantities={},
            ceiling=None,
            resolvable=False,
            exclude_unknown_regime=False,
        )
    return _EcuScoring(
        block="ecu_outputs",
        rules=rules,
        version=amended.version,
        sha256=amended.frozen_rules.sha256,
        reason=amended.reason,
        quantities=dict(amended.quantities),
        ceiling=float(amended.bfs_ceiling_counts),
        resolvable=amended.resolvable == "predicted_beyond_floor",
        exclude_unknown_regime=bool(amended.exclude_unknown_regime),
    )


def _ecu_test(
    points: pd.DataFrame,
    reads: pd.DataFrame,
    case: InterventionCase,
    scoring: _EcuScoring,
    spec: EcuOutputSpec,
) -> dict[str, Any]:
    """:func:`ecu_effect_test` for one output under the resolved rules."""
    quantity = scoring.quantities.get(spec.id, "raw")
    return ecu_effect_test(
        _output_frame(points, spec.id),
        reads,
        case,
        quantity=quantity,
        ceiling=scoring.ceiling if quantity == "air_normalised" else None,
        resolvable=scoring.resolvable,
        exclude_unknown_regime=scoring.exclude_unknown_regime,
    )


def evaluate_ecu_outputs(
    case: InterventionCase,
    points: pd.DataFrame,
    post: Mapping[str, pd.DataFrame],
    *,
    artifact: Mapping[str, str],
    trims: Mapping[str, Any] | None = None,
    amendment: int | None = None,
    block: str | None = None,
    recordings: Sequence[str] | None = None,
    scope_kind: Literal["all", "named"] | None = None,
    candidates_not_scored: Sequence[str] = (),
) -> dict[str, Any]:
    """E09.12's verdict per ECU-side output, sealed.

    ``amendment``: score under that
    :class:`~src.analysis.plant_validation_schema.EcuAmendment` version (its
    quantities and ceiling) instead of the original block; ``block``: under
    that :class:`EcuPredictionBlock` (its own artifact, outputs and rules)
    instead. Either way the verdict names the block, rules version and sha it
    was scored under.
    ``recordings``: the declared post-change recordings scored (default all
    of :meth:`InterventionCase.ecu_post_recordings`); the verdict names them.
    ``scope_kind`` (default ``all`` without ``recordings``, else ``named``) and
    ``candidates_not_scored`` are sealed with it.

    ``points``: :func:`prediction_points` with :func:`pre_observed`'s columns.
    ``post``: per output id, its post-change reads (:func:`ecu_output_reads`
    over the case's ``post`` recordings). ``artifact``: the hashes
    :func:`verify_prediction_artifact` checked (the traces' among them).

    Refusals: ``ecu_outputs_undeclared``, ``outputs_mismatch``,
    ``rules_not_frozen`` (the shared matching, floor and acceptance),
    ``undeclared_recording`` (a post read from a recording not in
    ``ecu_outputs.post``), ``synthetic_as_observed`` / ``synthetic_mismatch``
    (a ``_sim-*`` recording on a recorded case, or the reverse) and
    ``prediction_not_verified``. The plant's qualification is not read:
    BFS and target phi are the ECU's decoded integer logic."""
    scoring = _ecu_scoring(case, amendment=amendment, block=block)
    rules = scoring.rules
    if case.frozen_rules is None:
        raise FuelPlantRefusalError(
            "rules_not_frozen",
            f"case {case.id}'s matching, floor and acceptance are not frozen: an ECU-output "
            "score uses them",
        )
    rules_version, rules_sha = scoring.version, scoring.sha256
    ids = [o.id for o in rules.outputs]
    if sorted(post) != sorted(ids):
        raise FuelPlantRefusalError(
            "outputs_mismatch", f"post reads for {sorted(post)}, the case declares {sorted(ids)}"
        )
    traces_sha = artifact.get(rules.prediction.traces)
    if traces_sha != rules.prediction.files[rules.prediction.traces]:
        raise FuelPlantRefusalError(
            "prediction_not_verified",
            "pass the hashes verify_prediction_artifact checked: the traces are not among them",
        )
    sessions = {str(s) for f in post.values() if len(f) for s in f["session"]}
    declared = case.ecu_post_recordings()
    scope = list(declared if recordings is None else recordings)
    outside = sorted(set(scope) - set(declared))
    if outside:
        raise FuelPlantRefusalError(
            "undeclared_recording", f"{outside} are not declared post-change recordings"
        )
    undeclared = sorted(sessions - set(scope))
    if undeclared:
        raise FuelPlantRefusalError(
            "undeclared_recording",
            f"{undeclared} are not in ecu_outputs.post: declare recordings before scoring them",
        )
    observed_sessions = sessions | {str(s) for s in points["session"]}
    synthetic = {is_synthetic_session(s) for s in observed_sessions}
    if case.synthetic and synthetic != {True}:
        raise FuelPlantRefusalError(
            "synthetic_mismatch", "a synthetic case scores _sim-* traces only"
        )
    if not case.synthetic and True in synthetic:
        raise FuelPlantRefusalError(
            "synthetic_as_observed", "a _sim-* trace is never an observation of the vehicle"
        )
    tests = {
        spec.id: {
            "observed_channel": spec.observed,
            "trace_output": spec.trace_output,
            **_ecu_test(points, post[spec.id], case, scoring, spec),
        }
        for spec in rules.outputs
    }
    report: dict[str, Any] = {
        "case": case.id,
        "synthetic": case.synthetic,
        "claim": (
            "synthetic demonstration of the path; not evidence about the vehicle"
            if case.synthetic
            else "ECU-side outputs of the prediction of record against the truck"
        ),
        "plant": "not used: BFS and target phi are decoded ECU logic; plant_not_qualified "
        "does not gate this verdict",
        "rules": {
            "block": scoring.block,
            "version": rules_version,
            "sha256": rules_sha,
            "reason": scoring.reason,
        },
        "verdicts": {k: t["outcome"] for k, t in tests.items()},
        "effect_tests": tests,
        "prediction": {
            "artifact": rules.prediction.artifact,
            "result_digest": rules.prediction.result_digest,
            "design_sha256": rules.prediction.design_sha256,
            "hashes_checked": dict(artifact),
        },
        "post_recordings": scope,
        "scope": scope_kind or ("all" if recordings is None else "named"),
        "candidates_not_scored": list(candidates_not_scored),
        "learned_state": trims,
        "base_image_sha256": case.base_image_sha256,
        "candidate_image_sha256": case.candidate_image_sha256,
    }
    report["verdict_record"] = EcuOutputVerdict._mint(
        case=case.id,
        outcomes=tuple(
            (k, str(t["outcome"]), int(t["n_pairs"]), int(t["floor_pairs"]))
            for k, t in tests.items()
        ),
        synthetic=case.synthetic,
        base_image_sha256=case.base_image_sha256,
        candidate_image_sha256=case.candidate_image_sha256,
        traces_sha256=traces_sha,
        block=scoring.block,
        rules_version=rules_version,
        rules_sha256=rules_sha,
        recordings=tuple(scope),
        scope=report["scope"],
        candidates_not_scored=tuple(candidates_not_scored),
    )
    return report


def candidate_recordings(
    root: Path, registry: TuneRevisionRegistry, case: InterventionCase
) -> list[str]:
    """Every recording under ``root`` that ran on the case's candidate
    revision, dated by its first sample (``for_session``), oldest first."""
    found: list[tuple[datetime, str]] = []
    for path in recorded_sessions(root):
        rev = registry.for_session(path)
        if rev is not None and rev.revision == case.candidate_revision:
            dated = session_dated_at(path)
            found.append((dated or datetime.max.replace(tzinfo=UTC), path.name))
    return [name for _, name in sorted(found)]


def post_scope(
    case: InterventionCase,
    boundary: Boundary,
    on_candidate: Sequence[str],
    sessions_root: Path,
    *,
    recordings: Sequence[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Which declared post-change recordings to score, and which candidate
    recordings are left unscored.

    Without ``recordings`` every recording on the candidate revision is
    scored and must be declared (``post_recording_undeclared``): none is
    chosen. With ``recordings``, those (declared, by name) only; the others on
    disk are returned so the report names them. Every scored recording must be
    here on the candidate revision (``post_recording_missing``) with its first
    sample after the flash (``post_recording_before_flash``)."""
    declared = case.ecu_post_recordings()
    if recordings is None:
        missing = sorted(set(on_candidate) - set(declared))
        if missing:
            raise FuelPlantRefusalError(
                "post_recording_undeclared",
                f"{missing} ran on {case.candidate_revision} and are not declared (append them "
                "to ecu_post_appended): every post-change recording is scored, none is chosen",
            )
        scope = list(declared)
    else:
        scope = list(recordings)
        outside = sorted(set(scope) - set(declared))
        if outside:
            raise FuelPlantRefusalError(
                "undeclared_recording", f"{outside} are not declared post-change recordings"
            )
    absent = sorted(set(scope) - set(on_candidate))
    if absent:
        raise FuelPlantRefusalError(
            "post_recording_missing",
            f"{absent} are declared but not here on {case.candidate_revision}",
        )
    for name in scope:
        first = session_dated_at(sessions_root / name)
        if first is None or first < boundary.at:
            raise FuelPlantRefusalError(
                "post_recording_before_flash",
                f"{name}'s first sample ({first}) is not after the flash {boundary.at.isoformat()}",
            )
    return scope, sorted(set(on_candidate) - set(scope))


@dataclass(frozen=True)
class _EcuInputs:
    """The pre side of one ECU-output score, built after the artifact check."""

    scoring: _EcuScoring
    artifact: dict[str, str]
    design: dict[str, Any]
    points: pd.DataFrame
    profile: FuelPlantProfile
    delay: B06Rules
    trims: dict[str, Any]


def _check_design_recordings(block: EcuPredictionBlock, design: Mapping[str, Any]) -> None:
    """``design_recordings_mismatch``: the block names other drives than the
    design was built from, so its null control's independence is unproven."""
    built = sorted(str(s["session"]) for s in design.get("sessions") or [])
    if built != sorted(block.design_recordings):
        raise FuelPlantRefusalError(
            "design_recordings_mismatch",
            f"block {block.id} declares design recordings {sorted(block.design_recordings)}, "
            f"the design was built from {built}",
        )


def _ecu_inputs(
    case: InterventionCase,
    *,
    profile_dir: Path,
    sessions_root: Path,
    predictions_root: Path,
    amendment: int | None,
    block: str | None,
) -> _EcuInputs:
    """The artifact checked against its recorded hashes first, then (for a
    prediction block) its design recordings, then the design points with their
    pre-change values. No post-change recording is read here."""
    scoring = _ecu_scoring(case, amendment=amendment, block=block)
    rules = scoring.rules
    directory = predictions_root / rules.prediction.artifact
    artifact = verify_prediction_artifact(directory, rules.prediction)
    design = json.loads((directory / rules.prediction.design_record).read_text())
    if isinstance(rules, EcuPredictionBlock):
        _check_design_recordings(rules, design)
    profile, _ = load_fuel_plant(profile_dir, str(design["plant_version"]))
    delay = load_b06(profile_dir, profile.delay)
    model, _ = load_application_model(profile_dir)
    trims = trim_independence(model, [o.model_output for o in rules.outputs])
    declaration = load_fuel_comp_declaration(profile_dir)
    points = prediction_points(
        directory,
        rules,
        rpm_per_count=declaration.inputs.rpm.rpm_per_count,
        ceilings=scoring.ceilings(),
    )
    if isinstance(rules, EcuPredictionBlock):
        in_points = sorted(set(points["session"].astype(str)) - set(rules.design_recordings))
        if in_points:
            raise FuelPlantRefusalError(
                "design_recordings_mismatch",
                f"design points come from {in_points}, not declared in block {rules.id}",
            )
    points = pre_observed(points, rules, profile, sessions_root)
    return _EcuInputs(scoring, artifact, design, points, profile, delay, trims)


def _empty_reads() -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series([], dtype=object) for c in ECU_READ_COLUMNS})


def score_ecu_outputs(
    case: InterventionCase,
    boundary: Boundary,
    registry: TuneRevisionRegistry,
    *,
    profile_dir: Path,
    sessions_root: Path,
    predictions_root: Path,
    resolver: RevisionImageResolver | Callable[[str], FuelCompCalibration],
    amendment: int | None = None,
    block: str | None = None,
    recordings: Sequence[str] | None = None,
) -> tuple[dict[str, Any], pd.DataFrame, dict[str, pd.DataFrame]]:
    """E09.12 end to end, in the order of evidence: the prediction's files are
    checked against their recorded hashes before any post-change read is
    taken; every recording on the candidate revision must be declared
    (``post_recording_undeclared``); then the design points, their pre-change
    values, and each output's post-change reads. Returns the sealed report,
    the points and the post reads per output. ``amendment`` scores under that
    :class:`~src.analysis.plant_validation_schema.EcuAmendment` version, ``block`` under that
    :class:`EcuPredictionBlock` (:func:`evaluate_ecu_outputs`).
    ``recordings`` names declared recordings to score instead of all of them
    (:func:`post_scope`): the report lists the candidates it did not score."""
    scoring = _ecu_scoring(case, amendment=amendment, block=block)
    directory = predictions_root / scoring.prediction.artifact
    verify_prediction_artifact(directory, scoring.prediction)
    on_candidate = candidate_recordings(sessions_root, registry, case)
    scope, not_scored = post_scope(
        case, boundary, on_candidate, sessions_root, recordings=recordings
    )
    inputs = _ecu_inputs(
        case,
        profile_dir=profile_dir,
        sessions_root=sessions_root,
        predictions_root=predictions_root,
        amendment=amendment,
        block=block,
    )
    rules = inputs.scoring.rules
    post: dict[str, list[pd.DataFrame]] = {o.id: [] for o in rules.outputs}
    for name in scope:
        path = sessions_root / name
        fill = fill_samples(path, profile_dir, registry, resolver)
        for spec in rules.outputs:
            post[spec.id].append(
                ecu_output_reads(
                    path,
                    spec,
                    inputs.profile,
                    inputs.delay,
                    fill,
                    image_sha256=case.candidate_image_sha256,
                    boundary=boundary,
                )
            )
    reads = {
        k: (
            pd.concat([f for f in v if len(f)], ignore_index=True)
            if any(len(f) for f in v)
            else _empty_reads()
        )
        for k, v in post.items()
    }
    report = evaluate_ecu_outputs(
        case,
        inputs.points,
        reads,
        artifact=inputs.artifact,
        trims=inputs.trims,
        amendment=amendment,
        block=block,
        recordings=scope,
        scope_kind="all" if recordings is None else "named",
        candidates_not_scored=not_scored,
    )
    report["plant_version_of_design"] = inputs.design["plant_version"]
    return report, inputs.points, reads


def ecu_null_control(
    case: InterventionCase,
    boundary: Boundary,
    registry: TuneRevisionRegistry,
    *,
    block: str,
    profile_dir: Path,
    sessions_root: Path,
    predictions_root: Path,
    resolver: RevisionImageResolver | Callable[[str], FuelCompCalibration],
) -> dict[str, Any]:
    """A prediction block's null control: each of its ``null_control`` drives,
    pre-flash on the base image (no ROM change), scored as if post-change
    against the block's REAL prediction under the block's rules. A test with
    power does not pass there.

    In the order of evidence, as :func:`score_ecu_outputs`: the artifact and
    the design recordings first. A drive must be here
    (``null_drive_missing``), on the base revision by its first sample
    (``null_drive_not_on_base``) and wholly before the flash (reads after it
    refuse ``wrong_side``); the fill byte is reconstructed and checked on the
    base image. Not part of any verdict: this is the control's evidence, and
    ``passed`` names any drive and output that passed."""
    inputs = _ecu_inputs(
        case,
        profile_dir=profile_dir,
        sessions_root=sessions_root,
        predictions_root=predictions_root,
        amendment=None,
        block=block,
    )
    rules = inputs.scoring.rules
    assert isinstance(rules, EcuPredictionBlock)
    drives: dict[str, dict[str, Any]] = {}
    for name in rules.null_control:
        path = sessions_root / name
        if not path.is_dir():
            raise FuelPlantRefusalError("null_drive_missing", f"{path} is not here")
        rev = registry.for_session(path)
        if rev is None or rev.revision != case.base_revision:
            raise FuelPlantRefusalError(
                "null_drive_not_on_base",
                f"{name} ran on {None if rev is None else rev.revision}, not {case.base_revision}",
            )
        fill = fill_samples(path, profile_dir, registry, resolver)
        drives[name] = {
            spec.id: _ecu_test(
                inputs.points,
                ecu_output_reads(
                    path,
                    spec,
                    inputs.profile,
                    inputs.delay,
                    fill,
                    image_sha256=case.base_image_sha256,
                    boundary=boundary,
                    side="pre",
                ),
                case,
                inputs.scoring,
                spec,
            )
            for spec in rules.outputs
        }
    return {
        "case": case.id,
        "block": rules.id,
        "rules_sha256": inputs.scoring.sha256,
        "claim": "null control: the base image on both sides, scored against the real "
        "prediction; a pass here is a test without power, not evidence",
        "hashes_checked": inputs.artifact,
        "design_points": len(inputs.points),
        "drives": drives,
        "passed": sorted(
            f"{name}:{output}"
            for name, tests in drives.items()
            for output, test in tests.items()
            if test["outcome"] == "pass"
        ),
    }


__all__ = [
    "ECU_READ_COLUMNS",
    "TRIM_UNITS",
    "EcuOutputVerdict",
    "candidate_recordings",
    "ecu_effect_test",
    "ecu_null_control",
    "ecu_output_reads",
    "evaluate_ecu_outputs",
    "fill_samples",
    "post_scope",
    "pre_observed",
    "prediction_points",
    "score_ecu_outputs",
    "trim_independence",
    "verify_prediction_artifact",
]
