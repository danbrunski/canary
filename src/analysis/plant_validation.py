"""Validate the fuel plant from telemetry and across an actual intervention (E07.4).

Two parts, each refusing what would make its answer meaningless. The case they
run, and what makes it loadable, is :mod:`src.analysis.plant_validation_schema`.

* **Channel inventory** (:func:`inventory_session`). For every plant need --
  raw command, airflow/speed, lambda, thermal/barometric, voltage, fuel
  pressure, trims, and the intervention's load input -- each session's read
  count and its *acquisition clock* (median and p90 interval of the persisted
  per-read arrival times, never a count over wall-clock), and the calibration
  revision in force at its first read.
* **Evaluation** (:func:`evaluate_intervention`). One frozen plant, one
  parameter set, both sides of the boundary:

  - the split is by sample time against the boundary (a recording that
    straddles it is refused) and every recording is declared in the case
    before it is scored;
  - **a separate plant per ROM cannot count**: a baseline identified on the
    candidate revision, on a post-change recording, or on a recording the case
    reserves as post-change is refused, and there is exactly one profile
    argument;
  - per-sample plant replay is reported for steady, transient and
    missing-input reads separately, with the observation latency's bracket as
    a separate sensitivity, before and after the change;
  - the intervention's effect is tested per *matched pair* (one post-change
    read, one pre-change read at the same regime, rpm, load input, baro and
    intake temperature; one-to-one), never by comparing aggregates, against a
    condition-matched noise floor from pre-vs-pre pairs (two recordings, or
    one recording at the case's declared minimum separation);
  - learned trim is a declared state: the flash resets LTFT to its stated
    value and relearning is not modelled, so a post-change read whose LTFT has
    moved off that value is ``ltft_relearning`` and is reported, not tested.
    Recorded post-change trims never enter a prediction;
  - the verdict is ``pending`` -- with ``plant_not_qualified`` named -- until
    the plant has passed its own predeclared held-out test
    (:func:`src.analysis.fuel_plant.plant_qualification`), and
    ``no_post_change_data`` until post-change recordings exist. A baseline fit
    alone never qualifies a tuning effect.

One rule turns a test's pairs into its outcome, :func:`score_effect`, here and
in :mod:`src.analysis.plant_validation_ecu` (which scores the ECU's own
outputs, without the plant).

A synthetic (labelled) plant may be evaluated only on ``_sim-*`` traces and its
result carries ``synthetic: true``: it demonstrates the path, never the truck.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

import numpy as np
import pandas as pd

from src.analysis.channels import read_channels
from src.analysis.fuel_plant import (
    Acceptance,
    B06Rules,
    FloatArray,
    FuelPlantProfile,
    FuelPlantRefusalError,
    PlantInputs,
    plant_qualification,
    predict,
    resolve_parameters,
)
from src.analysis.fuel_plant_eval import (
    _stats,
    build_samples,
    check_drive_independence,
    check_origin,
    plant_inputs,
)
from src.analysis.plant_validation_schema import (
    Boundary,
    EffectAcceptance,
    FloorRule,
    InterventionCase,
    LearnedStatePolicy,
    Matching,
    PredictionOfRecord,
    Sealed,
    prediction_order,
)
from src.session import SessionKind, is_synthetic_session, iter_sessions
from src.signals.pairing import to_seconds
from src.signals.series import pair_series, series_of
from src.storage.sessions import session_started_at
from src.timefmt import format_epoch
from src.vehicle.tune_revisions import TuneRevision, TuneRevisionRegistry

#: The plant's needs, by group, as ``Specs`` field names. The case adds its
#: own load input (:attr:`InterventionCase.load_input`).
PLANT_NEEDS: dict[str, tuple[str, ...]] = {
    "raw_command": ("pulse", "bfs"),
    "airflow_speed": ("maf", "rpm"),
    "lambda": ("lambda_observed",),
    "thermal_baro": ("coolant", "intake_temp", "baro"),
    "voltage": ("battery_voltage",),
    "fuel_pressure": ("rail_pressure",),
    "trims": ("stft", "ltft"),
}


#: ``Specs`` fields without which plant replay cannot run at all (BFS and the
#: trims are the ECU's, rail pressure has a working assumption).
REPLAY_NEEDS: tuple[str, ...] = (
    "pulse",
    "maf",
    "rpm",
    "lambda_observed",
    "coolant",
    "intake_temp",
    "baro",
)


#: Reads the plant has no partner for, reported apart from steady and transient.
MISSING_STATES: tuple[str, ...] = ("missing_input", "not_co_observed")


TestOutcome = Literal["pass", "fail", "insufficient_evidence", "not_run"]


# -- inventory ---------------------------------------------------------------------


def _clock(times: FloatArray) -> dict[str, float | int | None]:
    """Acquisition clock of one channel: per-read intervals, never count/duration."""
    n = len(times)
    if n < 2:
        return {"n": n, "median_dt_s": None, "p90_dt_s": None}
    dt = np.diff(np.sort(times))
    return {
        "n": n,
        "median_dt_s": round(float(np.median(dt)), 4),
        "p90_dt_s": round(float(np.quantile(dt, 0.9)), 4),
    }


def inventory_session(
    session: Path,
    profile: FuelPlantProfile,
    *,
    extra: dict[str, str] | None = None,
    registry: TuneRevisionRegistry | None = None,
) -> dict[str, Any]:
    """What one session holds of each plant need, on its acquisition clock.

    ``extra`` maps further group names to a spec (the intervention's load input).
    Reads use the persisted per-read arrival time (``acquired_time=True``); the
    basis each channel's times rest on is reported with it."""
    s = profile.specs
    groups: dict[str, list[str]] = {
        g: [getattr(s, name) for name in names] for g, names in PLANT_NEEDS.items()
    }
    for group, spec in (extra or {}).items():
        groups.setdefault(group, []).append(spec)
    specs = list(dict.fromkeys(spec for group in groups.values() for spec in group))
    try:
        long = read_channels(session, specs, acquired_time=True)
    except FileNotFoundError:
        # A directory with no telemetry parquet: an empty kind, named, not a crash.
        long = pd.DataFrame(columns=["timestamp", "spec", "value"])
    channels: dict[str, dict[str, Any]] = {}
    first = math.inf
    last = -math.inf
    for spec in specs:
        rows = long[long["spec"] == spec]
        times = to_seconds(rows["timestamp"]) if len(rows) else np.array([], dtype=float)
        times = times[np.isfinite(times)]
        entry: dict[str, Any] = _clock(times)
        if "timestamp_basis" in rows and len(rows):
            entry["basis"] = sorted({str(b) for b in rows["timestamp_basis"].unique()})
        channels[spec] = entry
        if len(times):
            first, last = min(first, float(times.min())), max(last, float(times.max()))
    present = {g: [c for c in specs_ if channels[c]["n"] > 0] for g, specs_ in groups.items()}
    started = session_started_at(session.name)
    revision: TuneRevision | None = None
    if registry is not None and math.isfinite(first):
        revision = registry.at(datetime.fromtimestamp(first, tz=UTC), session=session)
    return {
        "session": session.name,
        "started_at": None if started is None else started.isoformat(),
        "first_read": None if not math.isfinite(first) else format_epoch(first),
        "last_read": None if not math.isfinite(last) else format_epoch(last),
        "revision": None if revision is None else revision.revision,
        "channels": channels,
        "groups": {g: {"present": present[g], "complete": present[g] == groups[g]} for g in groups},
        "plant_replay_ready": all(channels[getattr(s, f)]["n"] > 0 for f in REPLAY_NEEDS),
    }


def recorded_sessions(root: Path) -> list[Path]:
    """Every recording under ``root``, oldest first by parsed time: live
    sessions, captures and tuning sessions. Replay output, ``_archive`` and
    simulator traces are not recordings."""
    return [
        p
        for p in iter_sessions(
            root, kinds=(SessionKind.LIVE, SessionKind.CAPTURE, SessionKind.TUNING)
        )
        if not is_synthetic_session(p.name)
    ]


@dataclass(frozen=True)
class InterventionVerdict(Sealed):
    """The outcome of one :func:`evaluate_intervention` run, sealed.

    Minted only there (:class:`~src.analysis.plant_validation_schema.Sealed`):
    a verdict typed by a caller, or one edited with ``dataclasses.replace``,
    fails :meth:`~src.analysis.plant_validation_schema.Sealed.verify`. Ranking a
    tuning effect (:func:`src.analysis.paired_scenarios.rank_as_improvement`)
    takes this, never a string."""

    case: str
    verdict: str
    synthetic: bool
    base_image_sha256: str
    candidate_image_sha256: str
    baseline_sha256: str
    plant_version: str
    qualified_regimes: tuple[str, ...]
    seal: str


Predictor = Callable[[FloatArray, FloatArray], tuple[FloatArray, FloatArray]]


def band_predictor(record: PredictionOfRecord) -> Predictor:
    """``(load_input, rpm) -> (lo, hi)`` percent fuel change from the bands;
    NaN where no band speaks (never extrapolated)."""

    def predict_change(load: FloatArray, rpm: FloatArray) -> tuple[FloatArray, FloatArray]:
        lo = np.full(len(load), np.nan)
        hi = np.full(len(load), np.nan)
        for band in record.bands:
            mask = (load >= band.load_input[0]) & (load < band.load_input[1])
            if band.rpm is not None:
                mask &= (rpm >= band.rpm[0]) & (rpm <= band.rpm[1])
            mask &= np.isnan(lo)
            lo[mask], hi[mask] = band.fuel_change_pct
        return lo, hi

    return predict_change


# -- samples -----------------------------------------------------------------------------


def build_case_samples(
    session: Path, profile: FuelPlantProfile, delay: B06Rules, case: InterventionCase
) -> pd.DataFrame:
    """E07.3's per-pulse-read samples plus the case's load input, paired on the
    acquisition clock within the case's tolerance (NaN when unpaired)."""
    frame = build_samples(session, profile, delay)
    if not len(frame):
        return frame.assign(load_input=pd.Series(dtype=float))
    long = read_channels(session, [case.load_input], acquired_time=True)
    frame = frame.copy()
    frame["load_input"] = pair_series(
        frame["t"].to_numpy(dtype=float),
        series_of(long, case.load_input),
        case.load_input_pair_tolerance_s,
    )
    return frame


def load_input_pairing(samples: pd.DataFrame, case: InterventionCase) -> dict[str, Any]:
    """How many eligible reads carry the case's load input, paired within its
    tolerance. Every effect test matches pairs on the load input, so a side
    with eligible reads and none paired can form no pair at all -- an empty
    result that must say which kind of empty it is."""
    eligible = samples[samples["state"] == "eligible"] if len(samples) else samples
    if "load_input" in eligible:
        paired = int(np.isfinite(eligible["load_input"].to_numpy(dtype=float)).sum())
    else:
        paired = 0
    return {
        "channel": case.load_input,
        "tolerance_s": case.load_input_pair_tolerance_s,
        "eligible_reads": len(eligible),
        "paired": paired,
    }


def _unpaired_reason(side: str, pairing: dict[str, Any]) -> str | None:
    if not pairing["eligible_reads"] or pairing["paired"]:
        return None
    return (
        f"load_input_unpaired: {side}: 0 of {pairing['eligible_reads']} eligible reads have "
        f"{pairing['channel']} within {pairing['tolerance_s']} s, so no pair can be matched "
        "on the load input"
    )


def _span(frame: pd.DataFrame) -> tuple[float, float]:
    t = frame["t"].to_numpy(dtype=float)
    return float(np.nanmin(t)), float(np.nanmax(t))


def split_by_boundary(
    frames: Iterable[pd.DataFrame], boundary: Boundary
) -> tuple[list[pd.DataFrame], list[pd.DataFrame]]:
    """Pre- and post-change recordings by *sample time*, never by name.

    ``straddles_intervention``: a recording with reads on both sides."""
    cut = boundary.at.timestamp()
    pre: list[pd.DataFrame] = []
    post: list[pd.DataFrame] = []
    for frame in frames:
        if not len(frame):
            continue
        lo, hi = _span(frame)
        name = str(frame["session"].iloc[0])
        if lo < cut <= hi:
            raise FuelPlantRefusalError(
                "straddles_intervention",
                f"{name} has reads before and after {boundary.at.isoformat()}",
            )
        (post if lo >= cut else pre).append(frame)
    return pre, post


def check_one_plant(profile: FuelPlantProfile, case: InterventionCase, boundary: Boundary) -> None:
    """A separate plant per ROM cannot count: the one baseline must have been
    identified on the base revision only, before the flash, on no recording the
    case reserves as post-change."""
    baseline = profile.baseline
    if baseline is None or not baseline.frozen:
        raise FuelPlantRefusalError(
            "baseline_not_frozen", "freeze the plant before testing an intervention"
        )
    if case.candidate_revision in baseline.revisions:
        raise FuelPlantRefusalError(
            "plant_fitted_on_candidate_rom",
            f"baseline {baseline.id} was identified on {case.candidate_revision}: a plant fitted "
            "after the change cannot test the change",
        )
    if baseline.revisions != [case.base_revision]:
        raise FuelPlantRefusalError(
            "baseline_revision_mismatch",
            f"baseline {baseline.id} was identified on {baseline.revisions}, the case's base is "
            f"{case.base_revision}",
        )
    fitted = set(baseline.fitted_on) | set(profile.split.identification)
    reserved = sorted(fitted & set(case.split.post))
    unknown = sorted(
        n for n in fitted if session_started_at(n) is None and not is_synthetic_session(n)
    )
    if unknown:
        raise FuelPlantRefusalError(
            "recording_time_unknown",
            f"the plant was identified on {unknown}, whose start time does not parse: it "
            "cannot be shown to precede the flash",
        )
    late = sorted(
        n for n in fitted if (when := session_started_at(n)) is not None and when >= boundary.at
    )
    if reserved or late:
        raise FuelPlantRefusalError(
            "refit_across_intervention",
            f"the plant was identified on post-change recordings {sorted({*reserved, *late})}",
        )


# -- per-sample replay -------------------------------------------------------------------


def _lambda(frame: pd.DataFrame, profile: FuelPlantProfile, delay: B06Rules) -> FloatArray:
    params = resolve_parameters(profile, delay)
    out: FloatArray = predict(plant_inputs(frame), params, profile.geometry).lambda_delivered
    return out


def acceptance_checks(stats: dict[str, Any], acc: Acceptance) -> dict[str, dict[str, Any]]:
    """The plant's own predeclared bounds applied to one block of steady reads."""
    enough = stats["n_regions"] >= acc.min_regions
    return {
        "min_regions": {"value": stats["n_regions"], "bound": acc.min_regions, "pass": enough},
        "pooled_median_abs_pct": {
            "value": abs(stats["median_pct"]),
            "bound": acc.pooled_median_abs_pct,
            "pass": abs(stats["median_pct"]) <= acc.pooled_median_abs_pct,
        },
        "sample_abs_p90_pct": {
            "value": stats["abs_p90_pct"],
            "bound": acc.sample_abs_p90_pct,
            "pass": stats["abs_p90_pct"] <= acc.sample_abs_p90_pct,
        },
        "region_pass_fraction": {
            "value": stats["region_pass_fraction"],
            "bound": acc.region_pass_fraction,
            "pass": stats["region_pass_fraction"] >= acc.region_pass_fraction,
        },
    }


def replay_report(
    frames: Sequence[pd.DataFrame], profile: FuelPlantProfile, delay: B06Rules
) -> tuple[dict[str, Any], pd.DataFrame]:
    """Frozen-plant replay of recorded actuator commands: steady, transient and
    missing reads reported apart, and the lambda delay's bracket as a separate
    observation-latency sensitivity. Returns the summary and the per-sample frame.

    Transient reads are compared only at or above the delay's
    ``transient_min_rpm`` (M01.19): the one frozen delay was fitted on
    enrichment reads at rpm p10 2,600 / median 3,275, and below that exhaust transport is
    longer (0.35-0.45 s at idle), so a low-rpm tip-in's lambda would pair with
    fuel set before the step. Those reads are counted, never scored."""
    data = pd.concat([f for f in frames if len(f)], ignore_index=True) if frames else None
    if data is None or not len(data):
        return {"n_reads": 0, "verdict": "not_run", "reason": "no reads"}, pd.DataFrame()
    inputs = ["pulse_ms", "ecu_dead_time_ms", "rpm", "maf_gps", "baro_kpa", "iat_c"]
    finite = np.isfinite(data[[*inputs, "lambda_obs"]].to_numpy(dtype=float)).all(axis=1)
    data = data.assign(lambda_pred=np.nan, err_pct=np.nan)
    if finite.any():
        lam = _lambda(data[finite], profile, delay)
        data.loc[finite, "lambda_pred"] = lam
        data.loc[finite, "err_pct"] = 100.0 * (
            lam / data.loc[finite, "lambda_obs"].to_numpy(dtype=float) - 1.0
        )
    steady = data[data["state"] == "eligible"]
    transient_all = data[(data["state"] == "transient") & np.isfinite(data["err_pct"])]
    fast = transient_all["rpm"].to_numpy(dtype=float) >= delay.transient_min_rpm
    transient = transient_all[fast]
    steady_stats = _stats(
        steady["err_pct"].to_numpy(dtype=float), steady["region_id"].to_numpy(), profile
    )
    transient_err = transient["err_pct"].to_numpy(dtype=float)
    latency: dict[str, float] = {}
    if len(steady):
        params_lam = steady["lambda_pred"].to_numpy(dtype=float)
        for end in ("lo", "hi"):
            obs = steady[f"lambda_obs_{end}"].to_numpy(dtype=float)
            ok = np.isfinite(obs)
            shifted = 100.0 * (params_lam[ok] / obs[ok] - 1.0)
            latency[f"lambda_observation_delay={end}"] = (
                float(np.median(shifted)) - steady_stats["median_pct"] if ok.any() else math.nan
            )
    checks = acceptance_checks(steady_stats, profile.acceptance) if len(steady) else {}
    summary = {
        "n_reads": len(data),
        "states": {k: int(v) for k, v in data["state"].value_counts().items()},
        "steady": steady_stats,
        "transient": {
            "min_rpm": delay.transient_min_rpm,
            "below_min_rpm": int((~fast).sum()),
            "n_samples": len(transient_err),
            "median_pct": float(np.median(transient_err)) if len(transient_err) else math.nan,
            "abs_p90_pct": (
                float(np.quantile(np.abs(transient_err), 0.9)) if len(transient_err) else math.nan
            ),
        },
        "missing": {s: int((data["state"] == s).sum()) for s in MISSING_STATES},
        "observation_latency_median_shift_pct": latency,
        "checks": checks,
        "verdict": (
            "not_run"
            if not checks
            else "pass"
            if all(c["pass"] for c in checks.values())
            else "fail"
        ),
        "sessions": sorted(set(data["session"])),
    }
    return summary, data


# -- the effect test ---------------------------------------------------------------------


def match_pairs(
    a: pd.DataFrame,
    b: pd.DataFrame,
    m: Matching,
    *,
    floor: FloorRule | None = None,
    load: Sequence[str] = ("load_input",),
) -> tuple[np.ndarray, np.ndarray]:
    """One-to-one pairs ``(i in a, j in b)`` at the same regime and conditions,
    nearest first. With ``floor`` (the pre-vs-pre noise floor), a pair inside
    one recording must be at least ``floor.min_separation_s`` apart.

    ``load`` names the load-input columns, each held within
    ``m.load_input_abs``: one logged byte, or both ends of a reconstructed
    byte interval (``load_lo``, ``load_hi``), so two intervals match only when
    every end is within the tolerance."""
    cols = ["rpm", *load, "baro_kpa", "iat_c"]
    av, bv = a[cols].to_numpy(dtype=float), b[cols].to_numpy(dtype=float)
    ar, br = a["regime"].to_numpy(), b["regime"].to_numpy()
    asess, bsess = a["session"].to_numpy(), b["session"].to_numpy()
    at, bt = a["t"].to_numpy(dtype=float), b["t"].to_numpy(dtype=float)
    scale = np.array([m.rpm_rel, *([m.load_input_abs] * len(load)), m.baro_kpa_abs, m.iat_c_abs])
    found: list[tuple[float, int, int]] = []
    for i in range(len(a)):
        if not np.isfinite(av[i]).all():
            continue
        diff = np.abs(bv - av[i])
        diff[:, 0] = diff[:, 0] / av[i, 0]
        norm = diff / scale
        ok = (norm <= 1.0).all(axis=1) & (br == ar[i])
        if floor is not None:
            ok &= (bsess != asess[i]) | (np.abs(bt - at[i]) >= floor.min_separation_s)
        for j in np.flatnonzero(ok):
            found.append((float(norm[j].sum()), i, int(j)))
    found.sort()
    used_a: set[int] = set()
    # Pairing a frame with itself: a read is used once in either role, so the
    # mirror pair (j, i) never counts as a second, independent pair.
    used_b: set[int] = used_a if a is b else set()
    ia: list[int] = []
    jb: list[int] = []
    for _, pa, pb in found:
        if pa in used_a or pb in used_b:
            continue
        used_a.add(pa)
        used_b.add(pb)
        ia.append(pa)
        jb.append(pb)
    return np.asarray(ia, dtype=int), np.asarray(jb, dtype=int)


def _plant_lambda_at(
    post: pd.DataFrame,
    effective_ms: FloatArray,
    profile: FuelPlantProfile,
    delay: B06Rules,
) -> FloatArray:
    """The frozen plant at the post-change reads' conditions, with an effective
    pulse the *prediction* supplies (never the post-change read's own)."""
    inputs = plant_inputs(post)
    pulse = inputs.ecu_dead_time_ms + effective_ms
    params = resolve_parameters(profile, delay)
    stated = PlantInputs(
        pulse_ms=pulse,
        ecu_dead_time_ms=inputs.ecu_dead_time_ms,
        rpm=inputs.rpm,
        maf_gps=inputs.maf_gps,
        baro_kpa=inputs.baro_kpa,
        iat_c=inputs.iat_c,
        rail_kpa=inputs.rail_kpa,
    )
    out: FloatArray = predict(stated, params, profile.geometry).lambda_delivered
    return out


def _ltft_state(ltft: FloatArray, policy: LearnedStatePolicy) -> np.ndarray:
    state = np.full(len(ltft), "reset_holds", dtype=object)
    state[np.abs(ltft - policy.reset_value_pct) > policy.relearn_tolerance_pct] = "ltft_relearning"
    state[~np.isfinite(ltft)] = "ltft_unobserved"
    return state


def noise_floor(residual: FloatArray, acc: EffectAcceptance) -> float | None:
    if len(residual) < acc.min_floor_pairs:
        return None
    return float(np.quantile(np.abs(residual), acc.floor_quantile))


#: A predicted change this close to zero, percent, is no change: it has no sign.
#: The trim prediction reaches "no change" through ``(1 + t) - 1``, which leaves
#: about 1e-15 rather than 0, and no truck read resolves anything near 1e-9.
UNSIGNED_PCT = 1e-9


class Band(NamedTuple):
    """The predicted change per pair, ``[lo, hi]`` percent, and the
    condition-matched noise floor that widens it (None: unavailable)."""

    lo: FloatArray
    hi: FloatArray
    floor: float | None


@dataclass(frozen=True)
class EffectScore:
    """:func:`score_effect`'s answer."""

    outcome: TestOutcome
    reason: str | None
    #: Share of the signed pairs that moved the predicted way; None when no pair
    #: predicts a signed change.
    direction: float | None
    within: float
    #: Per pair: it predicts a signed change; the observed sign is the predicted
    #: one; the observed change is inside the widened band.
    signed: np.ndarray
    agree: np.ndarray
    inside: np.ndarray


def score_effect(
    observed: FloatArray,
    predicted_mid: FloatArray,
    band: Band,
    acceptance: EffectAcceptance,
    *,
    name_signed_count: bool = False,
) -> EffectScore:
    """The one rule that turns matched pairs into an effect test's outcome
    (lambda, trim and every ECU output).

    Fewer than ``min_pairs`` pairs, or no floor, is ``insufficient_evidence``.
    Otherwise the signed pairs must agree in direction and all pairs must lie in
    the band widened by the floor. **When no pair predicts a signed change there
    is no direction to agree with** (``unsigned_prediction: within_only``): the
    test is judged on within-uncertainty alone and its reason says
    ``direction_not_applicable`` (operator, 2026-12-31: the lambda and trim
    tests too, which used to fail such a prediction even when it was met).

    ``name_signed_count`` puts the number of signed pairs in a failed reason
    (the ECU outputs' wording)."""
    mid, lo, hi = (
        np.where(np.abs(v) <= UNSIGNED_PCT, 0.0, v) for v in (predicted_mid, band.lo, band.hi)
    )
    n_pairs, floor = len(observed), band.floor
    signed = mid != 0
    n_signed = int(signed.sum())
    agree = np.sign(observed) == np.sign(mid)
    direction = float(np.mean(agree[signed])) if n_signed else None
    u = floor if floor is not None else math.nan
    inside = (observed >= lo - u) & (observed <= hi + u)
    within = float(np.mean(inside)) if n_pairs else 0.0
    held = within >= acceptance.within_uncertainty
    outcome: TestOutcome
    reason: str | None
    if n_pairs < acceptance.min_pairs:
        outcome, reason = "insufficient_evidence", f"{n_pairs} pairs < {acceptance.min_pairs}"
    elif floor is None:
        outcome, reason = "insufficient_evidence", "condition-matched noise floor unavailable"
    elif direction is None:
        outcome = "pass" if held else "fail"
        reason = (
            f"direction_not_applicable: no pair of {n_pairs} predicts a change"
            if held
            else f"direction_not_applicable; within uncertainty {within:.2f} "
            f"(>= {acceptance.within_uncertainty})"
        )
    elif direction >= acceptance.direction_agreement and held:
        outcome, reason = "pass", None
    else:
        counted = f" over {n_signed} signed pairs" if name_signed_count else ""
        outcome, reason = (
            "fail",
            (
                f"direction agreement {direction:.2f}{counted} "
                f"(>= {acceptance.direction_agreement}), within uncertainty {within:.2f} "
                f"(>= {acceptance.within_uncertainty})"
            ),
        )
    return EffectScore(outcome, reason, direction, within, signed, agree, inside)


def summarize(values: FloatArray) -> dict[str, float]:
    if not len(values):
        return {"median": math.nan, "p10": math.nan, "p90": math.nan}
    return {
        "median": float(np.median(values)),
        "p10": float(np.quantile(values, 0.1)),
        "p90": float(np.quantile(values, 0.9)),
    }


def _reset_holds_predicted(
    post: pd.DataFrame, policy: LearnedStatePolicy, predictor: Predictor
) -> tuple[pd.DataFrame, FloatArray, FloatArray, dict[str, int]]:
    """The post-change reads an effect test may pair: LTFT still at its reset
    value and the prediction speaks there. Returns them, their predicted change
    ``lo``/``hi``, and every read left out, counted by name."""
    ltft_state = _ltft_state(post["ltft_pct"].to_numpy(dtype=float), policy)
    counts = {str(k): int(v) for k, v in pd.Series(ltft_state).value_counts().items()}
    usable = post[ltft_state == "reset_holds"].reset_index(drop=True)
    load = usable["load_input"].to_numpy(dtype=float)
    counts["load_input_unpaired"] = int((~np.isfinite(load)).sum())
    lo, hi = predictor(load, usable["rpm"].to_numpy(dtype=float))
    predicted = np.isfinite(lo)
    counts["not_predicted"] = int((~predicted & np.isfinite(load)).sum())
    usable = usable[predicted].reset_index(drop=True)
    return usable, lo[predicted], hi[predicted], counts


def _effect_result(
    regime: str,
    post_reads: int,
    exclusions: dict[str, int],
    changes: dict[str, dict[str, float]],
    floor_pairs: int,
    floor: float | None,
    score: EffectScore,
) -> dict[str, Any]:
    """One effect test's report: ``changes`` are its own summaries."""
    return {
        "regime": regime,
        "n_pairs": len(score.signed),
        "post_reads": post_reads,
        "exclusions": exclusions,
        **changes,
        "noise_floor_pct": floor,
        "floor_pairs": floor_pairs,
        "direction_agreement": score.direction,
        "within_uncertainty": score.within,
        "outcome": score.outcome,
        "reason": score.reason,
    }


def lambda_effect_test(
    pre: pd.DataFrame,
    post: pd.DataFrame,
    case: InterventionCase,
    profile: FuelPlantProfile,
    delay: B06Rules,
    predictor: Predictor,
) -> dict[str, Any]:
    """Open-loop (enrichment) reads: does delivered fuel move as predicted?

    Per pair, the pre-change read's effective pulse is scaled by the predicted
    change and by the declared trim state: LTFT at its reset value after the
    flash, acting in open loop as the decoded pulse formula adds it with no
    open-loop gate (docs/ecu-firmware-analysis.md:629); STFT neutral in open
    loop is an assumption, not decoded, and the frozen plant evaluates it at the
    post-change read's conditions. The observed change is the post read's
    lambda against the no-change prediction (``fuel_change = lambda_null /
    lambda_obs - 1``); the floor is the same quantity over pre-vs-pre pairs."""
    acc, policy = case.acceptance, case.learned_state
    pre_o = pre[pre["regime"] == "enrichment"].reset_index(drop=True)
    post_o = post[post["regime"] == "enrichment"].reset_index(drop=True)

    def change(a: pd.DataFrame, b: pd.DataFrame, ltft_after: FloatArray) -> FloatArray:
        te = (b["pulse_ms"] - b["ecu_dead_time_ms"]).to_numpy(dtype=float)
        trim = (100.0 + ltft_after) / (100.0 + b["ltft_pct"].to_numpy(dtype=float))
        lam_null = _plant_lambda_at(a, te * trim, profile, delay)
        out: FloatArray = 100.0 * (lam_null / a["lambda_obs"].to_numpy(dtype=float) - 1.0)
        return out

    fi, fj = match_pairs(pre_o, pre_o, case.matching, floor=case.floor)
    floor_res = (
        change(
            pre_o.iloc[fi].reset_index(drop=True),
            pre_o.iloc[fj].reset_index(drop=True),
            pre_o["ltft_pct"].to_numpy(dtype=float)[fi],
        )
        if len(fi)
        else np.array([], dtype=float)
    )
    floor_res = floor_res[np.isfinite(floor_res)]
    floor = noise_floor(floor_res, acc)

    usable, lo, hi, counts = _reset_holds_predicted(post_o, policy, predictor)
    i, j = match_pairs(usable, pre_o, case.matching)
    a, b = usable.iloc[i].reset_index(drop=True), pre_o.iloc[j].reset_index(drop=True)
    lo, hi = lo[i], hi[i]
    observed = change(a, b, np.full(len(a), policy.reset_value_pct)) if len(a) else np.array([])
    ok = np.isfinite(observed)
    observed, lo, hi = observed[ok], lo[ok], hi[ok]
    mid = (lo + hi) / 2.0
    score = score_effect(observed, mid, Band(lo, hi, floor), acc)
    changes = {
        "observed_fuel_change_pct": summarize(observed),
        "predicted_fuel_change_pct": summarize(mid),
        "residual_pct": summarize(observed - mid),
    }
    return _effect_result("enrichment", len(post_o), counts, changes, len(floor_res), floor, score)


def trim_effect_test(
    pre: pd.DataFrame,
    post: pd.DataFrame,
    case: InterventionCase,
    predictor: Predictor,
) -> dict[str, Any]:
    """Closed-loop reads: does the short-term trim move as predicted?

    The controller holds lambda at target, so a fuel change shows in the trims:
    total trim needed after = (1 + total before) / (1 + change) - 1. The flash
    puts LTFT at its declared reset value, so the short-term trim carries the
    rest; a read whose LTFT has moved off that value is excluded as
    ``ltft_relearning``. Recorded post-change trims are only the observation."""
    acc, policy = case.acceptance, case.learned_state
    pre_c = pre[pre["regime"] == "closed_loop"].reset_index(drop=True)
    post_c = post[post["regime"] == "closed_loop"].reset_index(drop=True)

    def predicted_stft(
        b: pd.DataFrame, change_pct: FloatArray, ltft_after: FloatArray
    ) -> FloatArray:
        total = b["stft_pct"].to_numpy(dtype=float) + b["ltft_pct"].to_numpy(dtype=float)
        needed = 100.0 * ((1.0 + total / 100.0) / (1.0 + change_pct / 100.0) - 1.0)
        out: FloatArray = needed - ltft_after
        return out

    fi, fj = match_pairs(pre_c, pre_c, case.matching, floor=case.floor)
    if len(fi):
        a0, b0 = pre_c.iloc[fi], pre_c.iloc[fj]
        floor_res = a0["stft_pct"].to_numpy(dtype=float) - predicted_stft(
            b0, np.zeros(len(fi)), a0["ltft_pct"].to_numpy(dtype=float)
        )
        floor_res = floor_res[np.isfinite(floor_res)]
    else:
        floor_res = np.array([], dtype=float)
    floor = noise_floor(floor_res, acc)

    usable, lo, hi, counts = _reset_holds_predicted(post_c, policy, predictor)
    i, j = match_pairs(usable, pre_c, case.matching)
    a, b = usable.iloc[i].reset_index(drop=True), pre_c.iloc[j].reset_index(drop=True)
    lo, hi = lo[i], hi[i]
    reset = np.full(len(a), policy.reset_value_pct)
    observed = a["stft_pct"].to_numpy(dtype=float) - b["stft_pct"].to_numpy(dtype=float)
    base = b["stft_pct"].to_numpy(dtype=float)
    # A richer change (hi) needs less trim: the predicted range is reversed.
    d_hi = predicted_stft(b, lo, reset) - base
    d_lo = predicted_stft(b, hi, reset) - base
    d_mid = predicted_stft(b, (lo + hi) / 2.0, reset) - base
    # The part of the move the ROM change alone predicts (LTFT reset removed).
    rom_only = predicted_stft(b, (lo + hi) / 2.0, b["ltft_pct"].to_numpy(dtype=float)) - base
    ok = np.isfinite(observed) & np.isfinite(d_mid)
    observed, d_lo, d_hi, d_mid, rom_only = (
        observed[ok],
        d_lo[ok],
        d_hi[ok],
        d_mid[ok],
        rom_only[ok],
    )
    score = score_effect(observed, d_mid, Band(d_lo, d_hi, floor), acc)
    changes = {
        "observed_stft_change_pct": summarize(observed),
        "predicted_stft_change_pct": summarize(d_mid),
        "predicted_from_rom_change_only_pct": summarize(rom_only),
    }
    return _effect_result("closed_loop", len(post_c), counts, changes, len(floor_res), floor, score)


# -- evaluation -------------------------------------------------------------------------


def evaluate_intervention(
    case: InterventionCase,
    boundary: Boundary,
    profile: FuelPlantProfile,
    delay: B06Rules,
    frames: Sequence[pd.DataFrame],
    *,
    sessions_root: Path,
    predictor: Predictor | None = None,
) -> tuple[dict[str, Any], pd.DataFrame]:
    """The intervention test with one frozen plant across the boundary.

    Returns the report and the per-sample frame (``side``, ``lambda_pred``,
    ``err_pct``, ``ltft_state``). ``verdict`` is ``pending`` (with ``pending``
    naming each reason) until the plant is qualified and post-change data
    exist; otherwise ``pass``/``fail``/``insufficient_evidence``. Refused
    (``maf_curves_differ``) where the flash changed the MAF curve: the plant's
    air is the reported airflow, on both sides."""
    if case.synthetic != profile.synthetic:
        raise FuelPlantRefusalError(
            "synthetic_mismatch",
            "a synthetic case runs a synthetic plant and a recorded case a recorded plant",
        )
    case.require_one_maf_curve("the frozen plant's lambda")
    sessions = sorted({str(f["session"].iloc[0]) for f in frames if len(f)})
    check_origin(sessions, profile)
    undeclared = sorted(set(sessions) - set(case.split.pre) - set(case.split.post))
    if undeclared:
        raise FuelPlantRefusalError(
            "undeclared_recording",
            f"{undeclared} are not in the case's split: declare recordings before scoring them",
        )
    check_one_plant(profile, case, boundary)
    if not profile.synthetic:
        check_drive_independence(profile, sessions_root)
    pre, post = split_by_boundary(frames, boundary)
    wrong = sorted(
        {str(f["session"].iloc[0]) for f in pre} & set(case.split.post)
        | {str(f["session"].iloc[0]) for f in post} & set(case.split.pre)
    )
    if wrong:
        raise FuelPlantRefusalError(
            "wrong_side", f"{wrong} are declared on the other side of the boundary"
        )
    qualification = plant_qualification(profile)
    order = prediction_order(case, boundary)
    pending: list[str] = []
    if not qualification.qualified:
        assert qualification.reason is not None
        pending.append(qualification.reason)
    if order != "prior":
        pending.append("prediction_not_prior: recorded at or after the flash")
    pre_report, pre_samples = replay_report(pre, profile, delay)
    post_report, post_samples = replay_report(post, profile, delay)
    if not post or not post_report.get("n_reads"):
        pending.append("no_post_change_data: no recording after the flash is in this split")
    pairing = {
        side: load_input_pairing(frame, case)
        for side, frame in (("pre", pre_samples), ("post", post_samples))
    }
    for side, summary in pairing.items():
        why = _unpaired_reason(side, summary)
        if why is not None:
            pending.append(why)
    if len(post_samples):
        post_samples = post_samples.assign(
            ltft_state=_ltft_state(
                post_samples["ltft_pct"].to_numpy(dtype=float), case.learned_state
            )
        )
    samples = pd.concat(
        [pre_samples.assign(side="pre"), post_samples.assign(side="post")]
        if len(post_samples)
        else [pre_samples.assign(side="pre")],
        ignore_index=True,
    )
    predictor = predictor or band_predictor(case.prediction_of_record)
    tests: dict[str, dict[str, Any]] = {}
    if len(pre_samples) and len(post_samples):
        pre_ok = pre_samples[pre_samples["state"] == "eligible"]
        post_ok = post_samples[post_samples["state"] == "eligible"]
        tests["lambda_open_loop"] = lambda_effect_test(
            pre_ok, post_ok, case, profile, delay, predictor
        )
        tests["trim_closed_loop"] = trim_effect_test(pre_ok, post_ok, case, predictor)
        if "enrichment" not in qualification.regimes and qualification.qualified:
            tests["lambda_open_loop"]["outcome"] = "not_run"
            tests["lambda_open_loop"]["reason"] = "plant qualified for closed loop only"
    verdict: str
    if pending:
        verdict = "pending"
    else:
        outcomes = [t["outcome"] for t in tests.values()]
        if post_report["verdict"] == "fail" or "fail" in outcomes:
            verdict = "fail"
        elif "pass" in outcomes and post_report["verdict"] == "pass":
            verdict = "pass"
        else:
            verdict = "insufficient_evidence"
    report = {
        "case": case.id,
        "synthetic": profile.synthetic,
        "claim": (
            "synthetic demonstration of the path; not evidence about the vehicle"
            if profile.synthetic
            else "frozen-plant intervention test"
        ),
        "verdict": verdict,
        "pending": pending,
        "boundary": boundary.at.isoformat(),
        "base_revision": case.base_revision,
        "candidate_revision": case.candidate_revision,
        "prediction_order": order,
        "prediction_ledger": case.prediction_of_record.ledger.model_dump(),
        "plant": {
            "plant_version": profile.plant_version,
            "baseline_sha256": qualification.baseline_sha256,
            "qualified": qualification.qualified,
            "qualified_regimes": list(qualification.regimes),
        },
        "baseline_reproduction": pre_report,
        "post_change_replay": post_report,
        "load_input_pairing": pairing,
        "effect_tests": tests,
        "learned_state": case.learned_state.model_dump(),
        "base_image_sha256": case.base_image_sha256,
        "candidate_image_sha256": case.candidate_image_sha256,
    }
    report["verdict_record"] = InterventionVerdict._mint(
        case=case.id,
        verdict=verdict,
        synthetic=profile.synthetic,
        base_image_sha256=case.base_image_sha256,
        candidate_image_sha256=case.candidate_image_sha256,
        baseline_sha256=qualification.baseline_sha256,
        plant_version=profile.plant_version,
        qualified_regimes=tuple(qualification.regimes),
    )
    return report, samples


__all__ = [
    "MISSING_STATES",
    "PLANT_NEEDS",
    "REPLAY_NEEDS",
    "UNSIGNED_PCT",
    "Band",
    "EffectScore",
    "InterventionVerdict",
    "Predictor",
    "TestOutcome",
    "acceptance_checks",
    "band_predictor",
    "build_case_samples",
    "check_one_plant",
    "evaluate_intervention",
    "inventory_session",
    "lambda_effect_test",
    "load_input_pairing",
    "match_pairs",
    "noise_floor",
    "recorded_sessions",
    "replay_report",
    "score_effect",
    "split_by_boundary",
    "summarize",
    "trim_effect_test",
]
